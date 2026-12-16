using System.Diagnostics;
using System.Net;

namespace Luoshu;

public sealed class Coordinator(Store store, INetwork network, IRecoveryGuard guard)
{
    public Snapshot Capture(Configuration configuration)
    {
        CoreState? core = null;
        if (configuration.Proxy.HasController)
        {
            try { core = network.Core(configuration.Proxy); }
            catch (Exception) { }
        }
        var wifi = Adapter(configuration, "wifi") ?? Adapter(configuration, "wifi", false);
        var wired = Adapter(configuration, "wired") ?? Adapter(configuration, "wired", false);
        if (wifi != null && wired?.Id == wifi.Id)
            throw new InvalidOperationException(Translate("有线专网与 Wi-Fi 指向同一网卡，请在「客户端与网卡」重新选择。"));
        var managedAdapters = new[] { wifi?.Id, wired?.Id };
        return new Snapshot { Proxy = network.Proxy(), Metrics = network.Metrics().Where(metric => managedAdapters.Contains(metric.AdapterId)).ToList(),
            Vpns = configuration.Vpns.Where(client => !client.IsObserved).Select(client => new VpnState(client.Id, network.Connected(client))).ToList(), Core = core };
    }

    public AdapterInfo? Adapter(Configuration configuration, string exit, bool activeOnly = true) =>
        FindAdapter(network, configuration, exit, activeOnly);

    public static AdapterInfo? FindAdapter(INetwork network, Configuration configuration, string exit, bool activeOnly = true)
    {
        var vpn = configuration.Vpns.Find(client => client.Id == exit);
        string binding = exit == "wired" ? configuration.WiredAdapter : exit == "wifi" ? configuration.WifiAdapter : vpn?.Binding ?? "";
        var adapters = network.Adapters();
        if (vpn?.IsObserved == true)
            return VpnCompatibility.RequireObserved(vpn, configuration, adapters);
        if (!string.IsNullOrWhiteSpace(binding))
        {
            var match = VpnCompatibility.Unique(adapters, binding);
            return match != null && (!activeOnly || match.Active) ? match : null;
        }
        // A virtual Ethernet adapter can have any name. Only select confirmed hardware,
        // and never choose an arbitrary first interface when multiple candidates exist.
        if (exit is not ("wired" or "wifi")) return null;
        var candidates = adapters.Where(adapter => (!activeOnly || adapter.Active) && adapter.Wifi == (exit == "wifi") &&
            (adapter.Wifi || (adapter.Physical == true && adapter.Ethernet)) &&
            !configuration.Vpns.Any(client => VpnCompatibility.Matches(adapter, client.Binding))).Take(2).ToList();
        return candidates.Count == 1 ? candidates[0] : null;
    }

    private Session Begin(Configuration configuration, bool allowDamagedBaseline = false)
    {
        configuration.Validate();
        var previous = store.Read<Session>("session.json");
        using var process = Process.GetCurrentProcess();
        if (previous != null && previous.Status != "restored")
        {
            if (previous.OwnerPid != process.Id || previous.OwnerStarted != process.StartTime.ToUniversalTime().Ticks)
                throw new InvalidOperationException(Translate("上次接管仍待恢复，请先使用恢复入口。场景设置可以继续编辑。"));
            if (previous.Status == "failed") throw new InvalidOperationException(Translate("上次恢复尚未完成，请先重试恢复。"));
            if (Bindings(previous.Configuration) != Bindings(configuration))
            {
                RestoreSessionLocked(previous, automatic: false, configuration);
                previous = null;
            }
        }
        if (previous != null && previous.Status != "restored")
        {
            // An interrupted arm must never bypass the persistent baseline check.
            store.SaveBaseline(previous.Configuration, previous.Before);
            guard.Start(previous);
            return previous;
        }
        var session = new Session { OwnerPid = process.Id, OwnerStarted = process.StartTime.ToUniversalTime().Ticks,
            Status = "armed", Configuration = JsonData.Clone(configuration), Before = Capture(configuration), AppliedVpns = [] };
        try { store.SaveBaseline(configuration, session.Before); }
        catch (InvalidOperationException) when (allowDamagedBaseline && File.Exists(store.PathFor("baseline.json"))) { }
        store.Write("session.json", session);
        guard.Start(session);
        return session;
    }
    private static string Bindings(Configuration configuration) => System.Text.Json.JsonSerializer.Serialize(
        new { configuration.WiredAdapter, configuration.WifiAdapter, configuration.Proxy, configuration.Vpns }, JsonData.Options);

