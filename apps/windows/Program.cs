using System.Diagnostics;
using System.Text.Json;

namespace Luoshu;

internal static class Program
{
    [STAThread]
    public static int Main(string[] args)
    {
        ApplicationConfiguration.Initialize();
        string? output = Value(args, "--output");
        try
        {
            if (args.Contains("--self-test")) return SelfTest.Run(output, args.Contains("--live-network-test"));
            SelectLanguage(SystemLanguage);
            var store = new Store(Value(args, "--data-dir"));
            Localization.Load(store);
            var network = new WindowsNetwork();
            var guard = new RecoveryGuard(store);
            if (Value(args, "--guard") is { } id) return RecoveryGuard.Run(store, id);
            if (args.Contains("--inspect"))
            {
                // CI reports are shared. Keep local addresses, adapter names and proxy details out of them.
                var adapters = network.Adapters();
                WriteOutput(output, new { version = MainForm.VersionText, adapterCount = adapters.Count,
                    activeAdapters = adapters.Count(adapter => adapter.Active), vpnCount = network.SystemVpns().Count,
                    systemProxyEnabled = (network.Proxy().Flags & 2) != 0 });
                return 0;
            }
            if (args.Contains("--prepare-uninstall") || args.Contains("--prepare-update"))
            {
                RecoverySecurity.RequireTrusted(store);
                if (args.Contains("--prepare-uninstall")) VerifyPlainDirectory(store.DirectoryPath);
                if (args.Contains("--prepare-uninstall")) VerifyOtherAccounts(store);
                RequestExit(store);
                var coordinator = new Coordinator(store, network, guard);
                var result = args.Contains("--prepare-uninstall") ? coordinator.RestoreOriginal() : coordinator.RestoreSession();
                if (args.Contains("--prepare-uninstall")) RemoveConfiguration(store);
                WriteOutput(output, new { restored = true, result });
                return 0;
            }
            if (args.Contains("--recover") || Path.GetFileNameWithoutExtension(Environment.ProcessPath)
                ?.Equals("LuoshuRecovery", StringComparison.OrdinalIgnoreCase) == true)
            {
                Application.Run(new RecoveryForm(store, network, guard)); return 0;
            }
            using var singleton = new Mutex(true, UiMutexName(store), out bool created);
            if (!created)
            {
                File.WriteAllText(store.PathFor("show-request.txt"), DateTime.UtcNow.ToString("O"));
                return 0;
            }
            CleanupOldRecoveryCopies(store);
            Application.Run(new MainForm(store, network, guard));
            return 0;
        }
        catch (Exception error)
        {
            WriteOutput(output, new { restored = false, error = error.Message });
            if (!args.Contains("--self-test") && !args.Contains("--inspect") && !args.Contains("--guard") &&
                !args.Contains("--prepare-uninstall") && !args.Contains("--prepare-update"))
                MessageBox.Show(error.Message + Environment.NewLine + Translate("配置和恢复资料已保留。"), Translate("络枢"), MessageBoxButtons.OK, MessageBoxIcon.Warning);
            return 1;
        }
    }

    public static void WriteOutput(string? path, object value)
    {
        string json = JsonSerializer.Serialize(value, JsonData.Options);
        if (path != null)
        {
            Directory.CreateDirectory(Path.GetDirectoryName(Path.GetFullPath(path))!);
            File.WriteAllText(path, json);
        }
        else Console.WriteLine(json);
    }
    private static string? Value(string[] args, string key)
    {
        int index = Array.IndexOf(args, key);
        return index >= 0 && index + 1 < args.Length ? args[index + 1] : null;
    }
    private static string UiMutexName(Store store) =>
        @"Local\Luoshu.UI." + Convert.ToHexString(System.Security.Cryptography.SHA256.HashData(
            System.Text.Encoding.UTF8.GetBytes(store.DirectoryPath.ToUpperInvariant())));

