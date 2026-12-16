namespace Luoshu;

// Read only the fields shown to the user. A name can exist in both Windows phone books.
public sealed record SystemVpnProfile(string Name, string TunnelType, string ConnectionStatus, bool AllUserConnection)
{
    internal string Summary()
    {
        var status = ConnectionStatus switch
        {
            "Connected" => Translate("已连接"),
            "Disconnected" => Translate("未连接"),
            _ => Translate("状态待确认")
        };
        string scope = AllUserConnection ? Translate("所有用户") : Translate("当前用户");
        return string.Join(" · ", Name, string.IsNullOrWhiteSpace(TunnelType) ? Translate("协议未知") : TunnelType, status, scope);
    }
}

internal static class VpnCompatibility
{
    internal static string InventoryWarning => Translate("暂时无法读取 Windows VPN 列表。已保留原配置，暂停自动拨号。可在系统设置确认后按 F5，或改用仅观察模式。");
    internal static string ObserverHint => Translate("仅观察模式不启动或断开 VPN。请在原客户端完成登录，再选择专用 IPv4 网卡。");

    internal static List<SystemVpnProfile>? ReadProfiles(INetwork network)
    {
        try { return network.SystemVpns(); }
        catch (Exception error) when (error is InvalidOperationException or IOException or TimeoutException or
            System.ComponentModel.Win32Exception or System.Text.Json.JsonException or UnauthorizedAccessException)
        { return null; }
    }

    internal static bool ValidName(string? name) => !string.IsNullOrWhiteSpace(name) &&
        name == name.Trim() && !name.StartsWith('-') && !name.StartsWith('/') &&
        !name.Contains('"') && !name.Any(char.IsControl);

    internal static SystemVpnProfile RequireProfile(string name, IReadOnlyList<SystemVpnProfile>? profiles, bool allowTransition = false)
    {
        if (!ValidName(name))
            throw new InvalidOperationException(Translate("请选择有效的 Windows VPN 连接名称，名称不能以 / 或 - 开头。"));
        if (profiles == null) throw new InvalidOperationException(InventoryWarning);
        var found = profiles.Where(p => string.Equals(p.Name, name, StringComparison.OrdinalIgnoreCase)).Take(2).ToList();
        if (found.Count == 0)
            throw new InvalidOperationException(Translate("找不到已保存的系统 VPN。请打开 Windows VPN 设置，确认当前账户，再重新选择。"));
        if (found.Count > 1)
            throw new InvalidOperationException(Translate("系统中存在同名 VPN。请先在 Windows 中更名，或改用仅观察模式。"));
        if (!allowTransition && found[0].ConnectionStatus is not ("Connected" or "Disconnected"))
            throw new InvalidOperationException(Translate("Windows VPN 状态尚未确定，请等待连接完成或在系统设置核对。"));
        return found[0];
    }

    internal static bool Matches(AdapterInfo adapter, string binding) =>
        !string.IsNullOrWhiteSpace(binding) && (string.Equals(adapter.Id, binding, StringComparison.OrdinalIgnoreCase) ||
        string.Equals(adapter.Name, binding, StringComparison.OrdinalIgnoreCase) ||
        (Guid.TryParse(binding, out var expected) && Guid.TryParse(adapter.Id, out var actual) && expected == actual));

    internal static AdapterInfo? Unique(IEnumerable<AdapterInfo> adapters, string binding)
    {
        var matches = adapters.Where(item => Matches(item, binding)).Take(2).ToArray();
        return matches.Length == 1 ? matches[0] : null;
    }

    internal static AdapterInfo RequireObserved(VpnClient client, Configuration config, IReadOnlyList<AdapterInfo> adapters)
    {
        if (string.IsNullOrWhiteSpace(client.Adapter))
            throw new InvalidOperationException(ObserverHint);
        var adapter = Unique(adapters, client.Adapter);
        if (adapter == null || !adapter.Active || adapter.Addresses.Length == 0)
            throw new InvalidOperationException(Translate("未找到唯一且已连接的 IPv4 网卡。请先连接 VPN，再按 GUID 重新选择网卡。"));
        if (adapter.Wifi || adapter.Physical == true || Matches(adapter, config.WiredAdapter) || Matches(adapter, config.WifiAdapter))
            throw new InvalidOperationException(Translate("选择的是无线或有线基础网卡。请改选 VPN 建立后出现的专用虚拟网卡。"));
        if (adapter.Physical == null)
            throw new InvalidOperationException(Translate("无法确认网卡类型。请刷新后重新选择 VPN 虚拟网卡，或在原客户端管理路由。"));
        if (config.Vpns.Any(other => other.Id != client.Id && Matches(adapter, other.Binding)))
            throw new InvalidOperationException(Translate("多个 VPN 绑定了同一网卡，请为每条连接选择独立网卡。"));
        return adapter;
    }