    public List<string> Preview(Configuration configuration, Scene scene)
    {
        configuration.Validate();
        var lines = new List<string>();
        foreach (var action in scene.Vpns.Where(action => action.Action != "保持"))
        {
            var client = configuration.Vpns.Find(client => client.Id == action.Client)
                ?? throw new InvalidOperationException(Translate("场景中的 VPN 客户端已移除，请重新选择。"));
            lines.Add(client.Name + " · " + ActionLabel(action.Action));
        }
        foreach (var observer in configuration.Vpns.Where(client => client.IsObserved &&
            scene.Routes.Any(route => route.Enabled && route.Exit == client.Id)))
            lines.Add(observer.Name + " · " + VpnCompatibility.ObserverHint);
        foreach (var route in scene.Routes.Where(route => route.Enabled))
            lines.Add(route.Host + " · " + (route.Exit == "wired" ? Translate("有线专网") : configuration.Vpns.Find(vpn => vpn.Id == route.Exit)?.Name)
                + (string.IsNullOrEmpty(route.Gateway) ? "" : Translate(" · 网关 ") + route.Gateway));
        lines.Add(configuration.Proxy.Kind == ProxyClient.Unmanaged ? Translate("保留当前系统代理设置") :
            scene.SystemProxy ? Translate("本机代理可用时开启系统代理") : Translate("关闭系统代理"));
        if (configuration.Proxy.HasController)
        {
            lines.Add(Translate("代理 TUN · ") + ActionLabel(scene.Tun));
            lines.Add(Translate("规则模式 · ") + ActionLabel(scene.Mode));
        }
        lines.Add(scene.WifiFirst ? Translate("Wi-Fi 已连接时优先使用，记录原接口优先级") : Translate("撤销本次接管对网络优先级的更改"));
        return lines;
    }

