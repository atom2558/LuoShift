using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using Microsoft.Win32.SafeHandles;

namespace Luoshu;

internal static class PermissionTest
{
    [StructLayout(LayoutKind.Sequential)]
    private struct SidAttributes { public IntPtr Sid; public uint Attributes; }
    [DllImport("advapi32.dll", SetLastError = true)]
    private static extern bool OpenProcessToken(IntPtr process, uint access, out SafeAccessTokenHandle token);
    [DllImport("advapi32.dll", SetLastError = true)]
    private static extern bool CreateRestrictedToken(SafeAccessTokenHandle token, uint flags, uint disabledCount,
        SidAttributes[] disabled, uint deletedCount, IntPtr deleted, uint restrictedCount, IntPtr restricted,
        out SafeAccessTokenHandle result);
    public static void AssertUnelevatedDenied(string path)
    {
        using var process = Process.GetCurrentProcess();
        if (!OpenProcessToken(process.Handle, 0x000A, out var original)) throw new Win32Exception();
        using (original)
        {
            var administrator = new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null);
            var bytes = new byte[administrator.BinaryLength]; administrator.GetBinaryForm(bytes, 0);
            IntPtr sid = Marshal.AllocHGlobal(bytes.Length);
            try
            {
                Marshal.Copy(bytes, 0, sid, bytes.Length);
                if (!CreateRestrictedToken(original, 1, 1, [new SidAttributes { Sid = sid }], 0,
                    IntPtr.Zero, 0, IntPtr.Zero, out var restricted)) throw new Win32Exception();
                using (restricted)
                {
                    bool writeDenied = false, aclDenied = false;
                    WindowsIdentity.RunImpersonated(restricted, () =>
                    {
                        try { File.WriteAllText(path, "unexpected write"); }
                        catch (UnauthorizedAccessException) { writeDenied = true; }
                        try
                        {
                            var info = new FileInfo(path); var security = info.GetAccessControl();
                            info.SetAccessControl(security);
                        }
                        catch (UnauthorizedAccessException) { aclDenied = true; }
                    });
                    if (!writeDenied || !aclDenied)
                        throw new InvalidOperationException("An unelevated token could modify recovery data or its ACL.");
                }
            }
            finally { Marshal.FreeHGlobal(sid); }
        }
    }
}
