using System.ComponentModel;

namespace Luoshu;

public sealed partial class MainForm
{
    private void UpdateTokenHint() => token.PlaceholderText = string.IsNullOrEmpty(configuration.Proxy.ProtectedToken) ? Translate("未填写") : Translate("已设置，留空保留");

    private void Changed()
    {
        if (loading || IsDisposed || Disposing) return;
        dirty = true;
        RefreshSelection();
    }

    private void RefreshSelection()
    {
        scenes.Invalidate();
        heading.Text = string.IsNullOrWhiteSpace(name.Text) ? Translate("未命名场景") : name.Text;
        saveState.Text = dirty ? Translate("有未保存的修改") : damaged ? Translate("配置待修复") : Translate("配置就绪");
        saveState.ForeColor = dirty && !SystemPalette ? Color.FromArgb(150, 78, 0) : Muted;
        foreach (var button in sceneButtons) button.Enabled = selected != null;
        ClearResults();
    }

    private void ClearResults()
    {
        results.DataSource = null;
        probeSummary.Text = selected?.Checks.Count > 0 ? Translate("尚未检测当前配置") : Translate("添加目标后，点击「检测连通性」查看响应。");
    }

    private void SelectScene()
    {
        if (loading || scenes.SelectedItem is not Scene scene || selected == scene) return;
        try
        {
            if (selected != null) Pull();
            loading = true;
            selected = scene;
            name.Text = scene.Name; wifiFirst.Checked = scene.WifiFirst; systemProxy.Checked = scene.SystemProxy;
            tun.SelectedItem = scene.Tun; mode.SelectedItem = scene.Mode;
            routes.DataSource = actions.DataSource = checks.DataSource = null;
            BindChoices();
            routes.DataSource = new BindingList<RouteTarget>(scene.Routes);
            actions.DataSource = new BindingList<VpnAction>(scene.Vpns);
            checks.DataSource = new BindingList<CheckTarget>(scene.Checks);
            RefreshSelection();
        }
        catch (Exception error)
        {
            loading = true;
            scenes.SelectedItem = selected;
            status.Text = error.Message;
        }
        finally { loading = false; }
    }

    private bool Save()
    {
        try
        {
            Pull();
            if (damaged && !Confirm(Translate("原配置未通过校验，继续将保存当前配置并备份原文件。确认保留所需场景了吗？"))) return false;
            store.SaveConfiguration(configuration);
            dirty = damaged = starterProfiles = false;
            ReloadScenes(selected?.Id);
            status.Text = Translate("已保存全部场景和客户端设置。网络状态未改变。");
            return true;
        }
        catch (Exception error) { status.Text = Translate("保存失败。 ") + error.Message; return false; }
    }

    private void AddScene(bool copy = false)
    {
        try
        {
            Pull();
            var value = copy && selected != null ? JsonData.Clone(selected) : new Scene();
            value.Id = Guid.NewGuid().ToString("N");
            string title = copy ? value.Name + Translate(" 副本") : Translate("新场景");
            value.Name = title;
            for (int index = 2; configuration.Scenes.Any(item => item.Name == value.Name); index++)
                value.Name = title + " " + index;
            configuration.Scenes.Add(value);
            ReloadScenes(value.Id); Changed();
            tabs.SelectedIndex = 0; name.Focus(); name.SelectAll();
            status.Text = Translate("请填写场景名称，完成后按 Ctrl+S 保存。");
        }
        catch (Exception error) { status.Text = error.Message; }
    }

    private void DeleteScene()
    {
        if (selected == null) return;
        if (configuration.Scenes.Count == 1) { status.Text = Translate("请至少保留一个场景。"); return; }
        if (!Confirm(FormatText("要删除「{0}」和它的路由、检测目标吗？网络状态不会改变。", name.Text))) return;
        configuration.Scenes.Remove(selected); selected = null; ReloadScenes(); Changed();
        status.Text = Translate("场景已移除，保存后生效。");
    }

    private void EditRows(Action edit)
    {
        try { Pull(); edit(); }
        catch (Exception error) { status.Text = error.Message; }
    }

    private void AddVpnAction()
    {
        if (selected == null) return;
        var available = configuration.Vpns.Find(v => selected.Vpns.All(action => action.Client != v.Id));
        if (available == null)
        {
            tabs.SelectedIndex = 3;
            status.Text = configuration.Vpns.Count == 0 ? Translate("请先添加 VPN 客户端，再回到「场景」设置动作。") : Translate("当前所有 VPN 已有动作。请先添加其他客户端。");
            return;
        }
        AppendRow(actions, new VpnAction { Client = available.Id }, "Action");
    }

    private void AppendRow<T>(DataGridView grid, T value, string field)
    {
        if (grid.DataSource is not BindingList<T> rows) return;
        rows.Add(value);
        if (grid == clients) BindChoices();
        Changed();
        grid.CurrentCell = grid.Rows[rows.Count - 1].Cells[field];
        grid.Focus(); grid.BeginEdit(true);
    }

    private void RemoveRow(DataGridView grid)
    {
        if (grid.CurrentRow is not { } row) { status.Text = Translate("请先选择要移除的行。"); return; }
        if (row.DataBoundItem is VpnClient client)
        {
            var used = configuration.Scenes.Where(scene => scene.Vpns.Any(x => x.Client == client.Id) ||
                scene.Routes.Any(x => x.Exit == client.Id) || scene.Checks.Any(x => x.Dependency == client.Id)).Select(scene => scene.Name).ToList();
            if (used.Count != 0)
            {
                status.Text = FormatText("「{0}」仍在以下场景中使用。请先修改相关 VPN 动作、路由或检测依赖。{1}", client.Name, string.Join(ListSeparator, used));
                return;
            }
        }
        if (!Confirm(FormatText("移除「{0}」中的第 {1} 行？", grid.AccessibleName, row.Index + 1))) return;
        grid.Rows.RemoveAt(row.Index);
        if (grid == clients) BindChoices();
        Changed();
        status.Text = Translate("已移除选中行，保存后生效。");
    }

    protected override bool ProcessCmdKey(ref Message msg, Keys keyData)
    {
        if (!busy && !sleeping)
        {
            switch (keyData)
            {
                case Keys.Control | Keys.S: Save(); return true;
                case Keys.Control | Keys.N: AddScene(); return true;
                case Keys.F5: _ = RefreshNetwork(); return true;
            }
        }
        return base.ProcessCmdKey(ref msg, keyData);
    }
}