    public List<string> Apply(Configuration configuration, Scene scene)
    {
        using var operation = store.Lock();
        var notes = new List<string>();
        configuration.Validate();
        // Resolve the ABI before acquiring a session or changing network state.
        _ = SharedCore.SwitchPlan(scene.Tun, false);
        VpnCompatibility.Preflight(network, configuration, scene);
        configuration = PrepareProxy(configuration, notes);
        var session = Begin(configuration);
        var previous = JsonData.Clone(session);
        var before = session.Status == "armed" ? JsonData.Clone(session.Before) : Capture(configuration);
        bool proxyWriteAttempted = false, coreWriteAttempted = false;
        var changedVpns = new HashSet<string>();
        var changedMetrics = new HashSet<string>();
        void SetVpn(VpnAction action)
        {
            var client = FindClient(configuration, action.Client);
            if (client.IsObserved) throw new InvalidOperationException(VpnCompatibility.ObserverHint);
            bool current = network.Connected(client);
            var (connected, change) = SharedCore.SwitchPlan(action.Action, current);
            if (!change) return;
            if (session.AppliedVpns is { } applied)
            {
                if (!applied.Contains(new VpnState(client.Id, current)))
                {
                    session.Before.Vpns.RemoveAll(vpn => vpn.Id == client.Id);
                    session.Before.Vpns.Add(new VpnState(client.Id, current));
                }
                applied.RemoveAll(vpn => vpn.Id == client.Id);
                applied.Add(new VpnState(client.Id, connected));
                store.Write("session.json", session);
            }
            changedVpns.Add(client.Id);
            network.SwitchVpn(client, connected);
        }
        try
        {
            session.Status = "dirty";
            store.Write("session.json", session);
            CoreState? desiredCore = null;
            CoreState? currentCore = before.Core;
            if (configuration.Proxy.HasController)
            {
                if (scene.Tun == "开启" && currentCore?.Tun == null)
                    throw new InvalidOperationException(Translate("场景要求开启 TUN，请启动支持 TUN 的 Clash / Mihomo 并开启本机控制接口。"));
                if (currentCore != null)
                {
                    if (session.AppliedCore != currentCore) session.Before.Core = currentCore;
                    desiredCore = new CoreState(scene.Mode == "保持" ? currentCore.Mode : scene.Mode,
                        currentCore.Tun is bool tun ? SharedCore.SwitchPlan(scene.Tun, tun).Target : null);
                    if (currentCore.Tun == true && scene.Vpns.Any(action => action.Action == "连接" &&
                        !network.Connected(FindClient(configuration, action.Client))))
                    {
                        currentCore = currentCore with { Tun = false };
                        session.AppliedCore = currentCore;
                        store.Write("session.json", session);
                        coreWriteAttempted = true;
                        network.SetCore(configuration.Proxy, session.AppliedCore);
                    }
                }
                else notes.Add(Translate("Clash / Mihomo 控制接口不可用，已跳过规则模式和 TUN 设置。"));
            }
            else if (configuration.Proxy.Kind != ProxyClient.Unmanaged && scene.Tun == "开启")
                throw new InvalidOperationException(Translate("请在原代理客户端开启 TUN，或选择 Clash / Mihomo 控制接口。"));
            foreach (var action in scene.Vpns.Where(action => action.Action == "断开"))
                SetVpn(action);
            // Establish enterprise tunnels before enabling a new global proxy TUN.
            foreach (var action in scene.Vpns.Where(action => action.Action == "连接"))
                SetVpn(action);
            if (desiredCore != null && desiredCore != currentCore)
            {
                session.AppliedCore = desiredCore;
                store.Write("session.json", session);
                coreWriteAttempted = true;
                network.SetCore(configuration.Proxy, desiredCore);
            }
            var wifi = scene.WifiFirst ? Adapter(configuration, "wifi") : null;
            if (wifi != null)
            {
                var wired = Adapter(configuration, "wired");
                if (wired?.Id == wifi.Id)
                    throw new InvalidOperationException(Translate("有线专网与 Wi-Fi 指向同一网卡，请在「客户端与网卡」重新选择。"));
                SetPriority(session, before.Metrics, wifi, 5, notes, changedMetrics);
                SetPriority(session, before.Metrics, wired, 50, notes, changedMetrics);
            }
            else
            {
                if (scene.WifiFirst) notes.Add(Translate("Wi-Fi 未连接，已跳过接口优先级调整。"));
                foreach (var applied in session.AppliedMetrics.ToList())
                {
                    var original = session.Before.Metrics.Find(item => item.AdapterId == applied.AdapterId);
                    if (original != null && MatchesMetric(ReadMetricForRestore(applied), applied))
                    {
                        changedMetrics.Add(applied.AdapterId);
                        network.SetMetric(original);
                    }
                    session.AppliedMetrics.Remove(applied);
                    store.Write("session.json", session);
                }
            }
            var desiredRoutes = new List<RouteInfo>();
            foreach (var target in scene.Routes.Where(route => route.Enabled))
            {
                if (target.Exit != "wired" && FindClient(configuration, target.Exit) is { IsObserved: false } managedClient &&
                    !network.Connected(managedClient))
                { notes.Add(target.Host + Translate(" · 对应 VPN 未开启，跳过路由接管。")); continue; }
                var adapter = Adapter(configuration, target.Exit)
                    ?? throw new InvalidOperationException(target.Host + Translate("的出口未连接，请在客户端设置中绑定实际网卡。"));
                foreach (string host in network.Resolve(target.Host, configuration.Proxy))
                {
                    var route = new RouteInfo(host, adapter.Id, adapter.Index, !string.IsNullOrEmpty(target.Gateway) ? target.Gateway : "0.0.0.0", 3);
                    if (desiredRoutes.Any(item => item.Host == host && item != route))
                        throw new InvalidOperationException(host + Translate("同时配置了不同出口，请保留一个。"));
                    desiredRoutes.Add(route);
                }
            }
            foreach (var old in session.Routes.Where(lease => !desiredRoutes.Contains(lease.Route)).ToList())
            { network.RemoveRoute(old.Route); session.Routes.Remove(old); store.Write("session.json", session); }
            foreach (var route in desiredRoutes.Distinct())
            {
                if (!network.Routes(route.Host).Contains(route))
                {
                    session.Routes.Add(new RouteLease(route));
                    store.Write("session.json", session);
                    network.AddRoute(route);
                }
                if (network.EffectiveInterface(route.Host) != route.Index)
                    throw new InvalidOperationException(route.Host + Translate("的实际出口与场景不符，请核对其他 VPN 推送策略。"));
            }
            if (configuration.Proxy.Kind != ProxyClient.Unmanaged)
            {
                var original = session.AppliedProxy == before.Proxy ? session.Before.Proxy : before.Proxy;
                var proxy = DesiredProxy(configuration.Proxy, before, original.Bypass, scene, notes);
                if (proxy != null && proxy != before.Proxy)
                {
                    session.Before.Proxy = original;
                    session.AppliedProxy = proxy;
                    store.Write("session.json", session);
                    proxyWriteAttempted = true;
                    network.SetProxy(proxy);
                }
            }
            notes.Add(notes.Count == 0 ? Translate("场景设置已应用并核验。") : Translate("已完成可用项目，请核对以上提示。"));
            store.Receipt("apply", true, notes);
            return notes;
        }
        catch (Exception error)
        {
            var failures = new List<string>();
            foreach (var lease in session.Routes.Except(previous.Routes))
                Try(failures, () => network.RemoveRoute(lease.Route));
            before.Vpns.RemoveAll(vpn => !changedVpns.Contains(vpn.Id));
            before.Metrics.RemoveAll(metric => !changedMetrics.Contains(metric.AdapterId));
            if (!coreWriteAttempted) before.Core = null;
            Try(failures, () => RestoreSnapshot(configuration, before, automatic: false, restoreProxy: proxyWriteAttempted));
            // Restore previous routes only after their VPN interfaces are available again.
            foreach (var lease in previous.Routes)
                Try(failures, () => network.AddRoute(lease.Route));
            if (failures.Count == 0)
            {
                previous.Status = previous.Status == "armed" ? "restored" : previous.Status;
                store.Write("session.json", previous);
                if (previous.Status == "restored") guard.Clean(previous);
            }
            else
            {
                session.Routes = session.Routes.Union(previous.Routes).ToList();
                session.AppliedMetrics.AddRange(previous.AppliedMetrics.Where(prior =>
                    session.AppliedMetrics.All(metric => metric.AdapterId != prior.AdapterId)));
                session.Status = "failed"; session.Error = string.Join(Environment.NewLine, failures);
                store.Write("session.json", session);
            }
            store.Receipt("apply", false, new[] { error.Message }.Concat(failures));
            throw new InvalidOperationException(error.Message + Environment.NewLine +
                (failures.Count == 0 ? Translate("已恢复切换前设置。") : Translate("恢复仍待完成，恢复资料已保留。") + Environment.NewLine + session.Error));
        }
    }

