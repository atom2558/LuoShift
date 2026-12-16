using System.Security.AccessControl;
using System.Security.Principal;

namespace Luoshu;

public static class RecoverySecurity
{
    public static string BaseDirectory => Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.CommonApplicationData), "Luoshu");
    public static string DefaultDirectory()
    {
        EnsureDirectory(BaseDirectory);
        string sid = WindowsIdentity.GetCurrent().User?.Value ?? throw new InvalidOperationException(Translate("无法确认当前 Windows 账号。"));
        string path = Path.Combine(BaseDirectory, sid);
        EnsureDirectory(path);
        return path;
    }
    private static DirectorySecurity Permissions()
    {
        var administrators = new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null);
        var system = new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null);
        var rights = new SecurityIdentifier("S-1-3-4");
        var security = new DirectorySecurity();
        security.SetAccessRuleProtection(true, false);
        security.SetOwner(administrators);
        var inheritance = InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit;
        security.AddAccessRule(new FileSystemAccessRule(administrators, FileSystemRights.FullControl,
            inheritance, PropagationFlags.None, AccessControlType.Allow));
        security.AddAccessRule(new FileSystemAccessRule(system, FileSystemRights.FullControl,
            inheritance, PropagationFlags.None, AccessControlType.Allow));
        // An unelevated token of the same user must not gain WRITE_DAC merely
        // because it owns a newly created file inside this directory.
        security.AddAccessRule(new FileSystemAccessRule(rights, FileSystemRights.ReadPermissions,
            inheritance, PropagationFlags.None, AccessControlType.Allow));
        return security;
    }
    public static void EnsureDirectory(string path)
    {
        var directory = new DirectoryInfo(path);
        if (!directory.Exists) FileSystemAclExtensions.Create(directory, Permissions());
        VerifyDirectory(path);
    }
    public static void VerifyDirectory(string path)
    {
        var directory = new DirectoryInfo(path);
        if ((directory.Attributes & FileAttributes.ReparsePoint) != 0)
            throw new InvalidOperationException(Translate("恢复目录包含重定向链接，请先核对其位置。"));
        var security = directory.GetAccessControl();
        var owner = security.GetOwner(typeof(SecurityIdentifier)) as SecurityIdentifier
            ?? throw new InvalidOperationException(Translate("无法确认恢复目录的所有者。"));
        if (!owner.IsWellKnown(WellKnownSidType.BuiltinAdministratorsSid) && !owner.IsWellKnown(WellKnownSidType.LocalSystemSid))
            throw new InvalidOperationException(Translate("恢复目录的所有者需要核对，现有资料已保留。"));
        var write = FileSystemRights.Write | FileSystemRights.Delete |
            FileSystemRights.ChangePermissions | FileSystemRights.TakeOwnership | FileSystemRights.DeleteSubdirectoriesAndFiles;
        bool ownerRightsRestricted = false;
        foreach (FileSystemAccessRule rule in security.GetAccessRules(true, true, typeof(SecurityIdentifier)))
        {
            if (rule.AccessControlType != AccessControlType.Allow) continue;
            var sid = (SecurityIdentifier)rule.IdentityReference;
            if (sid.Value == "S-1-3-4" && (rule.FileSystemRights & write) == 0) ownerRightsRestricted = true;
            if (!sid.IsWellKnown(WellKnownSidType.BuiltinAdministratorsSid) && !sid.IsWellKnown(WellKnownSidType.LocalSystemSid)
                && (rule.FileSystemRights & write) != 0)
                throw new InvalidOperationException(Translate("恢复目录可由未提升权限的账号写入，请核对权限后重试。"));
        }
        if (!ownerRightsRestricted) throw new InvalidOperationException(Translate("恢复目录缺少文件所有者权限保护。"));
    }
    public static void RequireTrusted(Store store)
    {
        string root = Path.GetFullPath(BaseDirectory).TrimEnd(Path.DirectorySeparatorChar);
        string path = Path.GetFullPath(store.DirectoryPath);
        if (!path.StartsWith(root + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException(Translate("自动恢复需要使用受保护的数据目录，请从开始菜单正常启动络枢。"));
        for (var directory = new DirectoryInfo(path); directory != null &&
            directory.FullName.Length >= root.Length; directory = directory.Parent)
            VerifyDirectory(directory.FullName);
    }
}
