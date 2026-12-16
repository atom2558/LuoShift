namespace Luoshu;

public sealed partial class MainForm
{
    private readonly ComboBox language = new()
    {
        Name = "languageSelector", AccessibleName = "界面语言", Dock = DockStyle.Bottom,
        DropDownStyle = ComboBoxStyle.DropDownList, DisplayMember = "Label", ValueMember = "Id"
    };
    private readonly List<Action> refreshText = [];
    private Action RefreshProxyFields = null!;

    private sealed class ChoiceBox : ComboBox
    {
        public void RefreshLabels() => RefreshItems();
    }

    private void InitializeLanguage(ContextMenuStrip menu)
    {
        // Capture only static labels, before binding data. A user profile can be named “添加”
        // or “保持”, and never participates in a lookup, even when changing languages in place.
        void Register(string? source, Action<string> setter)
        {
            if (!string.IsNullOrEmpty(source)) refreshText.Add(() => setter(Translate(source)));
        }
        void RegisterControls(Control parent)
        {
            if (parent is Label or System.Windows.Forms.Button or CheckBox or TabPage or Form)
                Register(parent.Text, text => parent.Text = text);
            Register(parent.AccessibleName, text => parent.AccessibleName = text);
            Register(parent.AccessibleDescription, text => parent.AccessibleDescription = text);
            Register(tips.GetToolTip(parent), text => tips.SetToolTip(parent, text));
            if (parent is DataGridView grid)
            {
                foreach (DataGridViewColumn column in grid.Columns)
                    Register(column.HeaderText, text => column.HeaderText = text);
                return;
            }
            foreach (Control child in parent.Controls) RegisterControls(child);
        }
        RegisterControls(this);
        Register(proxyConfig.PlaceholderText, text => proxyConfig.PlaceholderText = text);
        Register(tray.Text, text => tray.Text = text);
        foreach (var strip in new[] { menu, recovery })
            foreach (ToolStripItem item in strip.Items)
                Register(item.Text, text => item.Text = text);
        ApplyLabels();
        language.SelectedIndexChanged += (_, _) =>
        {
            if (loading || busy || sleeping || language.SelectedItem is not Choice choice || choice.Id == PreferenceTag) return;
            try
            {
                // Finish pending grid edits without reading, encrypting or clearing the token box.
                CommitGridEdits();
                SaveLanguage(store, choice.Id);
            }
            catch (Exception error)
            {
                language.SelectedValue = PreferenceTag;
                status.Text = Translate("无法保存语言设置。 ") + error.Message;
                return;
            }
            SuspendLayout();
            loading = true;
            try
            {
                proxyGeneration++;
                ApplyLabels();
                UpdateTokenHint();
                RefreshProxyFields();
                if (selected != null && !dirty && !damaged && starterProfiles)
                {
                    var defaults = Defaults.Scenes();
                    if (configuration.Scenes.Count == defaults.Count)
                    {
                        for (int i = 0; i < defaults.Count; i++)
                            configuration.Scenes[i].Name = defaults[i].Name;
                        name.Text = selected.Name;
                        RebuildTray();
                    }
                }
                BindChoices();
                RefreshSelection();
                status.Text = damaged ? Translate("保存前请核对配置，原文件会保留备份。") :
                    dirty ? Translate("修改仍未保存，可按 Ctrl+S 保存。") : Translate("已保存语言设置。网络状态未改变。");
            }
            finally { loading = false; ResumeLayout(true); }
            _ = RefreshNetwork();
        };
    }

    private void ApplyLabels()
    {
        foreach (var refresh in refreshText) refresh();
        language.DataSource = new List<Choice>
        {
            new(SystemLanguage, Translate("跟随 Windows")), new("zh-Hans", "简体中文"), new("zh-Hant", "繁體中文"),
            new("en", "English"), new("ja", "日本語")
        };
        language.SelectedValue = PreferenceTag;
        tips.SetToolTip(language, Translate("界面语言"));
        foreach (ChoiceBox box in new[] { tun, mode, proxyKind }.Cast<ChoiceBox>()) box.RefreshLabels();
        static Choice Option(string value) => new(value, ActionLabel(value));
        SetChoices(actions, "Action", new[] { "保持", "连接", "断开" }.Select(Option));
        var kinds = new List<string> { VpnClient.Windows, VpnClient.Observe, "外部客户端" };
        foreach (var legacy in new[] { "SecGateAccess / 安恒", "其他客户端" })
            if (configuration.Vpns.Any(client => client.Kind == legacy)) kinds.Add(legacy);
        SetChoices(clients, "Kind", kinds.Select(Option));
    }
}
