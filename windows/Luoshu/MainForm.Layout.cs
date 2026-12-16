namespace Luoshu;

public sealed partial class MainForm
{
    // Keep the platform palette when a contrast theme or a dark window is active.
    private static bool SystemPalette => SystemInformation.HighContrast || SystemColors.Window.GetBrightness() < .5;
    private static Color Accent => SystemPalette ? SystemColors.Highlight : Color.FromArgb(0, 102, 133);
    private static Color Tint => SystemPalette ? SystemColors.Control : Color.FromArgb(239, 246, 249);
    private static Color Muted => SystemPalette ? SystemColors.ControlText : Color.FromArgb(68, 93, 108);
    private static Color Divider => SystemPalette ? SystemColors.ControlDark : Color.FromArgb(214, 227, 232);
    private readonly TabControl tabs = new() { Dock = DockStyle.Fill, Multiline = true, Padding = new Point(10, 7), AccessibleName = "配置分区" };
    private readonly Panel sidebar = new() { Dock = DockStyle.Left, Width = 230, Padding = new Padding(12, 14, 12, 10), BackColor = Tint };
    private readonly Label heading = new() { UseMnemonic = false, AutoEllipsis = true, Dock = DockStyle.Fill, TextAlign = ContentAlignment.MiddleLeft };
    private readonly Label saveState = new() { Dock = DockStyle.Right, Width = 150, TextAlign = ContentAlignment.MiddleRight };
    private readonly Label interfaces = new() { UseMnemonic = false, Dock = DockStyle.Bottom, Height = 25, ForeColor = Muted, AutoEllipsis = true };
    private readonly Label probeSummary = new() { AutoEllipsis = true, Dock = DockStyle.Top, Height = 32, TextAlign = ContentAlignment.MiddleLeft, ForeColor = Muted };
    private readonly FlowLayoutPanel controlsBar = new() { Dock = DockStyle.Bottom, AutoSize = true, AutoSizeMode = AutoSizeMode.GrowAndShrink };
    private readonly ProgressBar progress = new() { Dock = DockStyle.Bottom, Height = 4, Style = ProgressBarStyle.Marquee, Visible = false };
    private readonly ContextMenuStrip recovery = new();
    private readonly ToolTip tips = new();
    private Font titleFont = null!, strongFont = null!;

