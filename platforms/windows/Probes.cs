using System.Net;
using System.Net.Http;
using System.Net.Security;
using System.Net.Sockets;
using System.Security.Authentication;
using System.Text;

namespace Luoshu;

public static class Probes
{
    internal static string Dependency(Scene scene, CheckTarget target, Uri uri)
    {
        var host = uri.IdnHost.TrimEnd('.');
        var route = scene.Routes.Find(route => route.Enabled &&
            RouteTarget.TryHostKey(route.Host, out var key) &&
            key.Equals(host, StringComparison.OrdinalIgnoreCase));
        bool loopback = host.Equals("localhost", StringComparison.OrdinalIgnoreCase) ||
            (IPAddress.TryParse(host, out var address) && IPAddress.IsLoopback(address));
        return SharedCore.SelectDependency(target.Dependency, route?.Exit, loopback);
    }

    public static async Task<List<ProbeResult>> Run(Configuration configuration, Scene scene, INetwork network)
    {
        using var semaphore = new SemaphoreSlim(4);
        var tasks = scene.Checks.Select(async target =>
        {
            if (!target.Enabled) return new ProbeResult(target.Name, "已跳过", Translate("此目标已停用检测。"));
            Uri uri;
            string dependency;
            try
            {
                uri = target.GetUri();
                dependency = Dependency(scene, target, uri);
            }
            catch (Exception error) { return new ProbeResult(target.Name, "失败", error.Message); }
            if (dependency == "wired" && Coordinator.FindAdapter(network, configuration, "wired") == null)
                return new ProbeResult(target.Name, "已跳过", Translate("有线专网接口当前未连接。"));
            if (dependency is not ("always" or "internet" or "wired"))
            {
                var vpn = configuration.Vpns.Find(client => client.Id == dependency);
                if (vpn?.IsObserved == true)
                {
                    try { VpnCompatibility.RequireObserved(vpn, configuration, network.Adapters()); }
                    catch (InvalidOperationException error) { return new ProbeResult(target.Name, "已跳过", vpn.Name + " · " + error.Message); }
                }
                else if (vpn == null || !network.Connected(vpn))
                    return new ProbeResult(target.Name, "已跳过", (vpn?.Name ?? Translate("依赖 VPN")) + Translate("当前未连接。"));
                else if (Coordinator.FindAdapter(network, configuration, dependency) == null)
                    return new ProbeResult(target.Name, "已跳过", vpn.Name + " · " +
                        Translate("未找到唯一且已连接的 IPv4 网卡。请先连接 VPN，再按 GUID 重新选择网卡。"));
            }
            if (dependency == "internet" && !network.Adapters().Any(adapter => adapter.Active))
                return new ProbeResult(target.Name, "已跳过", Translate("当前没有已连接网络接口。"));
            await semaphore.WaitAsync();
            try { return await One(target, uri, configuration.Proxy, network); }
            finally { semaphore.Release(); }
        });
        var results = await Task.WhenAll(tasks);
        return results.ToList();
    }

    private static async Task<ProbeResult> One(CheckTarget target, Uri uri, ProxyClient proxy, INetwork network)
    {
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(8));
        try
        {
            IPAddress[] addresses = uri.HostNameType == UriHostNameType.IPv6
                ? [IPAddress.Parse(uri.IdnHost)]
                : await Task.Run(() => network.Resolve(uri.IdnHost, proxy).Select(IPAddress.Parse).ToArray())
                    .WaitAsync(timeout.Token);
            if (addresses.Length == 0) throw new InvalidOperationException(Translate("目标没有可用的 IPv4 地址。"));
            if (uri.Scheme == "ssh")
            {
                using var tcp = new TcpClient(addresses[0].AddressFamily);
                await tcp.ConnectAsync(addresses, uri.Port > 0 ? uri.Port : 22, timeout.Token);
                // Some servers split the identification line over several packets.
                var buffer = new byte[255];
                int length = 0;
                while (length < buffer.Length)
                {
                    int read = await tcp.GetStream().ReadAsync(buffer.AsMemory(length), timeout.Token);
                    if (read == 0) break;
                    length += read;
                    int newline = Array.IndexOf(buffer, (byte)'\n', 0, length);
                    if (newline >= 0) { length = newline; break; }
                }
                string banner = Encoding.ASCII.GetString(buffer, 0, length).Trim();
                return banner.StartsWith("SSH-", StringComparison.Ordinal)
                    ? new ProbeResult(target.Name, "有响应", banner)
                    : new ProbeResult(target.Name, "失败", Translate("TCP 已连接，SSH 协议标识尚未确认。"));
            }
            using var handler = new SocketsHttpHandler { UseProxy = false, AllowAutoRedirect = false };
            handler.ConnectCallback = async (context, cancellation) =>
            {
                var socket = new Socket(addresses[0].AddressFamily, SocketType.Stream, ProtocolType.Tcp);
                try
                {
                    await socket.ConnectAsync(addresses, context.DnsEndPoint.Port, cancellation);
                    return new NetworkStream(socket, ownsSocket: true);
                }
                catch { socket.Dispose(); throw; }
            };
            using var http = new HttpClient(handler);
            using var request = new HttpRequestMessage(HttpMethod.Head, uri);
            using var response = await http.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, timeout.Token);
            return new ProbeResult(target.Name, "有响应", "HTTP " + (int)response.StatusCode);
        }
        catch (OperationCanceledException) { return new ProbeResult(target.Name, "失败", Translate("检测达到 8 秒时限。")); }
        catch (HttpRequestException error) when (error.InnerException is AuthenticationException)
        { return new ProbeResult(target.Name, "证书待确认", Translate("服务已返回 TLS 证书，请在浏览器核对证书与登录状态。")); }
        catch (Exception error) { return new ProbeResult(target.Name, "失败", error.Message); }
    }
}
