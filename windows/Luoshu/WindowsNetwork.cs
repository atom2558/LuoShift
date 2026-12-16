using System.Diagnostics;
using System.Globalization;
using System.Net;
using System.Net.Http.Headers;
using System.Net.NetworkInformation;
using System.Net.Sockets;
using System.Text;
using System.Text.Json;
using Microsoft.Win32;

namespace Luoshu;

public interface INetwork
{
    List<AdapterInfo> Adapters();
    List<SystemVpnProfile> SystemVpns();
    List<InterfaceMetric> Metrics();
    void SetMetric(InterfaceMetric metric);
    ProxyState Proxy();
    void SetProxy(ProxyState state);
    ProxyClient? FindProxy(ProxyClient client);
    CoreState? Core(ProxyClient client);
    void SetCore(ProxyClient client, CoreState state);
    int? ReachableProxyPort(ProxyClient client);
    bool Connected(VpnClient client);
    void SwitchVpn(VpnClient client, bool connected);
    List<RouteInfo> Routes(string host);
    void AddRoute(RouteInfo route);
    void RemoveRoute(RouteInfo route);
    string[] Resolve(string host, ProxyClient client);
    int EffectiveInterface(string host);
    bool HasGlobalTunnel();
}

public sealed class WindowsNetwork : INetwork
{
    public static string Run(string executable, IEnumerable<string> arguments, int timeoutSeconds = 25)
    {
        var start = new ProcessStartInfo(executable) { UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardOutput = true, RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8 };
        foreach (string key in start.Environment.Keys.ToList())
            if (new[] { "DOTNET_", "CORECLR_", "COREHOST_", "COR_", "COMPLUS_", "APPDOMAIN_MANAGER_" }
                .Any(prefix => key.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))) start.Environment.Remove(key);
        start.Environment.Remove("DEVPATH");
        start.Environment["PSModulePath"] = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System),
            @"WindowsPowerShell\v1.0\Modules");
        foreach (var argument in arguments) start.ArgumentList.Add(argument);
        using var job = new ProcessJob();
        using var process = Process.Start(start) ?? throw new InvalidOperationException(Translate("无法启动系统组件。"));
        job.Attach(process);
        var output = process.StandardOutput.ReadToEndAsync();
        var error = process.StandardError.ReadToEndAsync();
        if (!process.WaitForExit(timeoutSeconds * 1000))
        {
            process.Kill(entireProcessTree: true);
            process.WaitForExit();
            throw new TimeoutException(Translate("系统组件操作超时，恢复资料已保留。"));
        }
        if (process.ExitCode != 0) throw new InvalidOperationException(error.GetAwaiter().GetResult().Trim() is { Length: > 0 } detail
            ? detail : Translate("系统组件返回错误 ") + process.ExitCode);
        return output.GetAwaiter().GetResult().Trim();
    }

    public static T PowerShell<T>(string script, object? payload = null)
    {
        var data = Convert.ToBase64String(Encoding.UTF8.GetBytes(JsonSerializer.Serialize(payload, JsonData.Options)));
        var source = "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; " +
            "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); " +
            "$p=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('" + data + "'))|ConvertFrom-Json; " + script;
        var encoded = Convert.ToBase64String(Encoding.Unicode.GetBytes(source));
        var path = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System),
            @"WindowsPowerShell\v1.0\powershell.exe");
        string result = Run(path, ["-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]);
        return JsonSerializer.Deserialize<T>(result, JsonData.Options)
            ?? throw new InvalidOperationException(Translate("Windows 网络组件返回的数据需要核对。"));
    }

    private readonly object adapterLock = new(), profileLock = new();
    private Dictionary<Guid, bool>? hardware;
    private long hardwareExpires, profileExpires;
    private List<SystemVpnProfile>? profiles;

    internal sealed record HardwareRow(string InterfaceGuid, bool? HardwareInterface);

    private Dictionary<Guid, bool>? Hardware()
    {
        lock (adapterLock)
        {
            if (Environment.TickCount64 < hardwareExpires) return hardware;
            try
            {
                var rows = PowerShell<List<HardwareRow>>(
                    "ConvertTo-Json -InputObject @(Get-NetAdapter -IncludeHidden -ErrorAction Stop | " +
                    "Select-Object InterfaceGuid,HardwareInterface) -Compress");
                hardware = rows.Where(r => r.HardwareInterface != null && Guid.TryParse(r.InterfaceGuid, out _))
                    .GroupBy(r => Guid.Parse(r.InterfaceGuid)).Where(g => g.Count() == 1)
                    .ToDictionary(g => g.Key, g => g.Single().HardwareInterface!.Value);
            }
            catch (Exception error) when (error is InvalidOperationException or IOException or TimeoutException or
                System.ComponentModel.Win32Exception or JsonException or UnauthorizedAccessException)
            { hardware = null; }
            hardwareExpires = Environment.TickCount64 + 5000;
            return hardware;
        }
    }

    internal static bool? IsPhysical(NetworkInterfaceType type, string id, IReadOnlyDictionary<Guid, bool>? hardware)
    {
        if (type is NetworkInterfaceType.Ppp or NetworkInterfaceType.Tunnel or NetworkInterfaceType.Loopback) return false;
        if (type == NetworkInterfaceType.Wireless80211) return true;
        return hardware != null && Guid.TryParse(id, out var key) && hardware.TryGetValue(key, out var physical)
            ? physical : null;
    }

    public List<AdapterInfo> Adapters()
    {
        var inventory = Hardware();
        return NetworkInterface.GetAllNetworkInterfaces()
        .Where(network => network.NetworkInterfaceType != NetworkInterfaceType.Loopback &&
            network.Supports(NetworkInterfaceComponent.IPv4))
        .Select(network =>
        {
            try
            {
                var ipv4 = network.GetIPProperties().GetIPv4Properties();
                var addresses = network.GetIPProperties().UnicastAddresses
                    .Where(address => address.Address.AddressFamily == AddressFamily.InterNetwork)
                    .Select(address => address.Address.ToString()).ToArray();
                return new AdapterInfo(network.Id, network.Name, ipv4?.Index ?? 0,
                    network.OperationalStatus == OperationalStatus.Up && addresses.Length > 0,
                    network.NetworkInterfaceType == NetworkInterfaceType.Wireless80211, addresses,
                    IsPhysical(network.NetworkInterfaceType, network.Id, inventory),
                    network.NetworkInterfaceType is NetworkInterfaceType.Ethernet or NetworkInterfaceType.FastEthernetFx
                        or NetworkInterfaceType.FastEthernetT or NetworkInterfaceType.GigabitEthernet);
            }
            catch (NetworkInformationException)
            { return new AdapterInfo(network.Id, network.Name, 0, false, false, []); }
        }).Where(network => network.Index > 0).ToList();
    }

    public List<SystemVpnProfile> SystemVpns()
    {
        lock (profileLock)
        {
            profiles = null;
            profileExpires = 0;
            try
            {
                profiles = PowerShell<List<SystemVpnProfile>>(
                    "$items=@(Get-VpnConnection -ErrorAction Stop)+@(Get-VpnConnection -AllUserConnection -ErrorAction Stop); " +
                    "ConvertTo-Json -InputObject @($items | Where-Object { $_.Name } | " +
                    "Select-Object Name,AllUserConnection,@{n='TunnelType';e={[string]$_.TunnelType}}," +
                    "@{n='ConnectionStatus';e={[string]$_.ConnectionStatus}} | Sort-Object Name) -Compress");
                return profiles.ToList();
            }
            finally { profileExpires = Environment.TickCount64 + 2000; }
        }
    }

    private List<SystemVpnProfile>? CachedProfiles()
    {
        lock (profileLock)
            return Environment.TickCount64 < profileExpires ? profiles : VpnCompatibility.ReadProfiles(this);
    }

    public List<InterfaceMetric> Metrics()
    {
        var rows = PowerShell<List<MetricRow>>(
            "ConvertTo-Json -InputObject @(Get-NetIPInterface -AddressFamily IPv4 | " +
            "Select-Object InterfaceIndex,InterfaceMetric,@{n='Automatic';e={[string]$_.AutomaticMetric}}) -Compress");
        return ReadMetrics(rows, Adapters());
    }

    internal static List<InterfaceMetric> ReadMetrics(IEnumerable<MetricRow> rows, List<AdapterInfo> adapters)
    {
        var metrics = new List<InterfaceMetric>();
        foreach (var row in rows)
        {
            var adapter = adapters.Find(item => item.Index == row.InterfaceIndex);
            if (adapter == null || row.Automatic is not ("Enabled" or "Disabled")) continue;
            uint metric = 0;
            bool parsed = row.InterfaceMetric.ValueKind switch
            {
                JsonValueKind.Number => row.InterfaceMetric.TryGetUInt32(out metric),
                JsonValueKind.String => uint.TryParse(row.InterfaceMetric.GetString(),
                    NumberStyles.None, CultureInfo.InvariantCulture, out metric),
                _ => false
            };
            if (parsed) metrics.Add(new InterfaceMetric(adapter.Id, adapter.Index, row.Automatic == "Enabled", metric));
        }
        return metrics;
    }

    public void SetMetric(InterfaceMetric metric)
    {
        var adapter = Adapters().Find(item => item.Id == metric.AdapterId)
            ?? throw new InvalidOperationException(Translate("网络接口已移除，优先级恢复记录已保留。"));
        PowerShell<bool>("if($p.Automatic){ Set-NetIPInterface -InterfaceIndex $p.Index -AddressFamily IPv4 -AutomaticMetric Enabled } " +
            "else { Set-NetIPInterface -InterfaceIndex $p.Index -AddressFamily IPv4 -InterfaceMetric $p.Metric -AutomaticMetric Disabled }; 'true'",
            metric with { Index = adapter.Index });
        var actual = Metrics().Find(item => item.AdapterId == metric.AdapterId);
        if (actual is null || actual.Automatic != metric.Automatic || (!metric.Automatic && actual.Metric != metric.Metric))
            throw new InvalidOperationException(Translate("网络接口优先级未保持。"));
    }

    public ProxyState Proxy() => NativeProxy.Read();
    public void SetProxy(ProxyState state)
    {
        if (Proxy() == state) return;
        using var policy = Registry.LocalMachine.OpenSubKey(@"Software\Policies\Microsoft\Windows\CurrentVersion\Internet Settings");
        if (policy?.GetValue("ProxySettingsPerUser") is int value && value == 0)
            throw new InvalidOperationException(Translate("系统代理由组织的计算机策略管理，请在代理客户端中配置。"));
        NativeProxy.Write(state);
    }

    public ProxyClient? FindProxy(ProxyClient client)
    {
        if (client.Kind != ProxyClient.Automatic) return null;
        var paths = ProxyDiscovery.Sources(client,
            Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
            Environment.GetFolderPath(Environment.SpecialFolder.UserProfile));
        ProxyClient? found = null;
        foreach (string path in paths)
        {
            if (ProxyDiscovery.Read(path) is not { } config) continue;
            var candidate = client with
            {
                Controller = config.Controller.AbsoluteUri,
                Host = config.Controller.IdnHost,
                DetectedConfigPath = path
            };
            try { ReadCore(candidate, TimeSpan.FromSeconds(1)); }
            catch (Exception error) when (error is HttpRequestException or IOException or OperationCanceledException or
                InvalidOperationException or JsonException or FormatException) { continue; }
            if (found != null && found.Controller != candidate.Controller)
                throw new InvalidOperationException(Translate("检测到多个可用的代理内核，请在「代理接入」选择要管理的配置文件。"));
            found ??= candidate;
        }
        return found;
    }

    public CoreState? Core(ProxyClient client) =>
        client.HasController && (client.Kind != ProxyClient.Automatic || client.DetectedConfigPath != null) ? ReadCore(client) : null;

    private static CoreState ReadCore(ProxyClient client, TimeSpan? timeout = null)
    {
        using var response = Request(client, HttpMethod.Get, "configs", timeout: timeout);
        using var value = JsonDocument.Parse(response);
        var root = value.RootElement;
        string? mode = root.ValueKind == JsonValueKind.Object && root.TryGetProperty("mode", out var item)
            && item.ValueKind == JsonValueKind.String ? item.GetString() : null;
        if (string.IsNullOrWhiteSpace(mode)) throw new InvalidOperationException(Translate("控制接口未返回兼容代理内核的运行模式。"));
        bool? tun = root.TryGetProperty("tun", out var section) && section.ValueKind == JsonValueKind.Object &&
            section.TryGetProperty("enable", out var enabled) && enabled.ValueKind is JsonValueKind.True or JsonValueKind.False
            ? enabled.GetBoolean() : null;
        return new CoreState(mode, tun);
    }

    public void SetCore(ProxyClient client, CoreState state)
    {
        object target = state.Tun is { } enabled
            ? new { mode = state.Mode, tun = new { enable = enabled } }
            : new { mode = state.Mode };
        using var response = Request(client, HttpMethod.Patch, "configs", target);
        if (Core(client) != state) throw new InvalidOperationException(Translate("代理模式或 TUN 未保持，请检查客户端兼容接口。"));
    }

    public int? ReachableProxyPort(ProxyClient client)
    {
        if (client.Kind == ProxyClient.Unmanaged) return null;
        int port = client.HttpPort;
        if (client.HasController)
        {
            using var response = Request(client, HttpMethod.Get, "configs");
            using var config = JsonDocument.Parse(response);
            port = ConfiguredHttpPort(config.RootElement) ?? (client.Kind == ProxyClient.Automatic ? 0 : port);
        }
        if (port == 0) return null;
        using var socket = new TcpClient();
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(2));
        try { socket.ConnectAsync(client.Host, port, timeout.Token).AsTask().GetAwaiter().GetResult(); }
        catch (Exception error) when (error is SocketException or OperationCanceledException) { return null; }
        return port;
    }

    internal static int? ConfiguredHttpPort(JsonElement config)
    {
        foreach (string name in new[] { "mixed-port", "port" })
            if (config.TryGetProperty(name, out var value) && value.ValueKind == JsonValueKind.Number &&
                value.TryGetInt32(out int port) && port is > 0 and <= 65535) return port;
        return null;
    }

    private static MemoryStream Request(ProxyClient client, HttpMethod method, string path, object? body = null,
        TimeSpan? timeout = null)
    {
        if (!Uri.TryCreate(client.Controller, UriKind.Absolute, out var controller) || !controller.IsLoopback ||
            controller.Scheme is not ("http" or "https"))
            throw new InvalidOperationException(Translate("控制接口需要使用本机地址。"));
        string token;
        if (client.Kind == ProxyClient.Automatic)
        {
            if (client.DetectedConfigPath == null || ProxyDiscovery.Read(client.DetectedConfigPath) is not { } source ||
                source.Controller != controller)
                throw new InvalidOperationException(Translate("自动读取的代理配置不再对应原控制接口，请核对客户端后重试。"));
            token = source.Token;
        }
        else token = TokenProtection.Unprotect(client.ProtectedToken);
        using var http = new HttpClient(new SocketsHttpHandler { UseProxy = false, AllowAutoRedirect = false })
        { Timeout = timeout ?? TimeSpan.FromSeconds(5) };
        using var request = new HttpRequestMessage(method, client.Controller.TrimEnd('/') + "/" + path);
        if (token.Length > 0) request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token);
        if (body != null) request.Content = new StringContent(JsonSerializer.Serialize(body), Encoding.UTF8, "application/json");
        using var response = http.Send(request);
        if (!response.IsSuccessStatusCode)
            throw new InvalidOperationException(Translate("兼容控制接口返回 ") + (int)response.StatusCode + Translate("，请检查端口与令牌。"));
        return new MemoryStream(response.Content.ReadAsByteArrayAsync().GetAwaiter().GetResult());
    }

    public bool Connected(VpnClient client)
    {
        if (client.Kind == VpnClient.Windows)
        {
            var inventory = CachedProfiles();
            if (inventory != null)
            {
                var matches = inventory.Where(p => string.Equals(p.Name, client.ConnectionName, StringComparison.OrdinalIgnoreCase)).ToList();
                if (matches.Count == 1 && matches[0].ConnectionStatus is "Connected" or "Disconnected")
                    return matches[0].ConnectionStatus == "Connected";
            }
        }
        // Legacy configurations can still observe an explicit adapter when enumeration fails.
        // Mutations always require a new, unambiguous Windows profile lookup below.
        var adapter = VpnCompatibility.Unique(Adapters(), client.Binding);
        return adapter?.Active == true && (!client.IsObserved || (adapter.Physical == false && !adapter.Wifi));
    }

    public void SwitchVpn(VpnClient client, bool connected)
    {
        if (client.IsObserved) throw new InvalidOperationException(VpnCompatibility.ObserverHint);
        if (client.Kind == VpnClient.Windows)
        {
            var profile = VpnCompatibility.RequireProfile(client.ConnectionName, VpnCompatibility.ReadProfiles(this));
            if ((profile.ConnectionStatus == "Connected") == connected) return;
            var arguments = new List<string> { profile.Name };
            if (!connected) arguments.Add("/disconnect");
            try { Run(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System), "rasdial.exe"), arguments, 45); }
            catch (InvalidOperationException error)
            {
                throw new InvalidOperationException(client.Name + " · " +
                    Translate("Windows 未能完成拨号操作。请在系统 VPN 设置中完成认证，或手动连接后改用仅观察模式。") +
                    Environment.NewLine + error.Message, error);
            }
            lock (profileLock) profileExpires = 0;
        }
        else
        {
            if (!client.UsesProgram) throw new InvalidOperationException(Translate("无法识别连接方式，请重新选择。"));
            if (Connected(client) == connected) return;
            if (!VpnClient.ValidExecutable(client.Executable))
                throw new InvalidOperationException(client.Name + Translate(" 需要选择本机磁盘上的 .exe 客户端程序。"));
            if (string.IsNullOrWhiteSpace(client.Adapter) && string.IsNullOrWhiteSpace(client.ConnectionName))
                throw new InvalidOperationException(client.Name + Translate(" 需要设置连接成功后出现的网卡名称或 GUID。"));
            string arguments = connected ? client.ConnectArguments : client.DisconnectArguments;
            if (!connected && arguments.Length == 0)
                throw new InvalidOperationException(FormatText("请在 {0} 客户端断开连接，然后重试恢复。可在设置中填写厂商支持的断开参数。", client.Name));
            Process.Start(new ProcessStartInfo(client.Executable, arguments) { UseShellExecute = false })?.Dispose();
        }
        var end = DateTime.UtcNow.AddSeconds(connected ? 40 : 18);
        while (DateTime.UtcNow < end)
        {
            if (client.Kind == VpnClient.Windows)
            {
                var profile = VpnCompatibility.RequireProfile(client.ConnectionName, CachedProfiles(), allowTransition: true);
                if (profile.ConnectionStatus == (connected ? "Connected" : "Disconnected")) return;
            }
            else if (Connected(client) == connected) return;
            Thread.Sleep(500);
        }
        throw new InvalidOperationException(client.Name + Translate("尚未达到目标状态，请完成客户端登录，并核对检测网卡名称。"));
    }

    public List<RouteInfo> Routes(string host)
    {
        var rows = PowerShell<List<RouteRow>>(
            "ConvertTo-Json -InputObject @(Get-NetRoute -AddressFamily IPv4 -PolicyStore ActiveStore | " +
            "Where-Object DestinationPrefix -eq ($p.Host+'/32') | Select-Object InterfaceIndex,NextHop,RouteMetric) -Compress", new { Host = host });
        var adapters = Adapters();
        return rows.Select(row => new RouteInfo(host, adapters.Find(item => item.Index == row.InterfaceIndex)?.Id ?? "",
            row.InterfaceIndex, row.NextHop, row.RouteMetric)).ToList();
    }
    public void AddRoute(RouteInfo route)
    {
        var adapter = Adapters().Find(item => item.Id == route.AdapterId && item.Active)
            ?? throw new InvalidOperationException(Translate("路由出口当前未连接。"));
        route = route with { Index = adapter.Index };
        if (Routes(route.Host).Contains(route)) return;
        PowerShell<bool>("New-NetRoute -DestinationPrefix ($p.Host+'/32') -InterfaceIndex $p.Index " +
            "-NextHop $p.Gateway -RouteMetric $p.Metric -PolicyStore ActiveStore | Out-Null; 'true'", route);
        if (!Routes(route.Host).Contains(route)) throw new InvalidOperationException(Translate("主机路由添加后核验失败。"));
    }
    public void RemoveRoute(RouteInfo route)
    {
        if (!Routes(route.Host).Contains(route)) return;
        var adapter = Adapters().Find(item => item.Index == route.Index);
        if (adapter?.Id != route.AdapterId) throw new InvalidOperationException(Translate("接口身份发生变化，已保留待核对路由。"));
        PowerShell<bool>("Get-NetRoute -AddressFamily IPv4 -PolicyStore ActiveStore | Where-Object { " +
            "$_.DestinationPrefix -eq ($p.Host+'/32') -and $_.InterfaceIndex -eq $p.Index -and " +
            "$_.NextHop -eq $p.Gateway -and $_.RouteMetric -eq $p.Metric } | Remove-NetRoute -Confirm:$false; 'true'", route);
        if (Routes(route.Host).Contains(route)) throw new InvalidOperationException(Translate("主机路由清理后核验失败。"));
    }

    public string[] Resolve(string host, ProxyClient client)
    {
        if (IPAddress.TryParse(host, out var address)) return [address.ToString()];
        var addresses = Dns.GetHostAddressesAsync(host, AddressFamily.InterNetwork).WaitAsync(TimeSpan.FromSeconds(6))
            .GetAwaiter().GetResult().Select(value => value.ToString()).Distinct().ToArray();
        if (addresses.Any(IsFake))
        {
            if (!client.HasController)
                throw new InvalidOperationException(Translate("系统 DNS 返回了代理的虚拟地址。请在代理客户端为该域名设置真实地址解析后重试。"));
            if (client.Kind == ProxyClient.Automatic && client.DetectedConfigPath == null)
                client = FindProxy(client) ?? throw new InvalidOperationException(Translate("无法读取代理控制接口，请在「代理接入」核对客户端配置。"));
            using var response = Request(client, HttpMethod.Get, "dns/query?name=" + Uri.EscapeDataString(host) + "&type=A");
            using var value = JsonDocument.Parse(response);
            addresses = value.RootElement.GetProperty("Answer").EnumerateArray()
                .Where(answer => answer.GetProperty("type").GetInt32() == 1)
                .Select(answer => answer.GetProperty("data").GetString()!).Distinct().ToArray();
        }
        if (addresses.Length == 0 || addresses.Any(value => !IPAddress.TryParse(value, out var ip) ||
            ip.AddressFamily != AddressFamily.InterNetwork || IsFake(value)))
            throw new InvalidOperationException(Translate("域名需要解析为真实 IPv4 地址，请核对代理客户端 DNS。"));
        return addresses;
    }
    [System.Runtime.InteropServices.DllImport("iphlpapi.dll")]
    private static extern uint GetBestInterface(uint address, out uint index);
    public int EffectiveInterface(string host)
    {
        var address = BitConverter.ToUInt32(IPAddress.Parse(host).GetAddressBytes());
        uint result = GetBestInterface(address, out uint index);
        if (result != 0) throw new System.ComponentModel.Win32Exception((int)result);
        return (int)index;
    }
    public bool HasGlobalTunnel()
    {
        bool splitDefault = PowerShell<bool>("$routes=@(Get-NetRoute -AddressFamily IPv4 -PolicyStore ActiveStore | " +
            "Where-Object { $_.DestinationPrefix -in @('0.0.0.0/1','128.0.0.0/1') }); " +
            "ConvertTo-Json -InputObject ([bool]($routes.Count -gt 0)) -Compress");
        return splitDefault || NetworkInterface.GetAllNetworkInterfaces().Any(item =>
            item.OperationalStatus == OperationalStatus.Up && (
                item.NetworkInterfaceType is NetworkInterfaceType.Ppp or NetworkInterfaceType.Tunnel ||
                new[] { "tun", "mihomo", "clash", "tap" }.Any(word => item.Name.Contains(word, StringComparison.OrdinalIgnoreCase))));
    }
    private static bool IsFake(string value)
    {
        var bytes = IPAddress.Parse(value).GetAddressBytes();
        return bytes.Length == 4 && bytes[0] == 198 && bytes[1] is 18 or 19;
    }
    internal sealed record MetricRow(int InterfaceIndex, JsonElement InterfaceMetric, string? Automatic);
    private sealed record RouteRow(int InterfaceIndex, string NextHop, int RouteMetric);
}