    // Resolve explicit operations before arming recovery or changing any proxy, VPN or route.
    internal static void Preflight(INetwork network, Configuration config, Scene scene)
    {
        if (scene.Routes.Any(r => r.Enabled && r.Exit == "wired") && Coordinator.FindAdapter(network, config, "wired") == null)
            throw new InvalidOperationException(Translate("无法确定有线专网出口。请先连接网线，在「客户端与网卡」明确选择网卡。"));
        var managed = scene.Vpns.Where(action => action.Action != "保持")
            .Select(action => config.Vpns.Single(client => client.Id == action.Client)).ToList();
        var system = managed.Where(v => v.Kind == VpnClient.Windows).ToList();
        if (system.Count != 0)
        {
            var profiles = ReadProfiles(network);
            foreach (var client in system)
            {
                if (config.Vpns.Any(other => other.Id != client.Id && other.Kind == VpnClient.Windows &&
                    string.Equals(other.ConnectionName, client.ConnectionName, StringComparison.OrdinalIgnoreCase)))
                    throw new InvalidOperationException(Translate("多个客户端引用同一个系统 VPN。请合并重复项后再切换。"));
                try { RequireProfile(client.ConnectionName, profiles); }
                catch (InvalidOperationException error) { throw new InvalidOperationException(client.Name + " · " + error.Message, error); }
            }
        }
        foreach (var client in config.Vpns.Where(v => v.IsObserved && scene.Routes.Any(r => r.Enabled && r.Exit == v.Id)))
        {
            try { RequireObserved(client, config, network.Adapters()); }
            catch (InvalidOperationException error) { throw new InvalidOperationException(client.Name + " · " + error.Message, error); }
        }
    }

    internal static List<string> Inspect(Configuration config, IReadOnlyList<AdapterInfo> adapters, IReadOnlyList<SystemVpnProfile>? profiles)
    {
        var lines = new List<string>();
        if (profiles == null) lines.Add(InventoryWarning);
        if (config.Vpns.Count == 0) lines.Add(Translate("请先添加 VPN 客户端，再回到「场景」设置动作。"));
        foreach (var client in config.Vpns)
        {
            string summary;
            try
            {
                if (client.IsObserved)
                {
                    var adapter = RequireObserved(client, config, adapters);
                    summary = adapter.Name + " · " + Translate("已识别专用网卡。仅观察模式保留连接状态，无法证明已登录或服务可达。");
                }
                else if (client.Kind == VpnClient.Windows)
                {
                    var profile = RequireProfile(client.ConnectionName, profiles);
                    summary = profile.Summary();
                    if (config.Vpns.Any(other => other.Id != client.Id && other.Kind == VpnClient.Windows &&
                        string.Equals(other.ConnectionName, client.ConnectionName, StringComparison.OrdinalIgnoreCase)))
                        summary += Environment.NewLine + Translate("多个客户端引用同一个系统 VPN。请合并重复项后再切换。");
                    if (profile.ConnectionStatus == "Connected" && Unique(adapters, client.Binding)?.Active != true)
                        summary += Environment.NewLine + Translate("系统显示已连接，但未匹配 IPv4 网卡。要分配主机路由，请选择实际 VPN 网卡。");
                }
                else if (!client.UsesProgram)
                    summary = Translate("无法识别连接方式，请重新选择。");
                else if (!VpnClient.ValidExecutable(client.Executable))
                    summary = Translate("请选择本机已安装的 .exe 客户端程序。");
                else if (string.IsNullOrWhiteSpace(client.Binding) || Unique(adapters, client.Binding)?.Active != true)
                    summary = Translate("请先在客户端登录，再选择连接后出现的网卡。无需程序控制时，可改用仅观察模式。");
                else
                    summary = Translate("已找到程序与网卡。厂商参数、认证及自动断开能力需在客户端单独验证。");
            }
            catch (InvalidOperationException error) { summary = error.Message; }
            lines.Add(client.Name + " · " + summary);
        }
        lines.Add(ObserverHint);
        return lines;
    }
}