    private void InitializeWorkspace()
    {
        SuspendLayout();
        Text = "络枢";
        Icon = System.Drawing.Icon.ExtractAssociatedIcon(Environment.ProcessPath!) ?? SystemIcons.Application;
        StartPosition = FormStartPosition.CenterScreen;
        AutoScaleDimensions = new SizeF(96, 96);
        AutoScaleMode = AutoScaleMode.Dpi;
        Font = SystemFonts.MessageBoxFont;
        BackColor = SystemColors.Window;
        ForeColor = SystemColors.WindowText;
        MinimumSize = new Size(860, 574);
        Size = new Size(1160, 780);
        titleFont = new Font(Font.FontFamily, Font.SizeInPoints + 5, FontStyle.Bold);
        strongFont = new Font(Font, FontStyle.Bold);
        name.Name = "profileName"; token.Name = "proxyToken"; mode.Name = "routingMode";
        BuildSidebar();
        BuildScenePages();
        BuildClientPage();
        BuildProxyPage();
        BuildActions();

        var content = new Panel { Dock = DockStyle.Fill, Padding = new Padding(18, 10, 18, 12) };
        var header = new Panel { Dock = DockStyle.Top, Height = 70 };
        heading.Font = titleFont;
        header.Controls.AddRange([heading, saveState, interfaces]);
        var log = new Panel { Dock = DockStyle.Bottom, Height = 68, Padding = new Padding(12, 8, 6, 6), BackColor = Tint };
        status.AccessibleName = "操作结果";
        status.BorderStyle = BorderStyle.None;
        status.BackColor = Tint;
        status.ForeColor = SystemColors.ControlText;
        log.Controls.Add(status);
        content.Controls.AddRange([tabs, header, progress, controlsBar, log]);
        Controls.AddRange([content, sidebar]);

        foreach (Control input in new Control[] { name, proxyHost, controller, token, proxyConfig })
            input.TextChanged += (_, _) => Changed();
        foreach (var choice in new[] { tun, mode, wired, wifi, proxyKind })
            choice.SelectionChangeCommitted += (_, _) => Changed();
        proxyPort.ValueChanged += (_, _) => Changed();
        wifiFirst.CheckedChanged += (_, _) => Changed();
        systemProxy.CheckedChanged += (_, _) => Changed();
        foreach (var grid in new[] { clients, routes, checks, actions })
        {
            grid.CellValueChanged += (_, e) =>
            {
                if (loading || e.RowIndex < 0 || Disposing || IsDisposed) return;
                if (grid == clients) BindChoices();
                Changed();
            };
            grid.CurrentCellDirtyStateChanged += (_, _) =>
            {
                if (loading || !grid.IsCurrentCellDirty) return;
                if (grid.CurrentCell is DataGridViewCheckBoxCell or DataGridViewComboBoxCell)
                    grid.CommitEdit(DataGridViewDataErrorContexts.Commit);
                else Changed();
            };
            grid.DataError += (_, e) =>
            {
                e.ThrowException = false;
                if (!loading) status.Text = Translate("请核对表格中的选项。已移除的 VPN 客户端需重新指定。");
            };
        }
        Load += (_, _) =>
        {
            var screen = Screen.FromControl(this).WorkingArea;
            MinimumSize = new Size(Math.Min(screen.Width, MinimumSize.Width), Math.Min(screen.Height, MinimumSize.Height));
            Size = new Size(Math.Min(screen.Width, Width), Math.Min(screen.Height, Height));
            CenterToScreen();
        };
        ResumeLayout(true);
    }

    private void BuildSidebar()
    {
        var brand = new Label { Text = "网络场景", Font = titleFont, Height = 48, Dock = DockStyle.Top, TextAlign = ContentAlignment.MiddleLeft };
        scenes.Name = "sceneList";
        scenes.AccessibleName = "网络场景";
        scenes.BackColor = Tint;
        scenes.BorderStyle = BorderStyle.None;
        scenes.IntegralHeight = false;
        scenes.DrawMode = DrawMode.OwnerDrawFixed;
        scenes.ItemHeight = Font.Height * 2 + 20;
        scenes.DpiChangedAfterParent += (_, _) => scenes.ItemHeight = Font.Height * 2 + LogicalToDeviceUnits(20);
        scenes.DrawItem += (_, e) =>
        {
            if (e.Index < 0 || e.Index >= scenes.Items.Count || scenes.Items[e.Index] is not Scene scene) return;
            bool active = e.State.HasFlag(DrawItemState.Selected);
            var rect = e.Bounds;
            rect.Inflate(0, -LogicalToDeviceUnits(2));
            using var brush = new SolidBrush(active ? Accent : Tint);
            e.Graphics.FillRectangle(brush, rect);
            var textColor = active ? SystemColors.HighlightText : SystemColors.WindowText;
            rect.Inflate(-LogicalToDeviceUnits(10), 0);
            rect.Height /= 2;
            const TextFormatFlags flags = TextFormatFlags.SingleLine | TextFormatFlags.EndEllipsis | TextFormatFlags.NoPrefix;
            string title = scene == selected ? name.Text : scene.Name;
            TextRenderer.DrawText(e.Graphics, string.IsNullOrWhiteSpace(title) ? Translate("未命名场景") : title,
                strongFont, rect, textColor, flags | TextFormatFlags.Bottom);
            rect.Offset(0, rect.Height);
            string count = FormatText("{0} 条路由  ·  {1} 项检测", scene.Routes.Count(x => x.Enabled), scene.Checks.Count(x => x.Enabled));
            TextRenderer.DrawText(e.Graphics, count, Font, rect, active ? textColor : Muted, flags);
            e.DrawFocusRectangle();
        };
        var editing = Flow();
        editing.Dock = DockStyle.Bottom;
        editing.Controls.Add(Button("新增", (_, _) => AddScene(), "新建场景  Ctrl+N"));
        editing.Controls.Add(SceneButton("复制", (_, _) => AddScene(copy: true)));
        editing.Controls.Add(SceneButton("删除", (_, _) => DeleteScene()));
        var utility = Flow();
        utility.Dock = DockStyle.Bottom;
        var restore = Button("网络恢复 ▾", (sender, _) =>
        {
            if (sender is Control anchor) recovery.Show(anchor, Point.Empty, ToolStripDropDownDirection.AboveRight);
        });
        recovery.Items.Add("恢复本次接管…", null, async (_, _) => await ConfirmWork(
            RecoveryForm.SessionWarning, () => coordinator.RestoreSession()));
        recovery.Items.Add("恢复接管前网络…", null, async (_, _) => await ConfirmWork(
            RecoveryForm.OriginalWarning, coordinator.RestoreOriginal));
        recovery.Items.Add("恢复默认联网…", null, async (_, _) => await RestoreDefault());
        recovery.Items.Add(new ToolStripSeparator());
        recovery.Items.Add("打开独立恢复工具", null, (_, _) => LaunchRecovery());
        utility.Controls.AddRange([restore, Button("关于", (_, _) => About())]);
        sidebar.Controls.AddRange([scenes, brand, editing, utility, language]);
    }