    private Configuration PrepareProxy(Configuration configuration, List<string> notes)
    {
        if (configuration.Proxy.Kind != ProxyClient.Automatic) return configuration;
        var previous = store.Read<Session>("session.json");
        ProxyClient? proxy = previous is { Status: not "restored" } &&
            previous.Configuration.Proxy is { Kind: ProxyClient.Automatic, DetectedConfigPath: not null } pinned &&
            pinned.ConfigPath == configuration.Proxy.ConfigPath ? pinned : null;
        if (proxy == null)
        {
            try { proxy = network.FindProxy(configuration.Proxy); }
            catch (InvalidOperationException error) { notes.Add(error.Message); }
        }
        if (proxy == null) return configuration;
        var resolved = JsonData.Clone(configuration);
        resolved.Proxy = proxy;
        return resolved;
    }

    private ProxyState? DesiredProxy(ProxyClient client, Snapshot before, string originalBypass, Scene scene, List<string> notes)
    {
        if (!scene.SystemProxy) return before.Proxy with { Flags = 1 };
        int? port = null;
        if (!client.HasController || before.Core != null)
        {
            try { port = network.ReachableProxyPort(client); }
            catch (Exception error) when (error is HttpRequestException or IOException or TimeoutException or
                OperationCanceledException or InvalidOperationException or System.Text.Json.JsonException) { }
        }
        if (!port.HasValue)
        {
            notes.Add(Translate("本机代理不可用，已保留当前系统代理设置。"));
            return null;
        }
        var bypass = originalBypass.Split(';', StringSplitOptions.RemoveEmptyEntries).ToList();
        bypass.Add("<local>");
        bypass.AddRange(scene.Routes.Where(route => route.Enabled).Select(route => route.Host));
        string server = new UriBuilder("http", client.Host, port.Value).Uri.Authority;
        return new ProxyState(3, "http=" + server + ";https=" + server, string.Join(';', bypass.Distinct(StringComparer.OrdinalIgnoreCase)), "");
    }

