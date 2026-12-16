namespace Luoshu;

public sealed partial class MainForm
{
    private enum VpnReview { Profile, Adapter, Compatibility }

    private async Task ReviewVpn(Control anchor, VpnReview review)
    {
        if (busy || sleeping) return;
        try
        {
            CommitGridEdits();
            var client = clients.CurrentRow?.DataBoundItem as VpnClient;
            if (review == VpnReview.Adapter && client == null)
            { status.Text = Translate("请先在下方表格选择一个 VPN 客户端。"); return; }
            if (review == VpnReview.Profile && client != null && client.Kind != VpnClient.Windows)
            { status.Text = Translate("请先选择连接方式为 Windows 系统 VPN 的行，或添加新客户端。"); return; }

            var config = JsonData.Clone(configuration);
            config.WiredAdapter = wired.SelectedValue as string ?? config.WiredAdapter;
            config.WifiAdapter = wifi.SelectedValue as string ?? config.WifiAdapter;
            var current = ++generation;
            SetBusy(true);
            List<AdapterInfo> adapters;
            List<SystemVpnProfile>? profiles;
            try
            {
                status.Text = Translate("正在读取本机网卡与系统 VPN…");
                adapters = review == VpnReview.Profile ? [] : await Task.Run(network.Adapters);
                profiles = review == VpnReview.Adapter ? null : await Task.Run(() => VpnCompatibility.ReadProfiles(network));
            }
            finally { SetBusy(false); }
            if (current != generation || sleeping || IsDisposed) return;
            status.Text = Translate("仅查看本机配置，不拨号、不启动程序、不访问检测目标。");
            if (review == VpnReview.Compatibility)
            {
                ShowPlan("", VpnCompatibility.Inspect(config, adapters, profiles), applying: false, compatibility: true);
                return;
            }
            var menu = new ContextMenuStrip();
            if (review == VpnReview.Profile)
            {
                if (profiles == null || profiles.Count == 0)
                {
                    menu.Dispose();
                    status.Text = profiles == null ? VpnCompatibility.InventoryWarning :
                        Translate("找不到已保存的系统 VPN。请打开 Windows VPN 设置，确认当前账户，再重新选择。");
                    return;
                }
                foreach (var profile in profiles)
                {
                    var item = menu.Items.Add(profile.Summary().Replace("&", "&&"), null, (_, _) =>
                    {
                        if (client == null)
                        {
                            EditRows(() => AppendRow(clients, new VpnClient { Name = profile.Name, ConnectionName = profile.Name }, "Name"));
                            return;
                        }
                        if (!string.Equals(client.ConnectionName, profile.Name, StringComparison.OrdinalIgnoreCase) &&
                            !string.IsNullOrWhiteSpace(client.Adapter))
                        {
                            if (!Confirm(Translate("更换系统 VPN 将清除旧网卡绑定，防止选错路由出口。继续吗？"))) return;
                            client.Adapter = "";
                        }
                        client.ConnectionName = profile.Name;
                        clients.Refresh(); BindChoices(); Changed();
                        status.Text = profile.Summary();
                    });
                    try { VpnCompatibility.RequireProfile(profile.Name, profiles); }
                    catch (InvalidOperationException error)
                    {
                        item.Enabled = false;
                        item.ToolTipText = error.Message;
                        status.Text = error.Message;
                    }
                }
            }
            else if (client != null)
            {
                string? blocked = null;
                foreach (var adapter in adapters)
                {
                    if (client.IsObserved)
                    {
                        var candidate = new VpnClient { Id = client.Id, Kind = VpnClient.Observe, Adapter = adapter.Id };
                        try { VpnCompatibility.RequireObserved(candidate, config, adapters); }
                        catch (InvalidOperationException error) { blocked = error.Message; continue; }
                    }
                    var item = menu.Items.Add(adapter.Name.Replace("&", "&&") +
                        (adapter.Active ? Translate(" · 已连接") : Translate(" · 未连接")), null, (_, _) =>
                    {
                        client.Adapter = adapter.Id;
                        clients.Refresh(); Changed();
                        status.Text = adapter.Name + " · " + adapter.Id;
                    });
                    item.ToolTipText = adapter.Id;
                }
                if (menu.Items.Count == 0)
                {
                    menu.Dispose();
                    status.Text = client.IsObserved ? VpnCompatibility.ObserverHint + " " + blocked :
                        Translate("当前尚未发现 IPv4 网卡，请先连接客户端。");
                    return;
                }
            }
            menu.Closed += (_, _) => menu.Dispose();
            menu.Show(anchor, new Point(0, anchor.Height));
        }
        catch (Exception error) { if (!IsDisposed) status.Text = error.Message; }
    }
}