    private void BuildScenePages()
    {
        var scenePage = Page("场景");
        var general = Flow();
        Field(general, "场景名称", name);
        wifiFirst.Margin = systemProxy.Margin = new Padding(10, 11, 0, 0);
        general.Controls.AddRange([wifiFirst, systemProxy]);
        var rules = Flow();
        tun.Width = 122; mode.Width = 144;
        Field(rules, "TUN", tun); Field(rules, "规则模式", mode);
        actions.Columns.Add(ComboColumn("Client", "VPN 客户端"));
        actions.Columns.Add(ComboColumn("Action", "切换时的动作"));
        ActionRow(scenePage, actions, "VPN 动作", "保持会沿用当前连接状态。请在客户端中完成登录。", AddVpnAction);
        scenePage.Controls.AddRange([rules, general]);

        var routePage = Page("IP 与域名");
        routes.Columns.Add(CheckColumn("Enabled", "启用"));
        routes.Columns.Add(TextColumn("Host", "IPv4 地址或域名"));
        routes.Columns.Add(ComboColumn("Exit", "出口"));
        routes.Columns.Add(TextColumn("Gateway", "网关（VPN 可留空）"));
        ActionRow(routePage, routes, "主机路由", "只填地址或域名，规则对该主机的所有端口生效。", () => AppendRow(routes, new RouteTarget(), "Host"));

        var checkPage = Page("连通性");
        checks.Columns.Add(CheckColumn("Enabled", "启用"));
        checks.Columns.Add(TextColumn("Name", "名称"));
        checks.Columns.Add(TextColumn("Url", "HTTP / HTTPS / SSH 地址"));
        checks.Columns["Url"]!.FillWeight = 180;
        checks.Columns["Url"]!.MinimumWidth = 198;
        checks.Columns.Add(ComboColumn("Dependency", "检测依赖"));
        results.ReadOnly = true;
        results.AccessibleName = "检测结果";
        results.Columns.Add(TextColumn("Name", "检测项"));
        results.Columns.Add(TextColumn("Status", "状态"));
        results.Columns.Add(TextColumn("Detail", "响应或跳过原因"));
        results.Columns["Detail"]!.FillWeight = 235;
        var area = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 1, RowCount = 2, Margin = Padding.Empty };
        area.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        area.RowStyles.Add(new RowStyle(SizeType.Percent, 52)); area.RowStyles.Add(new RowStyle(SizeType.Percent, 48));
        var targets = new Panel { Dock = DockStyle.Fill, Margin = Padding.Empty };
        var report = new Panel { Dock = DockStyle.Fill, Margin = Padding.Empty };
        ActionRow(targets, checks, "检测目标", "可为同一主机添加多个端口。", () => AppendRow(checks, new CheckTarget(), "Name"));
        probeSummary.Font = strongFont;
        report.Controls.AddRange([results, probeSummary]);
        area.Controls.Add(targets, 0, 0); area.Controls.Add(report, 0, 1);
        checkPage.Controls.Add(area);
    }

    private void BuildClientPage()
    {
        var page = Page("客户端与网卡");
        var bindings = Flow();
        wired.Width = wifi.Width = 240;
        Field(bindings, "有线专网", wired); Field(bindings, "Wi-Fi", wifi);
        clients.Columns.Add(TextColumn("Name", "显示名称"));
        clients.Columns.Add(ComboColumn("Kind", "连接方式"));
        clients.Columns.Add(TextColumn("ConnectionName", "系统 VPN 名称"));
        clients.Columns.Add(TextColumn("Adapter", "检测网卡名称或 GUID"));
        clients.Columns.Add(TextColumn("Executable", "客户端程序路径"));
        clients.Columns.Add(TextColumn("ConnectArguments", "连接参数（可选）"));
        clients.Columns.Add(TextColumn("DisconnectArguments", "断开参数（可选）"));
        clients.AutoSizeColumnsMode = DataGridViewAutoSizeColumnsMode.None;
        foreach (DataGridViewColumn column in clients.Columns)
            column.Width = column.Name switch { "Name" => 140, "Kind" => 225, "Executable" => 245, "Adapter" => 195, _ => 170 };
        clients.Columns[0].Frozen = true;
        clients.CellBeginEdit += (_, e) =>
        {
            if (clients.Rows[e.RowIndex].DataBoundItem is not VpnClient { IsObserved: true }) return;
            if (clients.Columns[e.ColumnIndex].Name is "ConnectionName" or "Executable" or "ConnectArguments" or "DisconnectArguments")
            { e.Cancel = true; status.Text = VpnCompatibility.ObserverHint; }
        };
        actions.CellBeginEdit += (_, e) =>
        {
            if (actions.Columns[e.ColumnIndex].Name == "Action" &&
                actions.Rows[e.RowIndex].DataBoundItem is VpnAction { Action: "保持" } action &&
                configuration.Vpns.Any(client => client.Id == action.Client && client.IsObserved))
            { e.Cancel = true; status.Text = VpnCompatibility.ObserverHint; }
        };
        var tools = Flow();
        tools.Controls.Add(Button("选择系统 VPN", async (sender, _) => await ReviewVpn((Control)sender!, VpnReview.Profile)));
        tools.Controls.Add(Button("选择 VPN 网卡", async (sender, _) => await ReviewVpn((Control)sender!, VpnReview.Adapter)));
        tools.Controls.Add(Button("检查 VPN 兼容性", async (sender, _) => await ReviewVpn((Control)sender!, VpnReview.Compatibility)));
        tools.Controls.Add(Button("选择客户端程序", (_, _) => ChooseClient()));
        tools.Controls.Add(Button("打开选中客户端", (_, _) => OpenClient()));
        var notices = Flow();
        notices.Controls.Add(networkStatus);
        ActionRow(page, clients, "VPN 客户端", "设置对所有场景生效。横向滚动可编辑程序和连接参数。", () => AppendRow(clients, new VpnClient(), "Name"));
        page.Controls.AddRange([tools, notices, bindings]);
        networkStatus.ForeColor = Muted; networkStatus.UseMnemonic = false;
        networkStatus.Text = "正在读取本机网卡与系统 VPN…";
        page.Resize += (_, _) => networkStatus.MaximumSize = new Size(Math.Max(200, page.ClientSize.Width - LogicalToDeviceUnits(48)), 0);
    }

    private void BuildProxyPage()
    {
        var page = Page("代理接入");
        var kind = Flow();
        proxyKind.Width = 265;
        Field(kind, "所有场景共用", proxyKind);
        var local = Flow();
        Field(local, "本机代理地址", proxyHost); Field(local, "HTTP 端口", proxyPort);
        var api = Flow();
        Field(api, "本机控制接口", controller);
        Field(api, "API 令牌", token);
        api.Controls.Add(Button("清除令牌", (_, _) =>
        {
            if (!Confirm(Translate("保存配置后将移除手填的 API 令牌。继续吗？"))) return;
            configuration.Proxy.ProtectedToken = ""; token.Clear(); UpdateTokenHint(); Changed();
        }));
        var automatic = Flow();
        Field(automatic, "运行配置", proxyConfig);
        automatic.Controls.Add(Button("选择 YAML", (_, _) =>
        {
            using var dialog = new OpenFileDialog { Filter = Translate("Clash / Mihomo 配置 (*.yaml;*.yml)|*.yaml;*.yml") };
            if (dialog.ShowDialog(this) != DialogResult.OK) return;
            proxyConfig.Text = dialog.FileName;
            _ = RefreshProxy();
        }));
        automatic.Controls.Add(Button("自动查找", (_, _) => { proxyConfig.Clear(); _ = RefreshProxy(); }));
        var hint = Flow(); hint.Controls.Add(proxyStatus); proxyStatus.ForeColor = Muted;
        page.Controls.AddRange([hint, api, local, automatic, kind]);
        page.Resize += (_, _) => proxyStatus.MaximumSize = new Size(Math.Max(200, page.ClientSize.Width - LogicalToDeviceUnits(48)), 0);
        UpdateTokenHint();
        proxyKind.SelectedIndexChanged += (_, _) => RefreshProxyFields();
        RefreshProxyFields = () =>
        {
            string? modeName = proxyKind.SelectedItem as string;
            bool discover = modeName == ProxyClient.Automatic;
            bool manual = modeName == ProxyClient.Manual;
            systemProxy.Enabled = modeName != null && modeName != ProxyClient.Unmanaged;
            local.Visible = systemProxy.Enabled && !discover;
            tun.Enabled = mode.Enabled = discover || manual;
            api.Visible = manual;
            automatic.Visible = discover;
            proxyStatus.Text = modeName switch
            {
                ProxyClient.Automatic => Translate("请启动代理客户端并开启本机控制接口。"),
                ProxyClient.Manual => Translate("请填写本机控制接口。令牌经 Windows 加密保存，留空可保留原令牌。"),
                ProxyClient.Unmanaged => Translate("切换场景时保留当前系统代理、规则模式和 TUN 设置。"),
                _ => Translate("请填写本机的 HTTP 代理地址和端口。通用代理不管理规则模式与 TUN。")
            };
            if (discover && !loading && Visible) _ = RefreshProxy();
        };
    }

    private void BuildActions()
    {
        controlsBar.Padding = new Padding(0, 6, 0, 6);
        var apply = SceneButton("一键切换", async (_, _) => await ApplyScene());
        apply.BackColor = Accent;
        apply.ForeColor = SystemColors.HighlightText;
        apply.FlatAppearance.BorderColor = Accent;
        apply.Font = strongFont;
        apply.Padding = new Padding(15, 5, 15, 5);
        controlsBar.Controls.AddRange([apply, SceneButton("预览切换计划", (_, _) => Preview()),
            Button("保存全部配置", (_, _) => Save(), "保存所有场景和客户端设置  Ctrl+S"),
            SceneButton("检测连通性", async (_, _) => await Check()), Button("刷新状态", async (_, _) => await RefreshNetwork(), "刷新网卡、VPN 和代理状态  F5")]);
    }

    private void ActionRow(Control page, DataGridView grid, string title, string help, Action add)
    {
        grid.AccessibleName = title;
        grid.AccessibleDescription = help;
        grid.Paint += (_, e) =>
        {
            if (grid.Rows.Count != 0) return;
            string message = grid == actions
                ? configuration.Vpns.Count == 0 ? "暂未配置 VPN。前往「客户端与网卡」添加客户端。" : "当前场景保持 VPN 状态。点击「添加」可指定连接或断开。"
                : grid == clients ? "点击「添加」，选择系统 VPN 或第三方客户端。"
                : grid == routes ? "暂无主机路由。点击「添加」指定目标和出口。"
                : "暂无检测目标。可添加 HTTP、HTTPS 或 SSH 地址。";
            var bounds = grid.ClientRectangle;
            bounds.Y = grid.ColumnHeadersHeight;
            bounds.Height -= bounds.Y;
            if (bounds.Height > Font.Height)
                TextRenderer.DrawText(e.Graphics, Translate(message), Font, bounds, Muted,
                    TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter | TextFormatFlags.WordBreak | TextFormatFlags.NoPrefix);
        };
        var row = Flow();
        row.Controls.Add(new Label { Text = title, Font = strongFont, AutoSize = true, Margin = new Padding(0, 11, 8, 0) });
        row.Controls.Add(Button("添加", (_, _) => EditRows(add), "添加一行"));
        row.Controls.Add(Button("移除", (_, _) => EditRows(() => RemoveRow(grid)), "移除选中行"));
        var hint = new Label { Text = help, AutoSize = true, ForeColor = Muted, Margin = new Padding(8, 11, 0, 2) };
        row.Controls.Add(hint);
        row.Resize += (_, _) => hint.MaximumSize = new Size(Math.Max(LogicalToDeviceUnits(160), row.ClientSize.Width - LogicalToDeviceUnits(32)), 0);
        page.Controls.AddRange([grid, row]);
    }

    private bool ShowPlan(string scene, List<string> lines, bool applying, bool compatibility = false)
    {
        if (!Visible) ShowMain();
        using var dialog = new Form
        {
            Text = compatibility ? Translate("检查 VPN 兼容性") : Translate("切换计划 · ") + scene, Icon = Icon, ShowInTaskbar = false, MinimizeBox = false, MaximizeBox = false,
            StartPosition = FormStartPosition.CenterParent, Padding = new Padding(LogicalToDeviceUnits(16)),
            Size = new Size(Math.Min(Width, LogicalToDeviceUnits(540)), Math.Min(Height, LogicalToDeviceUnits(420))),
            BackColor = SystemColors.Window, Font = Font
        };
        var intro = new Label { Text = compatibility ? Translate("仅查看本机配置，不拨号、不启动程序、不访问检测目标。") : applying ? Translate("确认后将修改本机网络，当前连接可能中断。") : Translate("以下为计划中的操作，尚未更改本机网络。"),
            Font = strongFont, Dock = DockStyle.Top, Height = LogicalToDeviceUnits(56) };
        var details = new TextBox { AccessibleName = compatibility ? Translate("检查 VPN 兼容性") : Translate("切换操作明细"), Dock = DockStyle.Fill, Multiline = true,
            ReadOnly = true, ScrollBars = ScrollBars.Vertical, BorderStyle = BorderStyle.None,
            BackColor = SystemColors.Window, Text = string.Join(Environment.NewLine + Environment.NewLine, lines) };
        var bar = Flow();
        bar.Dock = DockStyle.Bottom;
        bar.FlowDirection = FlowDirection.RightToLeft;
        var close = Button(applying ? Translate("取消") : Translate("关闭"), (_, _) => dialog.DialogResult = DialogResult.Cancel);
        bar.Controls.Add(close);
        dialog.CancelButton = close;
        if (applying)
            bar.Controls.Add(Button(Translate("确认切换"), (_, _) => dialog.DialogResult = DialogResult.OK));
        dialog.Controls.AddRange([details, intro, bar]);
        dialog.ActiveControl = close;
        return dialog.ShowDialog(this) == DialogResult.OK;
    }

    private TabPage Page(string title)
    {
        var page = new TabPage(title) { Padding = new Padding(12), AutoScroll = true, AutoScrollMinSize = new Size(540, 285), BackColor = SystemColors.Window };
        tabs.TabPages.Add(page);
        return page;
    }

    private static FlowLayoutPanel Flow() => new() { Dock = DockStyle.Top, AutoSize = true, AutoSizeMode = AutoSizeMode.GrowAndShrink, WrapContents = true, Margin = Padding.Empty };
    private static void Field(FlowLayoutPanel panel, string title, Control control)
    {
        var field = new FlowLayoutPanel { AutoSize = true, AutoSizeMode = AutoSizeMode.GrowAndShrink, WrapContents = false, Margin = new Padding(0, 5, 12, 5) };
        field.Controls.Add(new Label { Text = title, AutoSize = true, Margin = new Padding(0, 6, 4, 0) });
        control.AccessibleName = title;
        if (control is ComboBox combo) combo.DropDownWidth = Math.Max(combo.Width, 310);
        field.Controls.Add(control);
        panel.Controls.Add(field);
    }

    private static ComboBox Choices(IEnumerable<string> items)
    {
        var box = new ChoiceBox { DropDownStyle = ComboBoxStyle.DropDownList, Width = 160, FormattingEnabled = true };
        box.Format += (_, e) => { if (e.ListItem is string value) e.Value = ActionLabel(value); };
        box.Items.AddRange(items.Cast<object>().ToArray()); return box;
    }

    private Button Button(string text, EventHandler handler, string? tip = null)
    {
        var button = new Button { Text = text, FlatStyle = FlatStyle.Flat, BackColor = SystemColors.Window, ForeColor = SystemColors.WindowText,
            AutoSize = true, AutoSizeMode = AutoSizeMode.GrowAndShrink, Margin = new Padding(1, 3, 5, 3), Padding = new Padding(7, 4, 7, 4) };
        button.FlatAppearance.BorderColor = Divider;
        button.Click += handler;
        if (tip != null) { tips.SetToolTip(button, tip); button.AccessibleDescription = tip; }
        return button;
    }

    private Button SceneButton(string text, EventHandler handler)
    {
        var button = Button(text, handler); sceneButtons.Add(button); return button;
    }

    private static DataGridView Grid()
    {
        var grid = new DataGridView
        {
            Dock = DockStyle.Fill, AutoGenerateColumns = false, BackgroundColor = SystemColors.Window,
            AutoSizeColumnsMode = DataGridViewAutoSizeColumnsMode.Fill, RowHeadersVisible = false, MultiSelect = false,
            AllowUserToAddRows = false, AllowUserToDeleteRows = false, AllowUserToResizeRows = false,
            SelectionMode = DataGridViewSelectionMode.CellSelect, CellBorderStyle = DataGridViewCellBorderStyle.SingleHorizontal,
            BorderStyle = BorderStyle.None, EnableHeadersVisualStyles = false, GridColor = Divider,
            ColumnHeadersBorderStyle = DataGridViewHeaderBorderStyle.None, ColumnHeadersHeight = 35,
            ColumnHeadersHeightSizeMode = DataGridViewColumnHeadersHeightSizeMode.AutoSize,
            EditMode = DataGridViewEditMode.EditOnEnter
        };
        grid.RowTemplate.Height = 34;
        grid.ColumnHeadersDefaultCellStyle.WrapMode = DataGridViewTriState.True;
        grid.ColumnHeadersDefaultCellStyle.Padding = new Padding(4, 7, 4, 7);
        grid.ColumnHeadersDefaultCellStyle.BackColor = Tint;
        grid.ColumnHeadersDefaultCellStyle.ForeColor = Muted;
        grid.ColumnHeadersDefaultCellStyle.SelectionBackColor = Tint;
        grid.ColumnHeadersDefaultCellStyle.SelectionForeColor = Muted;
        grid.DefaultCellStyle.SelectionBackColor = Accent;
        grid.DefaultCellStyle.SelectionForeColor = SystemColors.HighlightText;
        grid.DefaultCellStyle.Padding = new Padding(5, 1, 4, 1);
        return grid;
    }
}