    private static bool MatchesMetric(InterfaceMetric? current, InterfaceMetric expected) =>
        current != null && current.AdapterId == expected.AdapterId && current.Automatic == expected.Automatic &&
        (expected.Automatic || current.Metric == expected.Metric);

    private void SetPriority(Session session, List<InterfaceMetric> current, AdapterInfo? adapter, uint metric,
        List<string> notes, HashSet<string>? changed = null)
    {
        if (adapter == null) return;
        if (!current.Any(item => item.AdapterId == adapter.Id) ||
            !session.Before.Metrics.Any(item => item.AdapterId == adapter.Id))
        {
            notes.Add(adapter.Name + Translate(" · 无法读取可恢复的接口优先级，已跳过调整。"));
            return;
        }
        var desired = new InterfaceMetric(adapter.Id, adapter.Index, false, metric);
        var actual = current.First(item => item.AdapterId == adapter.Id);
        if (MatchesMetric(actual, desired)) return;
        if (!session.AppliedMetrics.Any(item => MatchesMetric(actual, item)))
        {
            session.Before.Metrics.RemoveAll(item => item.AdapterId == adapter.Id);
            session.Before.Metrics.Add(actual);
        }
        session.AppliedMetrics.RemoveAll(item => item.AdapterId == desired.AdapterId);
        session.AppliedMetrics.Add(desired);
        store.Write("session.json", session);
        changed?.Add(adapter.Id);
        network.SetMetric(desired);
    }

    private InterfaceMetric? ReadMetricForRestore(InterfaceMetric metric)
    {
        var current = network.Metrics().Find(item => item.AdapterId == metric.AdapterId);
        if (current == null && network.Adapters().Find(item => item.Id == metric.AdapterId) is { } adapter)
            throw new InvalidOperationException(adapter.Name + Translate("的接口优先级暂不可读，恢复资料已保留。"));
        return current;
    }
    private static VpnClient FindClient(Configuration configuration, string id) => configuration.Vpns.Find(client => client.Id == id)
        ?? throw new InvalidOperationException(Translate("请重新选择场景中的 VPN 客户端。"));

    public List<string> RestoreSession(bool automatic = false)
    {
        using var operation = store.Lock();
        var session = store.Read<Session>("session.json");
        if (session == null) return [Translate("本次接管已恢复。")];
        if (session.Status == "restored") { guard.Clean(session); return [Translate("本次接管已恢复。")]; }
        return RestoreSessionLocked(session, automatic);
    }
    // Opting out of VPN control takes precedence over older session or baseline ownership.
    private HashSet<string> ObservedIds(Configuration? next = null)
    {
        var ids = new HashSet<string>();
        void Collect(Configuration? configuration)
        {
            if (configuration?.Vpns == null) return;
            foreach (var client in configuration.Vpns)
                if (client?.IsObserved == true) ids.Add(client.Id);
        }
        Collect(next);
        try { Collect(store.Read<Configuration>("config.json")); }
        catch (Exception error) when (error is InvalidOperationException or IOException or UnauthorizedAccessException)
        { /* Retain the existing session recovery path when the configuration cannot be read. */ }
        return ids;
    }

