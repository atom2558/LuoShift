using System.ComponentModel;
using System.Net;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Luoshu;

public sealed class Configuration
{
    public int Schema { get; set; } = 1;
    public string WiredAdapter { get; set; } = "";
    public string WifiAdapter { get; set; } = "";
    public ProxyClient Proxy { get; set; } = new();
    public List<VpnClient> Vpns { get; set; } = [];
    public List<Scene> Scenes { get; set; } = Defaults.Scenes();

    public void Validate()
    {
        if (Schema != 1) throw new InvalidOperationException(Translate("配置版本需要升级后读取。"));
        if (Proxy == null || Vpns == null || Scenes == null || Scenes.Count == 0 ||
            Scenes.Any(scene => scene == null || scene.Routes == null || scene.Checks == null || scene.Vpns == null) ||
            Vpns.Any(vpn => vpn == null))
            throw new InvalidOperationException(Translate("配置缺少场景、代理或客户端信息，请检查配置文件。"));
        if (Scenes.Any(scene => string.IsNullOrWhiteSpace(scene.Id)) ||
            Scenes.Select(scene => scene.Id).Distinct().Count() != Scenes.Count)
            throw new InvalidOperationException(Translate("场景标识需要唯一。"));
        if (!string.IsNullOrWhiteSpace(WiredAdapter) && WiredAdapter.Equals(WifiAdapter, StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException(Translate("有线专网与 Wi-Fi 不能绑定同一网卡。"));
        if (Vpns.Any(v => v.Kind != VpnClient.Windows && !v.UsesProgram && !v.IsObserved))
            throw new InvalidOperationException(Translate("无法识别连接方式，请重新选择。"));
        if (Vpns.Any(v => string.IsNullOrWhiteSpace(v.Name)))
            throw new InvalidOperationException(Translate("请填写 VPN 名称。"));
        if (Vpns.Any(v => string.IsNullOrWhiteSpace(v.Id)) || Vpns.Select(v => v.Id).Distinct().Count() != Vpns.Count)
            throw new InvalidOperationException(Translate("VPN 标识需要唯一。"));
        if (Vpns.Any(v => new[] { "wired", "wifi", "auto", "always", "internet" }.Contains(v.Id)))
            throw new InvalidOperationException(Translate("VPN 标识与内置网络类型重复。"));
        foreach (var scene in Scenes)
        {
            if (string.IsNullOrWhiteSpace(scene.Name)) throw new InvalidOperationException(Translate("请填写场景名称。"));
            if (scene.Tun is not ("保持" or "开启" or "关闭") || scene.Mode is not ("保持" or "rule" or "global" or "direct"))
                throw new InvalidOperationException(Translate("代理模式或 TUN 动作无效。"));
            if (scene.Vpns.Any(action => action == null) || scene.Routes.Any(route => route == null) ||
                scene.Checks.Any(check => check == null))
                throw new InvalidOperationException(FormatText("场景「{0}」有空白配置项，请检查后重试。", scene.Name));
            if (scene.Vpns.Select(action => action.Client).Distinct().Count() != scene.Vpns.Count)
                throw new InvalidOperationException(FormatText("场景「{0}」中每个 VPN 仅可设置一个动作。", scene.Name));
            foreach (var action in scene.Vpns)
            {
                if (action.Action != "保持" && Vpns.Any(client => client.Id == action.Client && client.IsObserved))
                    throw new InvalidOperationException(FormatText("场景「{0}」含仅观察 VPN，请将对应动作改为保持。", scene.Name));
                if (!Vpns.Any(client => client.Id == action.Client) || action.Action is not ("保持" or "连接" or "断开"))
                    throw new InvalidOperationException(Translate("请核对场景中的 VPN 客户端和动作。"));
            }
            var destinations = new Dictionary<string, RouteTarget>(StringComparer.OrdinalIgnoreCase);
            foreach (var route in scene.Routes.Where(r => r.Enabled))
            {
                if (!RouteTarget.TryHostKey(route.Host, out string key))
                    throw new InvalidOperationException(FormatText("场景「{0}」的路由目标需要填写完整 IPv4 地址或域名，无需填写端口。", scene.Name));
                if (route.Exit != "wired" && !Vpns.Any(v => v.Id == route.Exit))
                    throw new InvalidOperationException(Translate("请为路由选择已配置的出口。"));
                if (!string.IsNullOrEmpty(route.Gateway) && !RouteTarget.IsIPv4(route.Gateway))
                    throw new InvalidOperationException(Translate("网关需要填写完整 IPv4 地址。"));
                if (destinations.TryGetValue(key, out var existing) &&
                    (route.Exit != existing.Exit || route.Gateway != existing.Gateway))
                    throw new InvalidOperationException(route.Host + Translate(" 在同一场景有多个出口或网关。主机的全部端口共用一个出口。"));
                destinations[key] = route;
            }
            foreach (var check in scene.Checks.Where(c => c.Enabled))
            {
                check.GetUri();
                if (check.Dependency is not ("auto" or "always" or "wired" or "internet") &&
                    !Vpns.Any(v => v.Id == check.Dependency))
                    throw new InvalidOperationException(FormatText("检测项「{0}」的依赖已移除，请重新选择。", check.Name));
            }
        }
        if (Proxy.Kind is not (ProxyClient.Unmanaged or ProxyClient.Automatic or ProxyClient.Manual or "通用 HTTP 代理"))
            throw new InvalidOperationException(Translate("请选择代理接入方式。"));
        if (Proxy.Kind is ProxyClient.Unmanaged or ProxyClient.Automatic) return;
        if (Proxy.HttpPort is < 1 or > 65535) throw new InvalidOperationException(Translate("代理端口范围为 1 至 65535。"));
        if (!Proxy.Host.Equals("localhost", StringComparison.OrdinalIgnoreCase) &&
            (!IPAddress.TryParse(Proxy.Host, out var proxyAddress) || !IPAddress.IsLoopback(proxyAddress)))
            throw new InvalidOperationException(Translate("代理地址需要使用本机回环地址。"));
        if (Proxy.Kind == ProxyClient.Manual && (!Uri.TryCreate(Proxy.Controller, UriKind.Absolute, out var controller) ||
            !controller.IsLoopback || controller.Scheme is not ("http" or "https") ||
            controller.UserInfo.Length > 0 || controller.Query.Length > 0 || controller.Fragment.Length > 0))
            throw new InvalidOperationException(Translate("兼容控制接口需要填写本机 HTTP 或 HTTPS 地址。"));
    }
}

public sealed record ProxyClient
{
    public const string Unmanaged = "不管理代理";
    public const string Automatic = "自动读取 Clash / Mihomo";
    public const string Manual = "Clash / Mihomo";
    public string Kind { get; set; } = Automatic;
    public string Host { get; set; } = "127.0.0.1";
    public int HttpPort { get; set; } = 7890;
    public string Controller { get; set; } = "http://127.0.0.1:9090";
    public string ProtectedToken { get; set; } = "";
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public string? ConfigPath { get; set; }
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public string? DetectedConfigPath { get; init; }
    [JsonIgnore]
    public bool HasController => Kind is Automatic or Manual;
}

public sealed class VpnClient
{
    public const string Windows = "Windows 系统 VPN";
    public const string Observe = "仅观察已有连接";
    [JsonIgnore] public bool IsObserved => Kind == Observe;
    [JsonIgnore] public bool UsesProgram => Kind is "SecGateAccess / 安恒" or "其他客户端" or "外部客户端";
    [JsonIgnore] public string Binding => IsObserved || !string.IsNullOrWhiteSpace(Adapter) ? Adapter : ConnectionName;

    public static bool ValidExecutable(string? path)
    {
        try
        {
            return !string.IsNullOrWhiteSpace(path) && Path.IsPathFullyQualified(path) &&
                Path.GetPathRoot(path) is { Length: 3 } root && root[1] == ':' &&
                new DriveInfo(root).DriveType == DriveType.Fixed &&
                string.Equals(Path.GetExtension(path), ".exe", StringComparison.OrdinalIgnoreCase) &&
                File.Exists(path);
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or ArgumentException)
        { return false; }
    }

    public string Id { get; set; } = Guid.NewGuid().ToString("N");
    public string Name { get; set; } = Translate("新 VPN");
    public string Kind { get; set; } = Windows;
    public string ConnectionName { get; set; } = "";
    public string Adapter { get; set; } = "";
    public string Executable { get; set; } = "";
    public string ConnectArguments { get; set; } = "";
    public string DisconnectArguments { get; set; } = "";
}

public sealed class Scene
{
    public string Id { get; set; } = Guid.NewGuid().ToString("N");
    public string Name { get; set; } = Translate("新场景");
    public bool WifiFirst { get; set; } = true;
    public bool SystemProxy { get; set; }
    public string Tun { get; set; } = "保持";
    public string Mode { get; set; } = "保持";
    public List<VpnAction> Vpns { get; set; } = [];
    public List<RouteTarget> Routes { get; set; } = [];
    public List<CheckTarget> Checks { get; set; } = [];
    public override string ToString() => Name;
}

public sealed class VpnAction
{
    public string Client { get; set; } = "";
    public string Action { get; set; } = "保持";
}

public sealed class RouteTarget
{
    internal static bool IsIPv4(string value) => IPAddress.TryParse(value, out var address) &&
        address.AddressFamily == System.Net.Sockets.AddressFamily.InterNetwork && address.ToString() == value;

    internal static bool TryHostKey(string? host, out string key)
    {
        key = "";
        if (string.IsNullOrWhiteSpace(host)) return false;
        if (IPAddress.TryParse(host, out _))
        {
            if (!IsIPv4(host)) return false;
            key = host;
            return true;
        }
        if (Uri.CheckHostName(host) != UriHostNameType.Dns || host.All(c => char.IsAsciiDigit(c) || c == '.')) return false;
        try { key = new System.Globalization.IdnMapping().GetAscii(host.TrimEnd('.')); }
        catch (ArgumentException) { return false; }
        return true;
    }

    public bool Enabled { get; set; } = true;
    public string Host { get; set; } = "";
    public string Exit { get; set; } = "wired";
    public string Gateway { get; set; } = "";
}

public sealed class CheckTarget
{
    public bool Enabled { get; set; } = true;
    public string Name { get; set; } = Translate("新检测");
    public string Url { get; set; } = "https://";
    public string Dependency { get; set; } = "auto";
    public Uri GetUri()
    {
        if (!Uri.TryCreate(Url, UriKind.Absolute, out var uri) || uri.Scheme is not ("http" or "https" or "ssh") ||
            uri.Host.Length == 0 || uri.Port == 0 || (uri.Scheme != "ssh" && uri.UserInfo.Length > 0) || uri.UserInfo.Contains(':'))
            throw new InvalidOperationException(Translate("请填写完整的 HTTP、HTTPS 或 SSH 地址，端口范围 1 至 65535。"));
        return uri;
    }
}

public static class Defaults
{
    public static List<Scene> Scenes()
    {
        // Public presets contain no private endpoints or assumed VPN connections.
        return new[] { Translate("共存优先"), Translate("专网 + Wi-Fi"), Translate("专网 + 代理客户端") }.Select((name, index) => new Scene
        {
            Name = name, SystemProxy = index != 1,
            Tun = index == 0 ? "保持" : "关闭", Mode = index == 1 ? "保持" : "rule"
        }).ToList();
    }
}

public static class JsonData
{
    public static readonly JsonSerializerOptions Options = new() { WriteIndented = true, PropertyNameCaseInsensitive = true };
    public static T Clone<T>(T value) => JsonSerializer.Deserialize<T>(JsonSerializer.Serialize(value, Options), Options)!;
}

public sealed record AdapterInfo(string Id, string Name, int Index, bool Active, bool Wifi, string[] Addresses, bool? Physical = null, bool Ethernet = true);
public sealed record InterfaceMetric(string AdapterId, int Index, bool Automatic, uint Metric);
public sealed record RouteInfo(string Host, string AdapterId, int Index, string Gateway, int Metric);
public sealed record ProxyState(int Flags, string Server, string Bypass, string Pac);
public sealed record CoreState(string Mode, bool? Tun);
public sealed record VpnState(string Id, bool Connected);
public sealed record ProbeResult(string Name, string Status, string Detail);
public sealed record RouteLease(RouteInfo Route);
public sealed class Snapshot
{
    public ProxyState Proxy { get; set; } = new(1, "", "", "");
    public List<InterfaceMetric> Metrics { get; set; } = [];
    public List<VpnState> Vpns { get; set; } = [];
    public CoreState? Core { get; set; }
}
public sealed class Session
{
    public string Id { get; set; } = Guid.NewGuid().ToString("N");
    public int OwnerPid { get; set; }
    public long OwnerStarted { get; set; }
    public string Status { get; set; } = "ready";
    public Configuration Configuration { get; set; } = new();
    public Snapshot Before { get; set; } = new();
    public List<RouteLease> Routes { get; set; } = [];
    public ProxyState? AppliedProxy { get; set; }
    // Older sessions do not record individual VPN ownership.
    public List<VpnState>? AppliedVpns { get; set; }
    public List<InterfaceMetric> AppliedMetrics { get; set; } = [];
    public CoreState? AppliedCore { get; set; }
    public string Error { get; set; } = "";
}
