using System.Runtime.InteropServices;

namespace Luoshu;

// No native load during recovery. Keep the library alive for the process lifetime.
internal static class SharedCore
{
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    private delegate int Version();
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    private delegate int Validate(int scheme, int port, int user, int password);
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    private delegate int Dependency(int explicitDependency, int matchedRoute, int loopback);

    private static readonly Lazy<(Validate Validate, Dependency Dependency)> Api = new(Load);

    private static InvalidOperationException Unavailable(Exception? cause = null) =>
        new(Translate("共享核心缺失或版本不兼容，请重新安装络枢。"), cause);

    private static (Validate, Dependency) Load()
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
            return (Bind<Validate>("luoshift_validate_target"), Bind<Dependency>("luoshift_probe_dependency"));
        }
        catch (Exception error) when (error is DllNotFoundException or EntryPointNotFoundException or BadImageFormatException)
        {
            throw Unavailable(error);
        }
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
