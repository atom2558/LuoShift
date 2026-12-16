using System.Runtime.InteropServices;

namespace Luoshu;

// No native load during recovery. Keep the library alive for the process lifetime.
internal static class SharedCore
{
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    private delegate int Version();
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    private delegate int Plan(int request, int current);
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    private delegate int Validate(int scheme, int port, int user, int password);
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    private delegate int Dependency(int explicitDependency, int matchedRoute, int loopback);

    private static readonly Lazy<(Validate Validate, Dependency Dependency, Plan Vpn, Plan Tun, Dependency Restore)> Api = new(Load);

    private static InvalidOperationException Unavailable(Exception? cause = null) =>
        new(Translate("共享核心缺失或版本不兼容，请重新安装络枢。"), cause);

    private static (Validate, Dependency, Plan, Plan, Dependency) Load()
    {
        string file = OperatingSystem.IsWindows() ? "luoshift_core.dll" :
            OperatingSystem.IsMacOS() ? "libluoshift_core.dylib" : "libluoshift_core.so";
        string path = Path.Combine(AppContext.BaseDirectory, file);
        if (!File.Exists(path) || (File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
            throw Unavailable();
        try
        {
            var handle = NativeLibrary.Load(path);
            T Bind<T>(string name) where T : Delegate =>
                Marshal.GetDelegateForFunctionPointer<T>(NativeLibrary.GetExport(handle, name));
            if (Bind<Version>("luoshift_abi_version")() != 1) throw Unavailable();
            return (Bind<Validate>("luoshift_validate_target"), Bind<Dependency>("luoshift_probe_dependency"),
                Bind<Plan>("luoshift_vpn_plan"), Bind<Plan>("luoshift_tun_plan"),
                Bind<Dependency>("luoshift_should_restore_vpn"));
        }
        catch (Exception error) when (error is DllNotFoundException or EntryPointNotFoundException or BadImageFormatException)
        {
            throw Unavailable(error);
        }
    }

    internal static (bool Target, bool Change) SwitchPlan(string action, bool current)
    {
        int request = action switch { "保持" => 0, "关闭" or "断开" => 1, "开启" or "连接" => 2, _ => -1 };
        var decide = action is "关闭" or "开启" ? Api.Value.Tun : Api.Value.Vpn;
        int plan = decide(request, current ? 1 : 0);
        if (plan is not (0 or 1 or 2 or 3 or 6 or 7)) throw Unavailable();
        return ((plan & 1) != 0, (plan & 4) != 0);
    }

    internal static bool ShouldRestoreVpn(bool automatic, bool original, bool current)
    {
        if (original == current) return false;
        // Keep recovery available without the library and never auto-prompt for sign-in.
        try
        {
            int result = Api.Value.Restore(automatic ? 1 : 0, original ? 1 : 0, current ? 1 : 0);
            return result == 1 && !(automatic && original);
        }
        catch (InvalidOperationException) { return !(automatic && original); }
    }

    internal static bool ValidTarget(Uri uri)
    {
        int scheme = uri.Scheme switch { "http" => 1, "https" => 2, "ssh" => 3, _ => 0 };
        // System.Uri normalizes empty userinfo and trailing colons away.
        string raw = uri.OriginalString;
        int start = raw.IndexOf("://", StringComparison.Ordinal);
        if (start < 0) return false;
        var authority = raw.AsSpan(start + 3);
        int end = authority.IndexOfAny('/', '?', '#');
        if (end >= 0) authority = authority[..end];
        int at = authority.IndexOf('@');
        int user = at < 0 ? 0 : at == 0 || at != authority.LastIndexOf('@') ? 2 : 1;
        int password = at >= 0 && authority[..at].Contains(':') ? 1 : 0;
        int port = authority.EndsWith(":") ? 0 : uri.Port;
        return Api.Value.Validate(scheme, port, user, password) == 0;
    }

    internal static string SelectDependency(string requested, string? route, bool loopback) =>
        Api.Value.Dependency(requested == "auto" ? 0 : 1, route == null ? 0 : 1, loopback ? 1 : 0) switch
        {
            1 => requested,
            2 when route != null => route,
            3 => "always",
            4 => "internet",
            _ => throw Unavailable()
        };
}