    internal static void RequestExit(Store store)
    {
        var session = store.Read<Session>("session.json");
        bool Running()
        {
            // A window can be editing its first scene before any network session exists.
            if (Mutex.TryOpenExisting(UiMutexName(store), out var mutex))
            {
                mutex.Dispose();
                return true;
            }
            return session != null && ProcessIdentity.Alive(session.OwnerPid, session.OwnerStarted);
        }
        if (!Running()) return;
        File.WriteAllText(store.PathFor("exit-request.txt"), DateTime.UtcNow.ToString("O"));
        try
        {
            for (int attempt = 0; attempt < 100; attempt++)
            {
                if (!Running()) return;
                Thread.Sleep(300);
            }
            throw new InvalidOperationException(Translate("络枢仍有操作未完成，请在主窗口完成恢复并退出后重试。"));
        }
        finally { if (File.Exists(store.PathFor("exit-request.txt"))) File.Delete(store.PathFor("exit-request.txt")); }
    }
    private static void CleanupOldRecoveryCopies(Store store)
    {
        Session? session;
        try { session = store.Read<Session>("session.json"); }
        catch { return; }
        foreach (string path in Directory.EnumerateDirectories(store.DirectoryPath, "recovery-*"))
        {
            if (session != null && session.Status != "restored" && path.EndsWith("recovery-" + session.Id)) continue;
            try { Directory.Delete(path, true); }
            catch (IOException) { }
        }
    }
    private static void VerifyOtherAccounts(Store store)
    {
        RecoverySecurity.RequireTrusted(store);
        foreach (string path in Directory.EnumerateDirectories(RecoverySecurity.BaseDirectory))
        {
            if (path.Equals(store.DirectoryPath, StringComparison.OrdinalIgnoreCase) ||
                !Path.GetFileName(path).StartsWith("S-1-", StringComparison.Ordinal)) continue;
            var other = new Store(path).Read<Session>("session.json");
            if (other != null && other.Status != "restored")
                throw new InvalidOperationException(Translate("其他 Windows 账号仍有待恢复接管，请在对应账号恢复后卸载。"));
        }
    }
    private static void RemoveConfiguration(Store store)
    {
        RecoverySecurity.RequireTrusted(store);
        string backup = Path.Combine(RecoverySecurity.BaseDirectory, "uninstall-backup-" + Guid.NewGuid().ToString("N"));
        RecoverySecurity.EnsureDirectory(backup);
        foreach (string path in Directory.EnumerateFiles(store.DirectoryPath, "*.json"))
            File.Copy(path, Path.Combine(backup, Path.GetFileName(path)));
        try
        {
            foreach (string directory in Directory.EnumerateDirectories(store.DirectoryPath))
            {
                VerifyPlainDirectory(directory);
                for (int attempt = 0; ; attempt++)
                {
                    try { Directory.Delete(directory, true); break; }
                    catch (IOException) when (attempt < 30) { Thread.Sleep(200); }
                }
            }
            Directory.Delete(store.DirectoryPath, true);
        }
        catch
        {
            RecoverySecurity.EnsureDirectory(store.DirectoryPath);
            foreach (string path in Directory.EnumerateFiles(backup))
                if (!File.Exists(store.PathFor(Path.GetFileName(path))))
                    File.Copy(path, store.PathFor(Path.GetFileName(path)), false);
            throw new InvalidOperationException(Translate("网络已恢复，配置清理仍需重试。恢复记录保留在 ") + backup);
        }
        try { Directory.Delete(backup, true); }
        catch (IOException) { store.Receipt("uninstall-backup-cleanup", false, [backup]); }
    }
    private static void VerifyPlainDirectory(string path)
    {
        for (var directory = new DirectoryInfo(path); directory != null; directory = directory.Parent)
            if ((directory.Attributes & FileAttributes.ReparsePoint) != 0)
                throw new InvalidOperationException(Translate("配置目录包含重定向链接，请使用恢复工具恢复网络后手动核对清理位置。"));
    }
}

public sealed class RecoveryForm : Form
{
    internal static string SessionWarning => Translate("将恢复本次接管前记录的设置，并撤销本次添加的主机路由。VPN 连接状态可能变化，继续吗？");
    internal static string OriginalWarning => Translate("将恢复首次接管前记录的代理、网卡优先级和 VPN 设置，可能覆盖后续手动更改。继续吗？");
    internal static string DefaultWarning => Translate("将断开受管理的 VPN，保留仅观察 VPN 的状态，关闭系统代理和兼容 TUN、撤销络枢添加的路由，并让可用的 Wi-Fi 优先。可能中断当前连接，继续吗？");
    private readonly Font titleFont;
    private bool busy;