    private List<string> RestoreSessionLocked(Session session, bool automatic, Configuration? next = null)
    {
        var observed = ObservedIds(next);
        var errors = new List<string>();
        foreach (var lease in session.Routes.ToList())
            Try(errors, () => { network.RemoveRoute(lease.Route); session.Routes.Remove(lease); store.Write("session.json", session); });
        Try(errors, () =>
        {
            if (session.AppliedProxy != null && network.Proxy() == session.AppliedProxy) network.SetProxy(session.Before.Proxy);
        });
        foreach (var metric in session.AppliedMetrics)
            Try(errors, () =>
            {
                var current = ReadMetricForRestore(metric);
                var original = session.Before.Metrics.Find(item => item.AdapterId == metric.AdapterId);
                if (current == null) return;
                if (MatchesMetric(current, metric) && original != null) network.SetMetric(original);
            });
        Try(errors, () =>
        {
            if (session.AppliedCore != null && session.Before.Core != null &&
                network.Core(session.Configuration.Proxy) == session.AppliedCore)
                network.SetCore(session.Configuration.Proxy, session.Before.Core);
        });
        foreach (var original in session.Before.Vpns)
            Try(errors, () =>
            {
                var client = FindClient(session.Configuration, original.Id);
                if (client.IsObserved || observed.Contains(client.Id)) return;
                bool current = network.Connected(client);
                if (current == original.Connected || (session.AppliedVpns is { } applied &&
                    !applied.Contains(new VpnState(client.Id, current)))) return;
                if (automatic && client.Kind != "Windows 系统 VPN")
                    throw new InvalidOperationException(client.Name + Translate("需要在原客户端调整连接状态后，使用恢复工具完成核验。"));
                if (!SharedCore.ShouldRestoreVpn(automatic, original.Connected, current))
                    throw new InvalidOperationException(client.Name + Translate("需要在客户端登录后手动恢复。"));
                network.SwitchVpn(client, original.Connected);
            });
        if (errors.Count == 0) Try(errors, () => guard.Clean(session));
        session.Status = errors.Count == 0 ? "restored" : "failed";
        session.Error = string.Join(Environment.NewLine, errors);
        store.Write("session.json", session);
        store.Receipt("session-restore", errors.Count == 0, errors.Count == 0 ? [Translate("本次接管前设置已恢复。")] : errors);
        if (errors.Count > 0) throw new InvalidOperationException(session.Error);
        return [Translate("本次接管前设置已恢复，原有的其他主机路由保留。")];
    }

    public List<string> RestoreOriginal()
    {
        using var operation = store.Lock();
        var session = store.Read<Session>("session.json");
        if (session != null && session.Status != "restored") RestoreSessionLocked(session, false);
        var baseline = store.Baseline();
        if (baseline == null) return [Translate("本机尚未发生受管理的网络修改。")];
        var observed = ObservedIds(session?.Configuration);
        baseline.Before.Vpns.RemoveAll(vpn => observed.Contains(vpn.Id));
        RestoreSnapshot(baseline.Configuration, baseline.Before, false);
        store.Receipt("baseline-restore", true, [Translate("已恢复首次接管前可验证的系统代理、接口优先级、VPN 与代理核心状态。")]);
        return [Translate("已恢复首次接管前的已知设置。"), Translate("基线时间 ") + baseline.CapturedAt.ToLocalTime().ToString("yyyy-MM-dd HH:mm")];
    }

