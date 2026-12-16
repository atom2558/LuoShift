using System.ComponentModel;
using System.Diagnostics;
using Microsoft.Win32;

namespace Luoshu;

public sealed partial class MainForm : Form
{
    private readonly Store store;
    private readonly INetwork network;
    private readonly Coordinator coordinator;
    private Configuration configuration;
    private Scene? selected;
    private bool starterProfiles, loading = true, busy, quitting, sleeping, refreshAfterOperation, dirty, damaged;
    private int generation, proxyGeneration;
    private string? lastApplied;
    private readonly ListBox scenes = new() { Dock = DockStyle.Fill, DisplayMember = "Name" };
    private readonly TextBox name = new() { Width = 230 };
    private readonly CheckBox wifiFirst = new() { Text = "Wi-Fi 优先", AutoSize = true };
    private readonly CheckBox systemProxy = new() { Text = "开启系统代理", AutoSize = true };
    private readonly ComboBox tun = Choices(["保持", "开启", "关闭"]);
    private readonly ComboBox mode = Choices(["保持", "rule", "global", "direct"]);
    private readonly ComboBox wired = Choices([]);
    private readonly ComboBox wifi = Choices([]);
    private readonly ComboBox proxyKind = Choices([ProxyClient.Automatic, ProxyClient.Manual, "通用 HTTP 代理", ProxyClient.Unmanaged]);
    private readonly TextBox proxyHost = new() { Width = 140 };
    private readonly NumericUpDown proxyPort = new() { Minimum = 1, Maximum = 65535, Width = 100 };
    private readonly TextBox controller = new() { Width = 250 };
    private readonly TextBox token = new() { Width = 200, UseSystemPasswordChar = true };
    private readonly TextBox proxyConfig = new() { Width = 235, ReadOnly = true, PlaceholderText = "自动查找常见配置" };
    private readonly Label proxyStatus = new() { AutoSize = true, MaximumSize = new Size(750, 0) };
    private readonly Label networkStatus = new() { AutoSize = true, MaximumSize = new Size(750, 0) };
    private readonly TextBox status = new() { Dock = DockStyle.Fill, Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Vertical };
    private readonly DataGridView routes = Grid(), checks = Grid(), actions = Grid(), clients = Grid(), results = Grid();
    private readonly List<Button> sceneButtons = [];
    private readonly NotifyIcon tray;
    private readonly System.Windows.Forms.Timer controlTimer = new() { Interval = 700 };
    private readonly ToolStripMenuItem trayScenes = new("快速切换");