    public RecoveryForm(Store store, INetwork network, IRecoveryGuard guard)
    {
        SuspendLayout();
        Text = Translate("络枢恢复工具");
        AutoScaleDimensions = new SizeF(96, 96);
        AutoScaleMode = AutoScaleMode.Dpi;
        StartPosition = FormStartPosition.CenterScreen;
        Size = new Size(800, 540); MinimumSize = new Size(560, 410);
        Icon = System.Drawing.Icon.ExtractAssociatedIcon(Environment.ProcessPath!) ?? SystemIcons.Application;
        Font = SystemFonts.MessageBoxFont;
        BackColor = SystemColors.Window;
        ForeColor = SystemColors.WindowText;
        Padding = new Padding(20);
        var coordinator = new Coordinator(store, network, guard);
        titleFont = new Font(Font.FontFamily, Font.SizeInPoints + 5, FontStyle.Bold);
        var title = new Label { Text = Translate("恢复网络连接"), Font = titleFont, Dock = DockStyle.Top, Height = 48, AutoEllipsis = true };
        var info = new Label { Dock = DockStyle.Top, Height = 48, AutoEllipsis = true };
        var details = new TextBox { Dock = DockStyle.Fill, Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Vertical,
            BorderStyle = BorderStyle.None, BackColor = SystemColors.Window, AccessibleName = Translate("恢复范围与操作结果") };
        var footer = new FlowLayoutPanel { Dock = DockStyle.Bottom, AutoSize = true, AutoSizeMode = AutoSizeMode.GrowAndShrink,
            WrapContents = true, Padding = new Padding(0, 10, 0, 0) };
        static Button ActionButton(string label) => new() { Text = label, AutoSize = true, AutoSizeMode = AutoSizeMode.GrowAndShrink,
            Margin = new Padding(0, 3, 8, 3), Padding = new Padding(8, 5, 8, 5), FlatStyle = FlatStyle.Flat,
            FlatAppearance = { BorderColor = SystemColors.ControlDark } };
        var session = ActionButton(Translate("恢复本次接管"));
        var original = ActionButton(Translate("恢复接管前网络"));
        var defaults = ActionButton(Translate("恢复默认联网"));
        var about = ActionButton(Translate("关于"));
        var close = ActionButton(Translate("关闭"));
        footer.Controls.AddRange([session, original, defaults, about, close]);
        Controls.AddRange([details, info, title, footer]);
        CancelButton = close;
        ActiveControl = close;

        session.Click += async (_, _) => await Run(SessionWarning, () => coordinator.RestoreSession());
        original.Click += async (_, _) => await Run(OriginalWarning, coordinator.RestoreOriginal);
        defaults.Click += async (_, _) => await Run(DefaultWarning, () => coordinator.RestoreDefault(store.LoadConfiguration()));
        close.Click += (_, _) => Close();
        about.Click += (_, _) => MessageBox.Show(this, Translate("络枢恢复工具") + Environment.NewLine + MainForm.VersionText, Translate("关于"));
        FormClosing += (_, e) => { if (busy) e.Cancel = true; };
        details.Text = Translate("恢复本次接管\r\n撤销本次添加的主机路由，恢复本次接管前的可核验设置。") +
            Translate("\r\n\r\n恢复接管前网络\r\n恢复首次接管前记录的系统代理、网卡优先级、VPN 和兼容代理核心状态。") +
            Translate("\r\n\r\n恢复默认联网\r\n断开受管理的 VPN，保留仅观察 VPN 的状态，关闭系统代理和兼容 TUN，撤销络枢路由并优先使用可用的 Wi-Fi。");
        try
        {
            var baseline = store.Baseline();
            original.Enabled = baseline != null;
            info.Text = baseline == null ? Translate("暂无首次接管前的快照。") : Translate("首次接管前快照  ") +
                baseline.CapturedAt.ToLocalTime().ToString("yyyy-MM-dd HH:mm") +
                (baseline.Before.Core == null ? Environment.NewLine + Translate("首次接管时无法读取代理核心，将按会话记录恢复可核验的设置。") : "");
        }
        catch (Exception error)
        {
            original.Enabled = false;
            info.Text = Translate("暂时无法读取首次接管快照，原始资料已保留。");
            details.Text = error.Message + Environment.NewLine + Environment.NewLine + details.Text;
        }
        Load += (_, _) =>
        {
            var screen = Screen.FromControl(this).WorkingArea;
            MinimumSize = new Size(Math.Min(screen.Width, MinimumSize.Width), Math.Min(screen.Height, MinimumSize.Height));
            Size = new Size(Math.Min(screen.Width, Width), Math.Min(screen.Height, Height));
            CenterToScreen();
        };
        ResumeLayout(true);

        async Task Run(string warning, Func<List<string>> action)
        {
            if (busy || MessageBox.Show(this, warning, Translate("确认恢复网络"), MessageBoxButtons.OKCancel,
                MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) != DialogResult.OK) return;
            busy = true; footer.Enabled = false;
            title.Text = Translate("正在恢复网络");
            details.Text = Translate("正在核验设置，完成后可关闭。需要认证时请在原客户端完成。");
            try
            {
                details.Text = string.Join(Environment.NewLine, await Task.Run(action));
                title.Text = Translate("恢复操作已完成");
            }
            catch (Exception error)
            {
                title.Text = Translate("网络恢复未完成");
                details.Text = error.Message + Environment.NewLine + Translate("恢复资料已保留，请按提示处理后重试。");
            }
            finally { busy = false; footer.Enabled = true; }
        }
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing) titleFont.Dispose();
        base.Dispose(disposing);
    }
}