    public List<string> RestoreDefault(Configuration configuration)
    {
        using var operation = store.Lock();
        var errors = new List<string>();
        var notes = new List<string>();
        configuration = PrepareProxy(configuration, notes);
        var session = store.Read<Session>("session.json");
        if (session == null || session.Status == "restored")
            session = Begin(configuration, allowDamagedBaseline: true);
        else if (session.Status == "armed")
            guard.Start(session);
        session.Status = "dirty";
        store.Write("session.json", session);
        foreach (var lease in session.Routes.ToList())
            Try(errors, () => { network.RemoveRoute(lease.Route); session.Routes.Remove(lease); store.Write("session.json", session); });
        foreach (var metric in session.AppliedMetrics)
            Try(errors, () =>
            {
                var original = session.Before.Metrics.Find(item => item.AdapterId == metric.AdapterId);
                if (original != null && MatchesMetric(ReadMetricForRestore(metric), metric))
                    network.SetMetric(original);
            });
        var observed = ObservedIds(configuration);
        var clients = configuration.Vpns.Concat(session.Configuration.Vpns).DistinctBy(client => client.Id);
        foreach (var client in clients) Try(errors, () =>
        {
            if (client.IsObserved || observed.Contains(client.Id))
            {
                notes.Add(client.Name + " · " + Translate("保留仅观察 VPN 的连接状态。如需断开，请在原客户端操作。"));
                return;
            }
            if (!network.Connected(client)) return;
            if (session.AppliedVpns is { } applied && session.Before.Vpns.Any(item => item.Id == client.Id))
            {
                applied.RemoveAll(item => item.Id == client.Id);
                applied.Add(new VpnState(client.Id, false));
                store.Write("session.json", session);
            }
            network.SwitchVpn(client, false);
        });
        var proxyClients = new[] { configuration.Proxy, session.Configuration.Proxy }
            .DistinctBy(client => client.Controller);
        foreach (var proxyClient in proxyClients.Where(client => client.HasController))
            Try(errors, () =>
            {
                CoreState? core;
                try { core = network.Core(proxyClient); }
                catch when (!network.HasGlobalTunnel())
                { return; }
                if (core?.Tun == true)
                {
                    session.AppliedCore = core with { Tun = false };
                    store.Write("session.json", session);
                    network.SetCore(proxyClient, session.AppliedCore);
                }
            });
        Try(errors, () =>
        {
            var current = network.Proxy();
            session.AppliedProxy = current with { Flags = 1 };
            store.Write("session.json", session);
            network.SetProxy(session.AppliedProxy);
        });
        Try(errors, () =>
        {
            var wifi = Adapter(configuration, "wifi");
            if (wifi != null)
            {
                var current = network.Metrics();
                SetPriority(session, current, wifi, 5, notes);
                SetPriority(session, current, Adapter(configuration, "wired"), 50, notes);
            }
        });
        Try(errors, () =>
        {
            if (network.HasGlobalTunnel())
                throw new InvalidOperationException(Translate("仍检测到隧道接口或全局分流路由，请在对应 VPN / 代理客户端关闭 TUN 后重试核验。"));
        });
        if (errors.Count == 0) Try(errors, () => guard.Clean(session));
        session.Status = errors.Count == 0 ? "restored" : "failed";
        session.Error = string.Join(Environment.NewLine, errors);
        store.Write("session.json", session);
        notes.Add(Translate("已处理受管理的 VPN、关闭系统代理和兼容 TUN，并撤销工具主机路由。"));
        store.Receipt("default-restore", errors.Count == 0, errors.Count == 0 ? notes : errors);
        if (errors.Count > 0) throw new InvalidOperationException(string.Join(Environment.NewLine, errors));
        return notes;
    }

    private void RestoreSnapshot(Configuration configuration, Snapshot before, bool automatic, bool restoreProxy = true)
    {
        var errors = new List<string>();
        foreach (var vpn in before.Vpns)
            Try(errors, () =>
            {
                var client = FindClient(configuration, vpn.Id);
                if (client.IsObserved) return;
                if (!automatic || !vpn.Connected || network.Connected(client)) network.SwitchVpn(client, vpn.Connected);
            });
        if (before.Core != null) Try(errors, () => network.SetCore(configuration.Proxy, before.Core));
        foreach (var metric in before.Metrics)
            Try(errors, () =>
            {
                var actual = ReadMetricForRestore(metric);
                if (actual != null && actual != metric) network.SetMetric(metric);
            });
        if (restoreProxy) Try(errors, () => network.SetProxy(before.Proxy));
        if (errors.Count > 0) throw new InvalidOperationException(string.Join(Environment.NewLine, errors));
    }
    private static void Try(List<string> errors, Action action)
    {
        try { action(); }
        catch (Exception error) { errors.Add(error.Message); }
    }
}