    public MainForm(Store store, INetwork network, IRecoveryGuard guard)
    {
        this.store = store; this.network = network; coordinator = new Coordinator(store, network, guard);
        try
        {
            starterProfiles = !File.Exists(store.PathFor("config.json"));
            configuration = store.LoadConfiguration();
            try { configuration.Validate(); }
            catch (InvalidOperationException error) when (CanEdit(configuration))
            {
                damaged = true;
                status.Text = error.Message + Translate(" 请在当前配置中修正后保存，原文件会保留备份。");
            }
        }
        catch (Exception error)
        {
            damaged = true;
            configuration = new();
            status.Text = error.Message + Translate(" 已加载初始模板。保存前请核对配置，原文件会保留备份。");
        }
        InitializeWorkspace();
        var menu = new ContextMenuStrip();
        menu.Items.Add("打开络枢", null, (_, _) => ShowMain());
        menu.Items.Add(trayScenes);
        menu.Items.Add("恢复默认联网…", null, async (_, _) => await RestoreDefault());
        menu.Items.Add("恢复工具", null, (_, _) => LaunchRecovery());
        menu.Items.Add("关于络枢", null, (_, _) => About());
        menu.Items.Add(new ToolStripSeparator());
        menu.Items.Add("恢复并退出络枢", null, async (_, _) => await Quit());
        tray = new NotifyIcon { Text = "络枢", Icon = Icon, ContextMenuStrip = menu, Visible = true };
        tray.DoubleClick += (_, _) => ShowMain();
        FormClosing += HandleFormClosing;
        scenes.SelectedIndexChanged += (_, _) => SelectScene();
        SystemEvents.PowerModeChanged += PowerChanged;
        controlTimer.Tick += async (_, _) =>
        {
            try
            {
                var showRequest = store.PathFor("show-request.txt");
                if (File.Exists(showRequest))
                { File.Delete(showRequest); ShowMain(); }
                var request = store.PathFor("exit-request.txt");
                if (File.Exists(request) && !busy && !quitting)
                {
                    var created = File.GetLastWriteTimeUtc(request);
                    File.Delete(request);
                    if (DateTime.UtcNow - created < TimeSpan.FromMinutes(1)) await Quit();
                }
            }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException)
            { status.Text = Translate("无法读取启动或退出请求。 ") + error.Message; }
        };
        InitializeLanguage(menu);
        controlTimer.Start();
        LoadSettings(); ReloadScenes();
        if (!damaged) status.Text = Translate("请先核对「客户端与网卡」和「代理接入」，再预览切换计划。关闭窗口后，络枢会在托盘继续运行。");
        Shown += async (_, _) => await RefreshNetwork();
    }

    // Keep structurally readable profiles available for repair after validation rules change.
    private static bool CanEdit(Configuration value) =>
        value is { Schema: 1, Proxy: not null, Scenes.Count: > 0, Vpns: not null } &&
        value.Vpns.All(client => client != null && !string.IsNullOrWhiteSpace(client.Id)) &&
        value.Scenes.All(scene => scene is { Vpns: not null, Checks: not null, Routes: not null } &&
            scene.Vpns.All(action => action != null) && scene.Checks.All(check => check != null) &&
            scene.Routes.All(route => route != null));

    private static DataGridViewTextBoxColumn TextColumn(string property, string label) =>
        new() { DataPropertyName = property, HeaderText = label, Name = property, DefaultCellStyle = new DataGridViewCellStyle { DataSourceNullValue = "" } };
    private static DataGridViewCheckBoxColumn CheckColumn(string property, string label) => new() { DataPropertyName = property, HeaderText = label, Name = property, FillWeight = 32, MinimumWidth = 56 };
    private static DataGridViewComboBoxColumn ComboColumn(string property, string label) =>
        new() { DataPropertyName = property, HeaderText = label, Name = property, FlatStyle = FlatStyle.Flat };
    private sealed record Choice(string Id, string Label);
    private void SetChoices(DataGridView grid, string column, IEnumerable<Choice> options)
    {
        var combo = grid.Columns[column] as DataGridViewComboBoxColumn
            ?? throw new InvalidOperationException(Translate("设置表格缺少所需选项列。"));
        combo.DataSource = null;
        combo.DisplayMember = "Label"; combo.ValueMember = "Id"; combo.DataSource = options.DistinctBy(choice => choice.Id).ToList();
    }
    private void BindChoices()
    {
        var vpns = configuration.Vpns.Select(client => new Choice(client.Id, client.Name)).ToList();
        if (selected != null)
            vpns.AddRange(selected.Vpns.Select(action => new Choice(action.Client, configuration.Vpns.Find(client => client.Id == action.Client)?.Name ?? Translate("缺失客户端 ") + action.Client)));
        SetChoices(actions, "Client", vpns);
        SetChoices(routes, "Exit", new[] { new Choice("wired", Translate("有线专网")) }.Concat(vpns)
            .Concat(selected?.Routes.Select(route => new Choice(route.Exit, route.Exit)) ?? []));
        SetChoices(checks, "Dependency", new[] { new Choice("auto", Translate("自动判断")), new Choice("always", Translate("始终检测")),
            new Choice("internet", Translate("互联网")), new Choice("wired", Translate("有线专网")) }.Concat(vpns)
            .Concat(selected?.Checks.Select(check => new Choice(check.Dependency, check.Dependency)) ?? []));
    }
    private void LoadSettings()
    {
        proxyConfig.Text = configuration.Proxy.ConfigPath ?? "";
        proxyKind.SelectedItem = configuration.Proxy.Kind; proxyHost.Text = configuration.Proxy.Host;
        proxyPort.Value = Math.Clamp(configuration.Proxy.HttpPort, 1, 65535); controller.Text = configuration.Proxy.Controller;
        clients.DataSource = new BindingList<VpnClient>(configuration.Vpns);
        var empty = new Choice("", Translate("自动识别"));
        foreach (var (box, saved) in new[] { (wired, configuration.WiredAdapter), (wifi, configuration.WifiAdapter) })
        {
            var values = new List<Choice> { empty };
            if (!string.IsNullOrEmpty(saved)) values.Add(new(saved, saved));
            box.DisplayMember = "Label"; box.ValueMember = "Id"; box.DataSource = values; box.SelectedValue = saved;
        }
    }
    private void CommitGridEdits()
    {
        if (!Validate()) throw new InvalidOperationException(Translate("请先完成当前输入。"));
        foreach (var grid in new[] { routes, checks, actions, clients })
        {
            if (grid.IsCurrentCellInEditMode && !grid.EndEdit()) throw new InvalidOperationException(Translate("请先完成表格中的输入。"));
            if (grid.DataSource != null && BindingContext?[grid.DataSource] is CurrencyManager manager) manager.EndCurrentEdit();
        }
    }
    private void Pull()
    {
        CommitGridEdits();
        if (selected != null)
        {
            selected.Name = name.Text.Trim(); selected.WifiFirst = wifiFirst.Checked; selected.SystemProxy = systemProxy.Checked;
            selected.Tun = tun.SelectedItem as string ?? "保持"; selected.Mode = mode.SelectedItem as string ?? "保持";
        }
        configuration.WiredAdapter = wired.SelectedValue as string ?? configuration.WiredAdapter;
        configuration.WifiAdapter = wifi.SelectedValue as string ?? configuration.WifiAdapter;
        configuration.Proxy.Kind = proxyKind.SelectedItem as string ?? ProxyClient.Unmanaged;
        configuration.Proxy.Host = proxyHost.Text.Trim(); configuration.Proxy.HttpPort = (int)proxyPort.Value;
        configuration.Proxy.Controller = controller.Text.Trim();
        configuration.Proxy.ConfigPath = proxyConfig.Text.Length == 0 ? null : proxyConfig.Text;
        if (token.Text.Length > 0)
        {
            configuration.Proxy.ProtectedToken = TokenProtection.Protect(token.Text);
            token.Clear(); UpdateTokenHint();
        }
    }
    private void ReloadScenes(string? id = null)
    {
        loading = true;
        scenes.DataSource = new BindingList<Scene>(configuration.Scenes);
        scenes.SelectedItem = configuration.Scenes.Find(scene => scene.Id == id) ?? configuration.Scenes.FirstOrDefault();
        loading = false; selected = null; SelectScene(); RebuildTray();
    }
    private void RebuildTray()
    {
        trayScenes.DropDownItems.Clear();
        foreach (var scene in configuration.Scenes)
        {
            var id = scene.Id;
            trayScenes.DropDownItems.Add(scene.Name.Replace("&", "&&"), null, async (_, _) =>
            {
                if (busy || sleeping || dirty || damaged)
                {
                    ShowMain();
                    status.Text = Translate("请在主窗口核对并保存配置后，再从托盘切换场景。");
                    return;
                }
                scenes.SelectedItem = configuration.Scenes.Find(value => value.Id == id);
                if (selected?.Id == id) await ApplyScene();
            });
        }
    }
    private bool Confirm(string question)
    {
        if (!Visible) ShowMain();
        return MessageBox.Show(this, question, Translate("络枢"), MessageBoxButtons.OKCancel, MessageBoxIcon.Warning,
            MessageBoxDefaultButton.Button2) == DialogResult.OK;
    }
    private bool Preview(bool applying = false)
    {
        if (selected == null) return false;
        try
        {
            Pull();
            var plan = coordinator.Preview(configuration, selected);
            var checksCount = selected.Checks.Count(check => check.Enabled);
            if (checksCount > 0) plan.Add(FormatText("切换后将按网络依赖检测 {0} 个目标。", checksCount));
            if (dirty) plan.Add(Translate("本次使用尚未保存的设置，切换不会自动保存。"));
            return ShowPlan(selected.Name, plan, applying);
        }
        catch (Exception error) { status.Text = error.Message; return false; }
    }
    private async Task ApplyScene()
    {
        if (selected == null || busy || sleeping) return;
        try
        {
            Pull(); configuration.Validate();
            if (damaged) { ShowMain(); status.Text = Translate("原配置需要修复。请先核对并保存，再切换场景。"); return; }
            if ((dirty || !File.Exists(store.PathFor("baseline.json")) || selected.Vpns.Any(v => v.Action == "断开")) && !Preview(applying: true)) return;
            var config = JsonData.Clone(configuration); var scene = JsonData.Clone(selected);
            await Work(() => coordinator.Apply(config, scene), config, scene);
        }
        catch (Exception error) { status.Text = error.Message; ShowMain(); }
    }
    private async Task Check()
    {
        if (busy || selected == null || sleeping) return;
        tabs.SelectedIndex = 2;
        try
        {
            Pull(); configuration.Validate();
            SetBusy(true);
            await RunChecks(JsonData.Clone(configuration), JsonData.Clone(selected), "");
        }
        catch (Exception error) { status.Text = Translate("检测未完成。 ") + error.Message; }
        finally { SetBusy(false); }
    }
    private async Task RunChecks(Configuration config, Scene scene, string details)
    {
        ClearResults();
        if (scene.Checks.Count == 0) { status.Text = details.Length == 0 ? probeSummary.Text : details; return; }
        int observedGeneration = generation;
        status.Text = FormatText("正在检测「{0}」的目标…", scene.Name);
        try
        {
            var values = await Task.Run(() => Probes.Run(config, scene, network));
            if (observedGeneration != generation || sleeping || IsDisposed) return;
            results.DataSource = values.Select(value => value with { Status = Translate(value.Status) }).ToList();
            int skipped = values.Count(value => value.Status == "已跳过");
            int responded = values.Count(value => value.Status == "有响应");
            int certificate = values.Count(value => value.Status == "证书待确认");
            int failed = values.Count - skipped - responded - certificate;
            probeSummary.Text = FormatText("有响应 {0}   ·   证书待确认 {1}   ·   失败 {2}   ·   跳过 {3}", responded, certificate, failed, skipped);
            status.Text = scene.Name + " · " + probeSummary.Text + Environment.NewLine + details;
        }
        catch (Exception error) { status.Text = Translate("检测未完成。 ") + error.Message + Environment.NewLine + details; }
    }
    private async Task Work(Func<List<string>> action, Configuration? config = null, Scene? scene = null)
    {
        if (busy || sleeping) return;
        SetBusy(true); ClearResults();
        int current = ++generation;
        status.Text = Translate("正在处理并核验网络设置。需要认证时，请在原客户端完成登录。");
        try
        {
            string details = string.Join(Environment.NewLine, await Task.Run(action));
            lastApplied = scene?.Name;
            status.Text = details;
            if (config != null && scene != null && current == generation && !sleeping)
                await RunChecks(config, scene, details);
        }
        catch (Exception error) { status.Text = error.Message; ShowMain(); }
        finally { refreshAfterOperation = true; SetBusy(false); }
    }
    private Task ConfirmWork(string question, Func<List<string>> action) =>
        !busy && !sleeping && Confirm(question) ? Work(action) : Task.CompletedTask;

    private async Task RestoreDefault()
    {
        if (busy || sleeping) return;
        try
        {
            if (!Confirm(RecoveryForm.DefaultWarning)) return;
            var saved = store.LoadConfiguration();
            await Work(() => coordinator.RestoreDefault(saved));
        }
        catch (Exception error) { status.Text = error.Message; ShowMain(); }
    }
    private async Task RefreshNetwork()
    {
        if (busy || sleeping) return;
        int current = ++generation;
        interfaces.Text = Translate("正在读取本机网络状态…");
        try
        {
            var adapters = await Task.Run(network.Adapters);
            var systemVpns = await Task.Run(() => VpnCompatibility.ReadProfiles(network));
            if (current != generation || sleeping || IsDisposed) return;
            foreach (var (box, saved) in new[] { (wired, wired.SelectedValue as string ?? configuration.WiredAdapter),
                (wifi, wifi.SelectedValue as string ?? configuration.WifiAdapter) })
            {
                var values = new List<Choice> { new("", Translate("自动识别")) };
                values.AddRange(adapters.Select(adapter => new Choice(adapter.Id, adapter.Name + (adapter.Active ? Translate(" · 已连接") : Translate(" · 未连接")))));
                if (!string.IsNullOrEmpty(saved) && !values.Any(value => value.Id == saved)) values.Add(new(saved, saved + Translate(" · 当前缺失")));
                box.DataSource = values; box.SelectedValue = saved;
            }
            var connected = adapters.Where(adapter => adapter.Active).Select(adapter => adapter.Name).ToList();
            interfaces.Text = (lastApplied == null ? "" : Translate("上次应用  ") + lastApplied + "   ·   ") +
                (connected.Count == 0 ? Translate("未发现已连接的网卡") : Translate("已连接网卡  ") + string.Join(ListSeparator, connected)) +
                "   ·   " + DateTime.Now.ToString("HH:mm") + Translate(" 更新");
            tips.SetToolTip(interfaces, interfaces.Text);
            networkStatus.Text = Translate("配置账号 · ") + Environment.UserName + Environment.NewLine +
                (systemVpns == null ? VpnCompatibility.InventoryWarning :
                    FormatText("Windows VPN 共 {0} 项，可按「选择系统 VPN」查看协议和状态。", systemVpns.Count));
        }
        catch (Exception error)
        {
            if (current != generation || sleeping || IsDisposed) return;
            interfaces.Text = Translate("暂时无法读取网卡状态，可按 F5 重试。");
            networkStatus.Text = Translate("网络读取暂未完成，可继续编辑本地配置。 ") + error.Message;
        }
        if (current == generation && !sleeping && !IsDisposed) await RefreshProxy();
    }

    private async Task RefreshProxy()
    {
        if (proxyKind.SelectedItem as string != ProxyClient.Automatic || sleeping || IsDisposed) return;
        int current = ++proxyGeneration;
        string path = proxyConfig.Text;
        string message;
        try
        {
            var proxy = await Task.Run(() => network.FindProxy(new ProxyClient { ConfigPath = path.Length == 0 ? null : path }));
            message = proxy == null ? Translate("尚未检测到可用代理。请启动客户端并开启本机外部控制。") :
                Translate("已连接代理控制接口 · ") + proxy.Controller;
        }
        catch (Exception error) { message = error.Message; }
        if (current == proxyGeneration && !IsDisposed && !sleeping && proxyKind.SelectedItem as string == ProxyClient.Automatic && proxyConfig.Text == path)
            proxyStatus.Text = message;
    }
    private void SetBusy(bool value)
    {
        busy = value;
        if (IsDisposed || Disposing) return;
        tabs.Enabled = sidebar.Enabled = controlsBar.Enabled = !value && !sleeping;
        progress.Visible = value && !sleeping;
        trayScenes.Enabled = !value && !sleeping;
        if (!value && !sleeping && refreshAfterOperation)
        { refreshAfterOperation = false; _ = RefreshNetwork(); }
    }
    private async void PowerChanged(object sender, PowerModeChangedEventArgs e)
    {
        if (IsDisposed || !IsHandleCreated) return;
        if (InvokeRequired) { BeginInvoke(() => PowerChanged(sender, e)); return; }
        if (e.Mode == PowerModes.Suspend)
        { sleeping = true; generation++; proxyGeneration++; ClearResults(); SetBusy(busy); status.Text = Translate("已暂停网络状态刷新，唤醒后将重新读取网卡状态。"); }
        if (e.Mode == PowerModes.Resume)
        {
            sleeping = false; generation++;
            refreshAfterOperation = true; SetBusy(busy);
            if (!busy) status.Text = Translate("系统已唤醒，可重新检测当前场景的连通性。");
        }
    }
    private void ChooseClient()
    {
        if (clients.CurrentRow?.DataBoundItem is not VpnClient client)
        { status.Text = Translate("请先添加或选择一个 VPN 客户端。"); return; }
        if (!client.UsesProgram)
        { status.Text = client.IsObserved ? VpnCompatibility.ObserverHint : Translate("请先将连接方式改为第三方客户端。"); return; }
        using var dialog = new OpenFileDialog { Filter = Translate("Windows 程序|*.exe") };
        if (dialog.ShowDialog(this) == DialogResult.OK) { client.Executable = dialog.FileName; clients.Refresh(); Changed(); }
    }
    private void OpenClient()
    {
        try
        {
            if (clients.CurrentRow?.DataBoundItem is not VpnClient client)
            { status.Text = Translate("请先添加或选择一个 VPN 客户端。"); return; }
            if (client.IsObserved) { status.Text = VpnCompatibility.ObserverHint; return; }
            if (client.Kind != VpnClient.Windows)
            {
                if (!client.UsesProgram) throw new InvalidOperationException(Translate("无法识别连接方式，请重新选择。"));
                if (!VpnClient.ValidExecutable(client.Executable))
                    throw new InvalidOperationException(Translate("请选择本机已安装的 .exe 客户端程序。"));
                if (!Confirm(FormatText("将以当前权限启动以下程序，请确认路径可信。\r\n{0}", client.Executable))) return;
            }
            Process.Start(new ProcessStartInfo(client.Kind == "Windows 系统 VPN" ? "ms-settings:network-vpn" : client.Executable)
                { UseShellExecute = client.Kind == "Windows 系统 VPN" })?.Dispose();
        }
        catch (Exception error) { status.Text = error.Message; }
    }
    private void LaunchRecovery()
    {
        var path = Path.GetFullPath(Path.Combine(AppContext.BaseDirectory, "..", "Recovery", "LuoshuRecovery.exe"));
        if (!File.Exists(path)) path = Path.Combine(AppContext.BaseDirectory, "LuoshuRecovery.exe");
        var start = new ProcessStartInfo(path) { UseShellExecute = true };
        start.ArgumentList.Add("--recover"); start.ArgumentList.Add("--data-dir"); start.ArgumentList.Add(store.DirectoryPath);
        try { Process.Start(start)?.Dispose(); }
        catch (Exception error) { ShowMain(); status.Text = Translate("恢复工具未能启动。 ") + error.Message; }
    }
    public static string VersionText => typeof(MainForm).Assembly.GetCustomAttributes(typeof(System.Reflection.AssemblyInformationalVersionAttribute), false)
        .Cast<System.Reflection.AssemblyInformationalVersionAttribute>().First().InformationalVersion.Split('+')[0];
    private void About() => MessageBox.Show(this, Translate("络枢") + Environment.NewLine + VersionText +
        Environment.NewLine + "Windows · " + System.Runtime.InteropServices.RuntimeInformation.ProcessArchitecture + Environment.NewLine + Translate("Ctrl+N 新建场景   Ctrl+S 保存全部   F5 刷新状态"), Translate("关于络枢"), MessageBoxButtons.OK, MessageBoxIcon.Information);
    private void ShowMain() { Show(); if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal; Activate(); }
    private async void HandleFormClosing(object? sender, FormClosingEventArgs e)
    {
        if (quitting) return;
        e.Cancel = true;
        if (e.CloseReason == CloseReason.UserClosing)
        {
            Hide(); tray.ShowBalloonTip(2500, Translate("络枢继续运行"), Translate("双击托盘图标打开窗口，右键可切换场景或恢复并退出。"), ToolTipIcon.Info);
            return;
        }
        await Quit();
    }
    private async Task Quit()
    {
        if (busy || quitting) { ShowMain(); status.Text = Translate("请等待当前操作完成后退出。"); return; }
        if (dirty)
        {
            ShowMain();
            var answer = MessageBox.Show(this, Translate("退出前保存全部配置吗？选择“否”将丢弃未保存的修改。"), Translate("恢复并退出络枢"),
                MessageBoxButtons.YesNoCancel, MessageBoxIcon.Question, MessageBoxDefaultButton.Button3);
            if (answer == DialogResult.Cancel || (answer == DialogResult.Yes && !Save())) return;
        }
        SetBusy(true);
        try
        {
            await Task.Run(() => coordinator.RestoreSession());
            quitting = true; tray.Visible = false; Close();
        }
        catch (Exception error) { status.Text = Translate("退出前恢复尚未完成。 ") + error.Message; ShowMain(); }
        finally { SetBusy(false); }
    }
    protected override void Dispose(bool disposing)
    {
        if (disposing)
        {
            SystemEvents.PowerModeChanged -= PowerChanged;
            controlTimer.Dispose(); tray.ContextMenuStrip?.Dispose(); tray.Dispose();
            recovery.Dispose(); tips.Dispose(); strongFont.Dispose(); titleFont.Dispose();
        }
        base.Dispose(disposing);
    }
}
