using System.Diagnostics;
using System.Net;
using System.Net.Security;
using System.Net.Sockets;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Text;
using System.Text.Json;

namespace Luoshu;

public static class SelfTest
{
    public static int Run(string? output, bool live)
    {
        var results = new Dictionary<string, string>();
        string root = Path.Combine(Path.GetTempPath(), "luoshu-tests-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(root);
        void Test(string name, Action test)
        {
            try { test(); results[name] = "passed"; }
            catch (Exception error) { results[name] = error.ToString(); }
        }
        static void Assert(bool value, string message = "assertion failed")
        { if (!value) throw new InvalidOperationException(message); }
        static void Throws(Action action)
        { bool thrown = false; try { action(); } catch { thrown = true; } Assert(thrown, "expected an error"); }
        (Store store, FakeNetwork network, FakeGuard guard, Configuration config, Coordinator manager) Fixture()
        {
            var store = new Store(Path.Combine(root, Guid.NewGuid().ToString("N")));
            var network = new FakeNetwork(); var guard = new FakeGuard();
            var config = new Configuration
            {
                WiredAdapter = "eth", WifiAdapter = "wifi",
                Vpns =
                [
                    new() { Id = "company", Name = "测试 VPN A", ConnectionName = "VPN", Adapter = "VPN" },
                    new() { Id = "anheng", Name = "测试 VPN B", Kind = "外部客户端", Adapter = "SecGateAccess" }
                ]
            };
            config.Scenes.Add(new Scene { Name = "测试 A", SystemProxy = true });
            config.Scenes.Add(new Scene { Name = "测试 B", SystemProxy = true });
            foreach (var scene in config.Scenes)
            {
                scene.Vpns =
                [
                    new() { Client = "company", Action = scene == config.Scenes[3] ? "连接" : "保持" },
                    new() { Client = "anheng", Action = scene == config.Scenes[4] ? "连接" : "保持" }
                ];
                scene.Routes =
                [
                    new() { Host = "192.0.2.10", Gateway = "192.0.2.1" },
                    new() { Host = "198.51.100.1", Exit = "company" },
                    new() { Host = "code.example.test", Exit = "company" },
                    new() { Host = "203.0.113.2", Exit = "anheng" },
                    new() { Host = "203.0.113.3", Exit = "anheng" }
                ];
                scene.Checks = scene.Routes.Select(route => new CheckTarget
                    { Name = route.Host, Url = "https://" + route.Host, Dependency = route.Exit }).ToList();
            }
            config.Proxy.Kind = "通用 HTTP 代理";
            config.Scenes[0].SystemProxy = true;
            return (store, network, guard, config, new Coordinator(store, network, guard));
        }
        Test("UI locale fallback covers Chinese scripts, regions and unsupported languages", () =>
        {
            Assert(Resolve("zh-Hant-HK") == "zh-Hant" && Resolve("zh_TW") == "zh-Hant" && Resolve("zh-MO") == "zh-Hant");
            Assert(Resolve("zh-Hans-HK") == "zh-Hans" && Resolve("zh-CN") == "zh-Hans" && Resolve("zh-SG") == "zh-Hans");
            Assert(Resolve("ja-JP") == "ja" && Resolve("en-GB") == "en" && Resolve("fr-FR") == "en");
        });
        Test("all display resource rows are complete with equivalent format arguments", () => Assert(ValidResources()));
        Test("language persists separately and preserves legacy profiles, client names and protocol values", () =>
        {
            var value = Fixture();
            value.config.Vpns[0].Name = "保持";
            value.config.Scenes[3].Name = "{0} 日本語 & 连接";
            value.store.SaveConfiguration(value.config);
            var original = File.ReadAllBytes(value.store.PathFor("config.json"));
            try
            {
                foreach (var (tag, title, action) in new[] { ("zh-Hans", "络枢", "连接"), ("zh-Hant", "絡樞", "連線"),
                    ("en", "LuoShift", "Connect"), ("ja", "LuoShift", "接続") })
                {
                    SaveLanguage(value.store, tag);
                    SelectLanguage("zh-Hans");
                    Localization.Load(new Store(value.store.DirectoryPath));
                    Assert(Language == tag && Translate("络枢") == title && ActionLabel("连接") == action);
                    var saved = value.store.LoadConfiguration();
                    saved.Validate();
                    Assert(saved.Scenes[3].Name == "{0} 日本語 & 连接" && saved.Vpns[0].Name == "保持");
                    Assert(saved.Scenes[3].Vpns[0].Action == "连接" && saved.Proxy.Kind == "通用 HTTP 代理");
                    Assert(value.manager.Preview(saved, saved.Scenes[3]).Contains("保持 · " + action));
                    Assert(FormatText("正在检测「{0}」的目标…", saved.Scenes[3].Name).Contains(saved.Scenes[3].Name));
                    Assert(File.ReadAllBytes(value.store.PathFor("config.json")).SequenceEqual(original));
                    Assert(value.store.Baseline() == null && value.guard.Starts == 0);
                }
            }
            finally { SelectLanguage("zh-Hans"); }
        });
        Test("invalid language preference neither blocks recovery nor overwrites the bad file", () =>
        {
            var store = Fixture().store;
            try
            {
                Throws(() => SaveLanguage(store, "unsupported"));
                Assert(!File.Exists(store.PathFor(Preference)));
                foreach (var payload in new[] { "{}", "null", "{bad", JsonSerializer.Serialize("unknown") })
                {
                    File.WriteAllText(store.PathFor(Preference), payload);
                    Localization.Load(store);
                    Assert(PreferenceTag == SystemLanguage && File.ReadAllText(store.PathFor(Preference)) == payload);
                }
                SaveLanguage(store, SystemLanguage);
                Assert(store.Read<string>(Preference) == SystemLanguage);
            }
            finally { SelectLanguage("zh-Hans"); }
        });
        Test("localized validation and probe labels preserve raw probe status", () =>
        {
            var value = Fixture();
            var target = new CheckTarget { Name = "保持", Enabled = false };
            var scene = value.config.Scenes[0];
            scene.Checks = [target];
            try
            {
                SelectLanguage("en");
                var result = Probes.Run(value.config, scene, value.network).GetAwaiter().GetResult().Single();
                Assert(result.Name == "保持" && result.Status == "已跳过" && Translate(result.Status) == "Skipped" &&
                    result.Detail == "This test is disabled.");
                scene.Name = "";
                try { value.config.Validate(); throw new Exception("expected a validation error"); }
                catch (InvalidOperationException error) { Assert(error.Message == "Enter a profile name."); }
            }
            finally { SelectLanguage("zh-Hans"); }
        });
        static VpnClient Observe(Configuration config)
        {
            var client = config.Vpns.Single(item => item.Id == "anheng");
            client.Kind = VpnClient.Observe;
            client.Adapter = "vpn-anheng";
            foreach (var scene in config.Scenes)
                foreach (var action in scene.Vpns.Where(action => action.Client == client.Id))
                    action.Action = "保持";
            return client;
        }
        Test("Windows VPN inventory preserves scope, tunnel type and duplicate names", () =>
        {
            var rows = JsonSerializer.Deserialize<List<SystemVpnProfile>>("""
                [
                  {"Name":"Office","TunnelType":"Ikev2","ConnectionStatus":"Connected","AllUserConnection":false},
                  {"Name":"OFFICE","TunnelType":"Sstp","ConnectionStatus":"Disconnected","AllUserConnection":true}
                ]
                """)!;
            Assert(rows[0].Summary().Contains("Ikev2") && rows[1].AllUserConnection);
            Throws(() => VpnCompatibility.RequireProfile("Office", rows));
            Assert(VpnCompatibility.RequireProfile("office", [rows[0]]) == rows[0]);
            Throws(() => VpnCompatibility.RequireProfile("missing", rows));
            Throws(() => VpnCompatibility.RequireProfile("Office", [rows[0] with { ConnectionStatus = "Connecting" }]));
        });
        Test("Windows VPN invocation rejects switches, invalid names and unexpected client kinds", () =>
        {
            foreach (var name in new[] { "", "  ", "/disconnect", "-d", " /phonebook:x", "test\n", "test\"foo", "test\0" })
                Assert(!VpnCompatibility.ValidName(name));
            Assert(VpnCompatibility.ValidName("Corporate VPN 日本語") && VpnCompatibility.ValidName("R&D"));
            var value = Fixture();
            value.config.Vpns[0].Kind = "unrecognized";
            Throws(value.config.Validate);
            Throws(() => new WindowsNetwork().SwitchVpn(value.config.Vpns[0], true));
            Throws(() => new WindowsNetwork().SwitchVpn(new VpnClient { Kind = VpnClient.Observe }, true));
        });
        Test("system VPN enumeration failure retains existing settings and blocks only managed actions", () =>
        {
            var value = Fixture();
            value.network.Inventory = null;
            value.store.SaveConfiguration(value.config);
            var saved = File.ReadAllBytes(value.store.PathFor("config.json"));
            Throws(() => value.manager.Apply(value.config, value.config.Scenes[3]));
            Assert(value.guard.Starts == 0 && value.network.Writes == 0 && value.store.Baseline() == null);
            Assert(saved.SequenceEqual(File.ReadAllBytes(value.store.PathFor("config.json"))));
            Assert(VpnCompatibility.ReadProfiles(value.network) == null);
            value.manager.Apply(value.config, value.config.Scenes[0]);
            Assert(value.network.Switches.Count == 0 && value.network.RouteValues.Count == 1);
        });
        Test("duplicate Windows VPN entries cannot arm a network change", () =>
        {
            var value = Fixture();
            value.network.Inventory!.Add(new("vpn", "Sstp", "Disconnected", true));
            Throws(() => value.manager.Apply(value.config, value.config.Scenes[3]));
            Assert(value.network.Writes == 0 && value.guard.Starts == 0);
            value.network.Inventory.RemoveAt(1);
            value.config.Vpns.Add(new VpnClient { ConnectionName = "vPn" });
            Throws(() => value.manager.Apply(value.config, value.config.Scenes[3]));
            Assert(value.network.Writes == 0 && value.guard.Starts == 0);
        });
        Test("observe-only routing requires an exact active adapter and preserves the tunnel through recovery", () =>
        {
            var value = Fixture();
            var client = Observe(value.config);
            client.Executable = "ignored.exe";
            client.ConnectArguments = "ignored";
            value.network.VpnValues[client.Id] = true;
            value.store.SaveConfiguration(value.config);
            var loaded = value.store.LoadConfiguration();
            value.manager.Apply(loaded, loaded.Scenes[0]);
            Assert(value.network.RouteValues.Count(x => x.AdapterId == client.Adapter) == 2);
            Assert(value.store.Baseline()!.Before.Vpns.All(item => item.Id != client.Id));
            value.manager.RestoreSession();
            Assert(value.network.RouteValues.Count == 0);
            value.manager.RestoreOriginal();
            var notes = value.manager.RestoreDefault(loaded);
            Assert(value.network.VpnValues[client.Id] && !value.network.Switches.Contains(client.Id));
            Assert(notes.Any(note => note.Contains(client.Name)));
        });
        Test("missing observation adapter prevents any proxy, VPN or route changes before the switch", () =>
        {
            var value = Fixture();
            Observe(value.config);
            Throws(() => value.manager.Apply(value.config, value.config.Scenes[3]));
            Assert(value.guard.Starts == 0 && value.network.Writes == 0 && value.network.Resolves == 0);
            Assert(value.store.Baseline() == null && value.store.Read<Session>("session.json") == null);
        });
        Test("observe-only rejects explicit connect and disconnect actions", () =>
        {
            var value = Fixture();
            var client = Observe(value.config);
            foreach (var action in new[] { "连接", "断开" })
            {
                value.config.Scenes[0].Vpns.Single(item => item.Client == client.Id).Action = action;
                Throws(() => value.manager.Apply(value.config, value.config.Scenes[0]));
            }
            Assert(value.guard.Starts == 0 && value.network.Writes == 0);
        });
        Test("observed dependencies skip unavailable clients without DNS or target traffic", () =>
        {
            var value = Fixture();
            var client = Observe(value.config);
            var scene = value.config.Scenes[0];
            scene.Checks = [new() { Url = "https://203.0.113.2:443", Dependency = "auto" },
                            new() { Url = "ssh://code.example.test:2222", Dependency = client.Id }];
            var result = Probes.Run(value.config, scene, value.network).GetAwaiter().GetResult();
            Assert(result.Count == 2 && result.All(x => x.Status == "已跳过" && x.Detail.Contains(client.Name)));
            Assert(value.network.Resolves == 0 && value.network.Writes == 0);
        });
        Test("observed adapters reject physical, unknown, ambiguous and shared identities", () =>
        {
            var value = Fixture();
            var client = Observe(value.config);
            var guid = Guid.NewGuid();
            client.Adapter = guid.ToString("B").ToUpperInvariant();
            var adapter = new AdapterInfo(guid.ToString("D"), "My adapter", 30, true, false, ["198.51.100.2"], false);
            Assert(VpnCompatibility.RequireObserved(client, value.config, [adapter]) == adapter);
            foreach (var rejected in new[] { adapter with { Wifi = true }, adapter with { Physical = true },
                adapter with { Physical = null }, adapter with { Active = false }, adapter with { Addresses = [] } })
                Throws(() => VpnCompatibility.RequireObserved(client, value.config, [rejected]));
            client.Adapter = "My adapter";
            Throws(() => VpnCompatibility.RequireObserved(client, value.config, [adapter, adapter with { Id = "copy" }]));
            value.config.Vpns[0].Adapter = adapter.Id;
            Throws(() => VpnCompatibility.RequireObserved(client, value.config, [adapter]));
            client.Adapter = ""; client.ConnectionName = "My adapter";
            Throws(() => VpnCompatibility.RequireObserved(client, value.config, [adapter]));
        });
        Test("wired auto-selection uses hardware rather than an adapter name or arbitrary enumeration order", () =>
        {
            var value = Fixture();
            value.config.WiredAdapter = "";
            value.network.ExtraAdapters.Add(new("virt", "Ethernet 2", 29, true, false, ["192.0.2.23"], false));
            Assert(value.manager.Adapter(value.config, "wired")?.Id == "eth");
            value.network.ExtraAdapters.Add(new("eth2", "USB LAN", 30, true, false, ["192.0.2.24"], true));
            Assert(value.manager.Adapter(value.config, "wired") == null);
            value.config.WiredAdapter = "eth2";
            Assert(value.manager.Adapter(value.config, "wired")?.Index == 30);
            var guid = Guid.NewGuid();
            Assert(WindowsNetwork.IsPhysical(System.Net.NetworkInformation.NetworkInterfaceType.Tunnel, guid.ToString(), null) == false);
            Assert(WindowsNetwork.IsPhysical(System.Net.NetworkInformation.NetworkInterfaceType.Ethernet, guid.ToString(), null) == null);
            Assert(WindowsNetwork.IsPhysical(System.Net.NetworkInformation.NetworkInterfaceType.Ethernet,
                guid.ToString(), new Dictionary<Guid, bool> { [guid] = false }) == false);
        });
        Test("read-only VPN review is localized and never starts a program, changes state or contacts targets", () =>
        {
            var value = Fixture();
            var client = Observe(value.config);
            value.network.VpnValues[client.Id] = true;
            var original = JsonSerializer.Serialize(value.config);
            try
            {
                foreach (var tag in new[] { "zh-Hans", "zh-Hant", "en", "ja" })
                {
                    SelectLanguage(tag);
                    var report = VpnCompatibility.Inspect(value.config, value.network.Adapters(), value.network.SystemVpns());
                    Assert(report.Any(line => line.Contains("Ikev2")) && report.Contains(VpnCompatibility.ObserverHint));
                    if (tag is "en" or "ja") Assert(!VpnCompatibility.ObserverHint.Contains("仅观察"));
                    Assert(!ActionLabel("SecGateAccess / 安恒").Contains("SecGateAccess"));
                }
            }
            finally { SelectLanguage("zh-Hans"); }
            Assert(value.network.Writes == 0 && value.network.Resolves == 0 && original == JsonSerializer.Serialize(value.config));
        });
        Test("opting out after a managed switch preserves the connection across session and original recovery", () =>
        {
            var value = Fixture();
            value.manager.Apply(value.config, value.config.Scenes[4]);
            Assert(value.network.VpnValues["anheng"]);
            Observe(value.config);
            value.store.SaveConfiguration(value.config);
            value.network.Switches.Clear();
            value.manager.RestoreSession();
            value.manager.RestoreOriginal();
            Assert(value.network.VpnValues["anheng"] && !value.network.Switches.Contains("anheng"));
        });
        Test("an ambiguous wired route stops before any change while explicit binding works", () =>
        {
            var value = Fixture();
            value.config.WiredAdapter = "";
            value.network.ExtraAdapters.Add(new("eth2", "USB LAN", 30, true, false, ["192.0.2.24"], true));
            Throws(() => value.manager.Apply(value.config, value.config.Scenes[3]));
            Assert(value.network.Writes == 0 && value.guard.Starts == 0);
            value.config.WiredAdapter = "eth";
            value.manager.Apply(value.config, value.config.Scenes[3]);
            Assert(value.network.RouteValues.Any(r => r.AdapterId == "eth"));
        });
        Test("a connected VPN without its bound IPv4 interface never resolves a dependent test", () =>
        {
            var value = Fixture();
            value.network.VpnValues["company"] = true;
            value.config.Vpns[0].Adapter = "absent-adapter";
            var scene = value.config.Scenes[0];
            scene.Checks = [new() { Url = "https://code.example.test/", Dependency = "company" }];
            var result = Probes.Run(value.config, scene, value.network).GetAwaiter().GetResult().Single();
            Assert(result.Status == "已跳过" && value.network.Resolves == 0);
        });
        Test("public presets contain no private targets or VPN bindings", () =>
        {
            var value = new Configuration();
            value.Validate();
            Assert(value.Scenes.Count == 3 && value.Vpns.Count == 0);
            Assert(value.Scenes.All(scene => scene.Routes.Count == 0 && scene.Checks.Count == 0 && scene.Vpns.Count == 0));
        });
        Test("missing Clash controller preserves system proxy and allows VPN and routes", () =>
        {
            var value = Fixture();
            var configuration = value.config; configuration.Proxy.Kind = ProxyClient.Automatic;
            Assert(configuration.Proxy.Kind == ProxyClient.Automatic);
            var before = value.network.ProxyValue;
            value.network.CoreUnavailable = true;
            var notes = value.manager.Apply(configuration, configuration.Scenes[3]);
            Assert(value.network.Connected(configuration.Vpns[0]) && value.network.RouteValues.Count == 3);
            Assert(notes.Any(note => note.Contains("控制接口不可用")) && value.network.ProxyValue == before);
            Assert(value.store.Read<Session>("session.json")!.AppliedProxy == null);
        });
        Test("Clash scene manages rule mode TUN and the reachable mixed port", () =>
        {
            var value = Fixture();
            value.config.Proxy.Kind = "Clash / Mihomo";
            value.network.CoreValue = new("global", true);
            value.network.ProxyPort = 7897;
            var before = value.network.ProxyValue;
            value.manager.Apply(value.config, value.config.Scenes[2]);
            Assert(value.network.CoreValue == new CoreState("rule", false) &&
                value.network.ProxyValue.Server.Contains("127.0.0.1:7897"));
            value.manager.RestoreSession();
            Assert(value.network.CoreValue == new CoreState("global", true) && value.network.ProxyValue == before);
        });
        Test("Clash reads its HTTP proxy port from the local API", () =>
        {
            using var proxy = new TcpListener(IPAddress.Loopback, 0);
            proxy.Start();
            int port = ((IPEndPoint)proxy.LocalEndpoint).Port;
            using var controller = new TcpListener(IPAddress.Loopback, 0);
            controller.Start();
            int controllerPort = ((IPEndPoint)controller.LocalEndpoint).Port;
            var reply = Task.Run(async () =>
            {
                using var socket = await controller.AcceptTcpClientAsync();
                using var stream = socket.GetStream();
                using var reader = new StreamReader(stream);
                string? request = await reader.ReadLineAsync();
                Assert(request?.StartsWith("GET /configs ") == true);
                while (await reader.ReadLineAsync() is { Length: > 0 }) { }
                string payload = JsonSerializer.Serialize(new Dictionary<string, int> { ["mixed-port"] = port });
                byte[] response = Encoding.ASCII.GetBytes($"HTTP/1.1 200 OK\r\nContent-Length: {payload.Length}\r\nConnection: close\r\n\r\n{payload}");
                await stream.WriteAsync(response);
            });
            var client = new ProxyClient { Kind = ProxyClient.Manual, Controller = $"http://127.0.0.1:{controllerPort}" };
            Assert(new WindowsNetwork().ReachableProxyPort(client) == port);
            reply.GetAwaiter().GetResult();
        });
#if WINDOWS
        Test("automatic proxy reads an authenticated core endpoint and legacy Clash mode", () =>
        {
            using var endpoint = new TcpListener(IPAddress.Loopback, 0);
            endpoint.Start();
            int port = ((IPEndPoint)endpoint.LocalEndpoint).Port;
            string path = Path.Combine(root, "client.yaml");
            File.WriteAllText(path, $"external-controller: \"0.0.0.0:{port}\" # runtime API\nsecret: 'preview#token'\n" +
                "dns:\n  secret: unrelated\n");
            var server = Task.Run(async () =>
            {
                for (int call = 0; call < 2; call++)
                {
                    using var socket = await endpoint.AcceptTcpClientAsync();
                    using var stream = socket.GetStream();
                    using var reader = new StreamReader(stream);
                    Assert((await reader.ReadLineAsync())?.StartsWith("GET /configs ") == true);
                    bool authenticated = false;
                    while (await reader.ReadLineAsync() is { Length: > 0 } header)
                        authenticated |= header.Equals("Authorization: Bearer preview#token", StringComparison.OrdinalIgnoreCase);
                    Assert(authenticated);
                    const string payload = """{"mode":"rule","mixed-port":7897}""";
                    await stream.WriteAsync(Encoding.ASCII.GetBytes(
                        $"HTTP/1.1 200 OK\r\nContent-Length: {payload.Length}\r\nConnection: close\r\n\r\n{payload}"));
                }
            });
            var network = new WindowsNetwork();
            var proxy = network.FindProxy(new ProxyClient { ConfigPath = path });
            Assert(proxy?.DetectedConfigPath == path && proxy.ProtectedToken.Length == 0);
            Assert(network.Core(proxy!) == new CoreState("rule", null));
            server.GetAwaiter().GetResult();
            File.WriteAllText(path, $"external-controller: 127.0.0.1:{port + (port == 65535 ? -1 : 1)}");
            Throws(() => network.Core(proxy!));
            File.WriteAllText(path, "external-controller: 192.0.2.1:9090\nsecret: 'private'\n");
            Assert(network.FindProxy(new ProxyClient { ConfigPath = path }) == null);
        });
#endif
        Test("saved proxy choices still load", () =>
        {
            var value = Fixture();
            value.config.Proxy.Kind = "Clash / Mihomo";
            value.config.Scenes[0].Mode = "rule";
            value.store.SaveConfiguration(value.config);
            var saved = value.store.LoadConfiguration();
            Assert(saved.Proxy.Kind == "Clash / Mihomo" && saved.Scenes[0].SystemProxy && saved.Scenes[0].Mode == "rule");
        });
        Test("automatic scenes and recovery keep the same controller within a session", () =>
        {
            var value = Fixture();
            value.config.Proxy.Kind = ProxyClient.Automatic;
            var first = value.config.Proxy with { Controller = "http://127.0.0.1:9097/", DetectedConfigPath = "first.yaml" };
            value.network.DetectedProxy = first;
            value.network.CoreValue = new("global", true);
            value.manager.Apply(value.config, value.config.Scenes[2]);
            value.network.DetectedProxy = first with { Controller = "http://127.0.0.1:9098/", DetectedConfigPath = "second.yaml" };
            value.manager.Apply(value.config, value.config.Scenes[2]);
            value.manager.RestoreSession();
            Assert(value.network.CoreControllers.SequenceEqual([first.Controller, first.Controller]));
            Assert(value.network.CoreValue == new CoreState("global", true));
            Assert(value.store.Baseline()!.Configuration.Proxy.DetectedConfigPath == "first.yaml");
        });
        Test("incomplete Windows metric rows do not break other adapters", () =>
        {
            var rows = JsonSerializer.Deserialize<List<WindowsNetwork.MetricRow>>("""
                [
                  {"InterfaceIndex": 10, "InterfaceMetric": null, "Automatic": "Enabled"},
                  {"InterfaceIndex": 20, "InterfaceMetric": "unknown", "Automatic": "Disabled"},
                  {"InterfaceIndex": 21, "InterfaceMetric": 12},
                  {"InterfaceIndex": 22, "InterfaceMetric": "42", "Automatic": "Enabled"},
                  {"InterfaceIndex": 11, "InterfaceMetric": 4294967295, "Automatic": "Disabled"}
                ]
                """)!;
            var adapters = rows.Select(row => new AdapterInfo(row.InterfaceIndex.ToString(), "", row.InterfaceIndex, true, false, [])).ToList();
            Assert(WindowsNetwork.ReadMetrics(rows, adapters).SequenceEqual(
                [new("22", 22, true, 42), new("11", 11, false, uint.MaxValue)]));
        });
        Test("missing interface metric skips that priority write and allows routes", () =>
        {
            var value = Fixture();
            value.network.MetricValues.RemoveAll(metric => metric.AdapterId == "eth");
            var notes = value.manager.Apply(value.config, value.config.Scenes[0]);
            Assert(notes.Any(note => note.Contains("Ethernet")) && value.network.RouteValues.Count == 1);
            Assert(value.network.MetricValues.SequenceEqual([new("wifi", 11, false, 5)]));
            value.manager.RestoreSession();
            Assert(value.network.MetricValues.SequenceEqual([new("wifi", 11, true, 25)]));
        });
        Test("priority presets connect their selected VPN", () =>
        {
            var scenes = Fixture().config.Scenes;
            Assert(scenes[3].Vpns.Single(action => action.Client == "company").Action == "连接");
            Assert(scenes[4].Vpns.Single(action => action.Client == "anheng").Action == "连接");
        });
        Test("reject nonlocal proxy", () => { var value = Fixture().config; value.Proxy.Host = "8.8.8.8"; Throws(value.Validate); });
        Test("localhost and IPv6 loopback proxy addresses", () =>
        {
            var value = Fixture(); value.config.Proxy.Host = "localhost"; value.config.Validate();
            value.config.Proxy.Host = "::1"; value.manager.Apply(value.config, value.config.Scenes[0]);
            Assert(value.network.ProxyValue.Server.Contains("http=[::1]:7890"));
        });
        Test("reject controller credentials", () =>
        {
            var value = new Configuration();
            value.Proxy.Kind = "Clash / Mihomo";
            value.Proxy.Controller = "http://user:password@127.0.0.1";
            Throws(value.Validate);
        });
        Test("reject invalid gateway", () => { var value = Fixture().config; value.Scenes[0].Routes[0].Gateway = "bad"; Throws(value.Validate); });
        Test("reject conflicting VPN identifiers", () => { var value = Fixture().config; value.Vpns[0].Id = "wired"; Throws(value.Validate); });
        Test("reject unsupported TUN action", () => { var value = new Configuration(); value.Scenes[0].Tun = "invalid"; Throws(value.Validate); });
        Test("reject removed scene VPN", () => { var value = Fixture().config; value.Vpns.Clear(); Throws(value.Validate); });
        Test("SSH URL keeps all-port host route semantics", () => { var target = new CheckTarget { Url = "ssh://git@code.example.test:2222/test" }; Assert(target.GetUri().Port == 2222); });
        Test("disabled checks do not read network", () =>
        {
            var value = Fixture(); var scene = value.config.Scenes[0]; scene.Checks.ForEach(check => check.Enabled = false);
            var checks = Probes.Run(value.config, scene, value.network).GetAwaiter().GetResult();
            Assert(checks.Count == 5 && checks.All(check => check.Status == "已跳过") && value.network.Reads == 0);
        });
        Test("disconnected VPN checks skip without resolving", () =>
        {
            var value = Fixture(); var scene = value.config.Scenes[0]; scene.Checks = scene.Checks.Where(check => check.Dependency != "wired").ToList();
            var checks = Probes.Run(value.config, scene, value.network).GetAwaiter().GetResult();
            Assert(checks.Count == 4 && checks.All(check => check.Status == "已跳过") && value.network.Resolves == 0);
        });
        Test("shared VPN and TUN decisions preserve existing connections", () =>
        {
            foreach (bool current in new[] { false, true })
            {
                Assert(SharedCore.SwitchPlan("保持", current) == (current, false));
                foreach (string on in new[] { "开启", "连接" })
                    Assert(SharedCore.SwitchPlan(on, current) == (true, !current));
                foreach (string off in new[] { "关闭", "断开" })
                    Assert(SharedCore.SwitchPlan(off, current) == (false, current));
            }
            Throws(() => SharedCore.SwitchPlan("invalid", false));
        });
        Test("shared core validates probe schemes, ports and credentials", () =>
        {
            foreach (string url in new[] { "http://service.example", "https://service.example:65535", "ssh://demo@service.example" })
                Assert(new CheckTarget { Url = url }.GetUri().Host == "service.example");
            foreach (string url in new[] { "ftp://service.example", "http://service.example:0", "https://service.example:",
                "ssh://@service.example", "https://demo@service.example", "ssh://demo:example@service.example",
                "http://service.example:65536", "http://service.example/with space" })
                Throws(() => new CheckTarget { Url = url }.GetUri());
        });
        Test("automatic loopback bypasses internet unless explicitly bound", () =>
        {
            var scene = new Scene();
            foreach (string url in new[] { "http://localhost", "https://LOCALHOST.:443/", "http://127.0.0.2", "ssh://[::1]" })
            {
                var target = new CheckTarget { Url = url };
                Assert(Probes.Dependency(scene, target, target.GetUri()) == "always", url);
            }
            var local = new CheckTarget { Url = "http://localhost" };
            scene.Routes.Add(new RouteTarget { Host = "localhost", Exit = "wired" });
            Assert(Probes.Dependency(scene, local, local.GetUri()) == "wired");
            local.Dependency = "company";
            Assert(Probes.Dependency(scene, local, local.GetUri()) == "company");
            var external = new CheckTarget { Url = "https://service.example" };
            Assert(Probes.Dependency(scene, external, external.GetUri()) == "internet");
        });
        Test("automatic dependency matches normalized domain and skips a disconnected VPN", () =>
        {
            var value = Fixture(); var scene = value.config.Scenes[0];
            scene.Checks = [new() { Url = "https://CODE.EXAMPLE.TEST.:8080/", Dependency = "auto" }];
            Assert(Probes.Run(value.config, scene, value.network).GetAwaiter().GetResult()[0].Status == "已跳过");
            Assert(value.network.Resolves == 0);
        });
        Test("automatic dependency is based on host across ports", () =>
        {
            var value = Fixture(); var scene = value.config.Scenes[0];
            scene.Checks = [new() { Url = "http://198.51.100.1:12345/", Dependency = "auto" }];
            Assert(Probes.Run(value.config, scene, value.network).GetAwaiter().GetResult()[0].Status == "已跳过");
        });
        Test("apply records baseline and owned route", () =>
        {
            var value = Fixture(); var before = value.network.ProxyValue;
            value.manager.Apply(value.config, value.config.Scenes[0]);
            Assert(value.store.Baseline()!.Before.Proxy == before && value.network.RouteValues.Count == 1 && value.guard.Starts == 1);
            Assert(value.store.Read<Session>("session.json")!.Routes.Count == 1);
        });
        Test("guard failure prevents every network write", () =>
        {
            var value = Fixture(); value.guard.Fail = true;
            Throws(() => value.manager.Apply(value.config, value.config.Scenes[0]));
            Assert(value.network.Writes == 0);
        });
        Test("persistent baseline stays immutable across switches", () =>
        {
            var value = Fixture(); value.manager.Apply(value.config, value.config.Scenes[0]);
            byte[] original = File.ReadAllBytes(value.store.PathFor("baseline.json"));
            var scene = JsonData.Clone(value.config.Scenes[0]); scene.SystemProxy = false;
            value.manager.Apply(value.config, scene);
            Assert(original.SequenceEqual(File.ReadAllBytes(value.store.PathFor("baseline.json"))));
        });
        Test("scene-only edit does not restore or restart session", () =>
        {
            var value = Fixture(); value.manager.Apply(value.config, value.config.Scenes[0]);
            string id = value.store.Read<Session>("session.json")!.Id;
            value.config.Scenes[0].Name = "edited"; value.manager.Apply(value.config, value.config.Scenes[0]);
            Assert(value.store.Read<Session>("session.json")!.Id == id && value.guard.Cleans == 0);
        });
        Test("restore returns proxy metrics and owned routes", () =>
        {
            var value = Fixture(); var before = value.manager.Capture(value.config);
            value.manager.Apply(value.config, value.config.Scenes[0]); value.manager.RestoreSession();
            Assert(value.network.ProxyValue == before.Proxy && value.network.RouteValues.Count == 0);
            Assert(value.network.MetricValues.SequenceEqual(before.Metrics) && value.guard.Cleans == 1);
        });
        Test("restore preserves an identical preexisting route", () =>
        {
            var value = Fixture(); var route = new RouteInfo("192.0.2.10", "eth", 10, "192.0.2.1", 3);
            value.network.RouteValues.Add(route); value.manager.Apply(value.config, value.config.Scenes[0]); value.manager.RestoreSession();
            Assert(value.network.RouteValues.SequenceEqual([route]));
        });
        Test("restore preserves unrelated route", () =>
        {
            var value = Fixture(); var foreign = new RouteInfo("203.0.113.99", "other", 12, "1.2.3.4", 1);
            value.network.RouteValues.Add(foreign); value.manager.Apply(value.config, value.config.Scenes[0]); value.manager.RestoreSession();
            Assert(value.network.RouteValues.SequenceEqual([foreign]));
        });
        Test("external proxy change survives session restoration", () =>
        {
            var value = Fixture(); value.manager.Apply(value.config, value.config.Scenes[0]);
            var foreign = new ProxyState(3, "external:999", "", ""); value.network.ProxyValue = foreign;
            value.manager.RestoreSession(); Assert(value.network.ProxyValue == foreign);
        });
        Test("background recovery does not launch third-party client commands", () =>
        {
            var value = Fixture(); value.manager.Apply(value.config, value.config.Scenes[4]);
            value.network.Switches.Clear();
            Throws(() => value.manager.RestoreSession(automatic: true));
            Assert(!value.network.Switches.Contains("anheng"));
        });
        Test("unmanaged VPN state survives background restore", () =>
        {
            var value = Fixture(); value.manager.Apply(value.config, value.config.Scenes[0]);
            value.network.VpnValues["anheng"] = true;
            value.manager.RestoreSession(automatic: true);
            Assert(value.network.VpnValues["anheng"] && value.network.Switches.Count == 0);
        });
        Test("a managed VPN is restored on exit", () =>
        {
            var value = Fixture(); value.manager.Apply(value.config, value.config.Scenes[3]);
            Assert(value.network.VpnValues["company"]);
            value.manager.RestoreSession();
            Assert(!value.network.VpnValues["company"]);
        });
        Test("scene replacement removes obsolete bypass and releases Wi-Fi priority", () =>
        {
            var value = Fixture(); var original = value.network.MetricValues.ToList();
            value.manager.Apply(value.config, value.config.Scenes[0]);
            Assert(value.network.ProxyValue.Bypass.Contains("192.0.2.10"));
            var second = value.config.Scenes[2]; second.Routes.Clear(); second.WifiFirst = false;
            value.manager.Apply(value.config, second);
            Assert(!value.network.ProxyValue.Bypass.Contains("192.0.2.10"));
            Assert(value.network.MetricValues.SequenceEqual(original));
            Assert(value.network.RouteValues.Count == 0);
        });
        Test("external proxy becomes the next recovery point", () =>
        {
            var value = Fixture(); value.manager.Apply(value.config, value.config.Scenes[0]);
            var foreign = new ProxyState(3, "external:999", "external.test", "");
            value.network.ProxyValue = foreign;
            value.manager.Apply(value.config, value.config.Scenes[1]);
            value.manager.RestoreSession();
            Assert(value.network.ProxyValue == foreign);
        });
        Test("a failed guard also blocks default reset until rearmed", () =>
        {
            var value = Fixture(); value.guard.Fail = true;
            Throws(() => value.manager.Apply(value.config, value.config.Scenes[0]));
            Throws(() => value.manager.RestoreDefault(value.config));
            Assert(value.network.Writes == 0);
        });
        Test("a damaged baseline blocks every switch attempt", () =>
        {
            var value = Fixture();
            File.WriteAllText(value.store.PathFor("baseline.json"), "null");
            for (int i = 0; i < 2; i++) Throws(() => value.manager.Apply(value.config, value.config.Scenes[0]));
            Assert(value.network.Writes == 0 && value.guard.Starts == 0);
        });
        Test("same adapter cannot be used for both network types", () =>
        {
            var value = Fixture(); value.config.WiredAdapter = "WIFI"; Throws(value.config.Validate);
        });
        Test("duplicate VPN instructions are rejected", () =>
        {
            var value = Fixture(); value.config.Scenes[0].Vpns.Add(new VpnAction { Client = "company", Action = "断开" });
            Throws(value.config.Validate);
        });
        Test("conflicting domains are rejected before network access", () =>
        {
            var value = Fixture(); var scene = value.config.Scenes[0];
            scene.Routes.Add(new RouteTarget { Host = "CODE.EXAMPLE.TEST.", Exit = "wired" });
            Throws(() => value.manager.Apply(value.config, scene));
            Assert(value.network.Reads == 0 && value.network.Writes == 0 && value.network.Resolves == 0);
        });
        Test("internationalized domain matches its ASCII spelling", () =>
        {
            Assert(RouteTarget.TryHostKey("例子.测试", out string key) && key == "xn--fsqu00a.xn--0zwm56d");
        });
        Test("reject mistyped and abbreviated IPv4 addresses", () =>
        {
            foreach (string address in new[] { "127.1", "12345", "999.999.1.1", "1.2.3.4:8443" })
                Assert(!RouteTarget.TryHostKey(address, out _));
        });
        Test("missing probe dependency is reported when saving", () =>
        {
            var value = Fixture(); value.config.Scenes[0].Checks[0].Dependency = "removed"; Throws(value.config.Validate);
        });
        Test("invalid third-party client paths are rejected", () =>
        {
            Assert(!VpnClient.ValidExecutable("relative.exe") && !VpnClient.ValidExecutable(@"\\server\network\client.exe"));
        });
        Test("failed switch rolls back writes", () =>
        {
            var value = Fixture(); var before = value.network.ProxyValue; value.network.FailProxyOnce = true;
            Throws(() => value.manager.Apply(value.config, value.config.Scenes[0]));
            Assert(value.network.ProxyValue == before && value.network.RouteValues.Count == 0 &&
                value.store.Read<Session>("session.json")!.Status == "restored");
        });
        Test("partial recovery retains routes and supports retry", () =>
        {
            var value = Fixture(); value.manager.Apply(value.config, value.config.Scenes[0]); value.network.FailRemove = true;
            Throws(() => value.manager.RestoreSession());
            Assert(value.store.Read<Session>("session.json")!.Routes.Count == 1 && value.store.Read<Session>("session.json")!.Status == "failed");
            value.network.FailRemove = false; value.manager.RestoreSession(); Assert(value.network.RouteValues.Count == 0);
        });
        Test("first baseline restore is separate from latest session", () =>
        {
            var value = Fixture(); var original = value.network.ProxyValue;
            value.manager.Apply(value.config, value.config.Scenes[0]); value.manager.RestoreSession();
            value.network.ProxyValue = new ProxyState(3, "later:555", "", "");
            value.manager.Apply(value.config, value.config.Scenes[0]); value.manager.RestoreOriginal();
            Assert(value.network.ProxyValue == original && value.network.RouteValues.Count == 0);
        });
        Test("baseline corruption is rejected without deleting bytes", () =>
        {
            var value = Fixture(); value.manager.Apply(value.config, value.config.Scenes[0]);
            string path = value.store.PathFor("baseline.json"); string corrupted = File.ReadAllText(path).Replace("proxy-original", "changed");
            File.WriteAllText(path, corrupted); Throws(() => value.store.Baseline()); Assert(File.ReadAllText(path) == corrupted);
        });
        Test("default restoration works with damaged baseline", () =>
        {
            var value = Fixture(); value.manager.Apply(value.config, value.config.Scenes[0]);
            File.WriteAllText(value.store.PathFor("baseline.json"), "{damaged");
            value.manager.RestoreDefault(value.config); Assert(value.network.ProxyValue.Flags == 1 && value.network.RouteValues.Count == 0);
        });
        Test("configuration repair preserves damaged original", () =>
        {
            var value = Fixture(); File.WriteAllText(value.store.PathFor("config.json"), "{broken");
            Throws(() => value.store.LoadConfiguration()); value.store.SaveConfiguration(value.config);
            Assert(Directory.GetFiles(value.store.DirectoryPath, "config-damaged-*.json").Length == 1);
        });
        Test("closed proxy does not block direct-network scene", () =>
        {
            var value = Fixture(); value.config.Proxy.Kind = "Clash / Mihomo"; value.network.CoreUnavailable = true;
            var scene = value.config.Scenes[1]; value.manager.Apply(value.config, scene);
            Assert(value.network.ProxyValue.Flags == 1);
        });
        Test("VPN connects with TUN temporarily paused and keeps original TUN", () =>
        {
            var value = Fixture(); value.config.Proxy.Kind = "Clash / Mihomo"; value.network.CoreValue = new("rule", true);
            value.config.Scenes[0].Vpns[0].Action = "连接"; value.network.RequireTunOffForConnect = true;
            value.manager.Apply(value.config, value.config.Scenes[0]);
            Assert(value.network.Connected(value.config.Vpns[0]) && value.network.CoreValue.Tun == true);
        });
        Test("unmanaged global tunnel keeps default recovery pending", () =>
        {
            var value = Fixture(); value.network.GlobalTunnel = true;
            Throws(() => value.manager.RestoreDefault(value.config));
        });
        Test("default recovery captures baseline before its first write", () =>
        {
            var value = Fixture(); var original = value.network.ProxyValue;
            value.manager.RestoreDefault(value.config);
            Assert(value.store.Baseline()!.Before.Proxy == original && value.guard.Starts == 1);
            Assert(value.network.MetricValues.Single(metric => metric.AdapterId == "wifi").Metric == 5);
            value.manager.RestoreOriginal(); Assert(value.network.ProxyValue == original);
        });
        Test("pending recovery leaves local configuration usable", () =>
        {
            var value = Fixture(); value.store.Write("session.json", new Session { Status = "failed" });
            value.store.SaveConfiguration(value.config); Assert(value.store.LoadConfiguration().Scenes.Count == 5);
            Throws(() => value.manager.Apply(value.config, value.config.Scenes[0]));
        });
#if WINDOWS
        Test("DPAPI token round trip uses current account", () =>
        {
            string encrypted = TokenProtection.Protect("self-test-token");
            Assert(encrypted != "self-test-token" && TokenProtection.Unprotect(encrypted) == "self-test-token");
        });
        Test("native entry filters runtime injection environment", () =>
            Assert(Environment.GetEnvironmentVariable("DOTNET_STARTUP_HOOKS") == null));
#endif
        Test("HTTP HEAD response through normal probe entry", () => Assert(ProbeServer("http").Status == "有响应"));
        if (Socket.OSSupportsIPv6)
            Test("IPv6 literal HTTP probe uses loopback", () => Assert(ProbeServer("http", ipv6: true).Status == "有响应"));
        Test("SSH response through normal probe entry", () => Assert(ProbeServer("ssh").Status == "有响应"));
        Test("HTTPS certificate is verified", () =>
        {
            var response = ProbeServer("https");
            Assert(response.Status == "证书待确认", JsonSerializer.Serialize(response));
        });
#if WINDOWS
        Test("native forms construct with editable scenes", () =>
        {
            var value = Fixture();
            using var main = new MainForm(value.store, value.network, value.guard);
            using var recovery = new RecoveryForm(value.store, value.network, value.guard);
            main.Show(); recovery.CreateControl();
            Application.DoEvents();
            Assert(main.Text == "络枢" && recovery.Text == "络枢恢复工具" && MainForm.VersionText.StartsWith("0.5.0"));
            IEnumerable<Control> Descendants(Control parent) =>
                parent.Controls.Cast<Control>().SelectMany(control => new[] { control }.Concat(Descendants(control)));
            var list = Descendants(main).OfType<ListBox>().Single();
            Assert(main.Visible && list.Visible && list.Width > 0 && list.Height > 0 && list.Items.Count == 3);
            foreach (int index in new[] { 1, 2, 0 })
            {
                list.SelectedIndex = index;
                Application.DoEvents();
                Assert(list.SelectedItem is Scene scene && scene.Name == Defaults.Scenes()[index].Name);
            }
            var tabs = Descendants(main).OfType<TabControl>().Single();
            Assert(tabs.TabPages.Count == 5 && tabs.Visible);
            foreach (TabPage tab in tabs.TabPages)
            {
                tabs.SelectedTab = tab;
                Application.DoEvents();
                Assert(tab.Visible && tab.ClientSize.Width > 0 && tab.ClientSize.Height > 0);
            }
            tabs.SelectedIndex = 0;
            if (output != null)
            {
                main.PerformLayout();
                main.Refresh();
                Application.DoEvents();
                using var bitmap = new Bitmap(main.Width, main.Height);
                main.DrawToBitmap(bitmap, new Rectangle(Point.Empty, bitmap.Size));
                bitmap.Save(Path.Combine(Path.GetDirectoryName(output)!, "windows-window.png"));
            }
        });
        Test("live language switch preserves unsaved inputs and selected profile", () =>
        {
            var value = Fixture();
            value.store.SaveConfiguration(value.config);
            using var main = new MainForm(value.store, value.network, value.guard);
            main.Show();
            Application.DoEvents();
            var language = (ComboBox)main.Controls.Find("languageSelector", true).Single();
            var scenes = (ListBox)main.Controls.Find("sceneList", true).Single();
            var name = (TextBox)main.Controls.Find("profileName", true).Single();
            var token = (TextBox)main.Controls.Find("proxyToken", true).Single();
            var mode = (ComboBox)main.Controls.Find("routingMode", true).Single();
            scenes.SelectedIndex = 1;
            name.Text = "保持 & test";
            token.Text = "draft-placeholder";
            mode.SelectedItem = "global";
            try
            {
                foreach (var tag in new[] { "ja", "zh-Hant", "en", "zh-Hans" })
                {
                    language.SelectedValue = tag;
                    Application.DoEvents();
                    Assert(Language == tag && main.Text == Translate("络枢") && scenes.SelectedIndex == 1);
                    Assert(name.Text == "保持 & test" && token.Text == "draft-placeholder" && (string?)mode.SelectedItem == "global");
                    Assert(value.store.LoadConfiguration().Scenes[1].Name == value.config.Scenes[1].Name);
                    using var recovery = new RecoveryForm(value.store, value.network, value.guard);
                    Assert(recovery.Text == Translate("络枢恢复工具"));
                }
            }
            finally { SelectLanguage("zh-Hans"); }
        });
        Test("process identity includes process creation time", () =>
        {
            using var process = Process.GetCurrentProcess();
            Assert(ProcessIdentity.Alive(process.Id, process.StartTime.ToUniversalTime().Ticks));
            Assert(!ProcessIdentity.Alive(process.Id, process.StartTime.ToUniversalTime().Ticks - 1));
        });
        Test("application relaunch reopens existing instance and exits cleanly", () =>
        {
            var uiStore = new Store(Path.Combine(root, "ui-process"));
            Process Launch()
            {
                var start = new ProcessStartInfo(Environment.ProcessPath!) { UseShellExecute = false };
                start.ArgumentList.Add("--data-dir"); start.ArgumentList.Add(uiStore.DirectoryPath);
                return Process.Start(start)!;
            }
            using var first = Launch();
            try
            {
                Assert(first.WaitForInputIdle(15000), "first GUI did not initialize");
                using var second = Launch();
                Assert(second.WaitForExit(15000) && second.ExitCode == 0, "relaunch did not return successfully");
                for (int attempt = 0; attempt < 30 && File.Exists(uiStore.PathFor("show-request.txt")); attempt++) Thread.Sleep(100);
                Assert(!File.Exists(uiStore.PathFor("show-request.txt")) && !first.HasExited, "existing GUI did not consume reopen request");
                Program.RequestExit(uiStore);
                Assert(first.WaitForExit(15000) && first.ExitCode == 0, "GUI did not exit cleanly");
            }
            finally { if (!first.HasExited) first.Kill(entireProcessTree: true); }
        });
        if (live)
        {
            Test("Windows read-only adapter metric and VPN APIs", () =>
            {
                var windows = new WindowsNetwork();
                Assert(windows.Adapters().Count > 0); windows.Metrics(); windows.SystemVpns();
            });
            Test("native WinINet settings write and restore", () =>
            {
                var before = NativeProxy.Read();
                try { NativeProxy.Write(before with { Flags = 1 }); Assert(NativeProxy.Read().Flags == 1); }
                finally { NativeProxy.Write(before); }
                Assert(NativeProxy.Read() == before);
            });
            Test("temporary ActiveStore host route create and remove", () =>
            {
                var windows = new WindowsNetwork(); var adapter = windows.Adapters().First(item => item.Active);
                var route = new RouteInfo("198.51.100.77", adapter.Id, adapter.Index, "0.0.0.0", 3);
                Assert(windows.Routes(route.Host).Count == 0);
                try { windows.AddRoute(route); Assert(windows.Routes(route.Host).Contains(route)); }
                finally { windows.RemoveRoute(route); }
                Assert(windows.Routes(route.Host).Count == 0);
            });
            Test("scheduled recovery task lifecycle", () =>
            {
                var protectedRoot = new Store();
                var protectedStore = new Store(Path.Combine(protectedRoot.DirectoryPath, "test-" + Guid.NewGuid().ToString("N")));
                RecoverySecurity.RequireTrusted(protectedStore);
                using var process = Process.GetCurrentProcess();
                var session = new Session { OwnerPid = process.Id, OwnerStarted = process.StartTime.ToUniversalTime().Ticks, Status = "armed" };
                protectedStore.Write("session.json", session); var realGuard = new RecoveryGuard(protectedStore);
                try
                {
                    realGuard.Start(session); Assert(File.Exists(protectedStore.PathFor("guard-" + session.Id + ".ready")));
                    string descriptor = WindowsNetwork.PowerShell<string>(
                        "$service=New-Object -ComObject Schedule.Service; $service.Connect(); " +
                        "ConvertTo-Json -InputObject ($service.GetFolder('\\').GetTask($p.Name).GetSecurityDescriptor(7)) -Compress",
                        new { Name = "Luoshu-Recovery-" + session.Id });
                    var security = new System.Security.AccessControl.RawSecurityDescriptor(descriptor);
                    foreach (System.Security.AccessControl.CommonAce ace in security.DiscretionaryAcl!)
                        if (ace.AceQualifier == System.Security.AccessControl.AceQualifier.AccessAllowed)
                            Assert(ace.SecurityIdentifier.IsWellKnown(System.Security.Principal.WellKnownSidType.BuiltinAdministratorsSid) ||
                                ace.SecurityIdentifier.IsWellKnown(System.Security.Principal.WellKnownSidType.LocalSystemSid) ||
                                (ace.AccessMask & 0x500D0006) == 0, "Task grants modification rights to an unelevated identity.");
                    session.Status = "restored"; protectedStore.Write("session.json", session); realGuard.Clean(session);
                }
                finally
                {
                    session.Status = "restored"; protectedStore.Write("session.json", session); realGuard.Clean(session);
                    Thread.Sleep(3000);
                    Directory.Delete(protectedStore.DirectoryPath, true);
                }
            });
            Test("recovery rejects user-writable task paths", () =>
            {
                var value = Fixture();
                Throws(() => new RecoveryGuard(value.store).Start(new Session()));
            });
            Test("recovery directory owner and inherited permissions", () =>
            {
                var secure = new Store(); RecoverySecurity.RequireTrusted(secure);
                var file = secure.PathFor("permission-test-" + Guid.NewGuid().ToString("N") + ".json");
                try
                {
                    File.WriteAllText(file, "{}");
                    var rules = new FileInfo(file).GetAccessControl().GetAccessRules(true, true, typeof(System.Security.Principal.SecurityIdentifier));
                    Assert(rules.Cast<System.Security.AccessControl.FileSystemAccessRule>().Any(rule =>
                        ((System.Security.Principal.SecurityIdentifier)rule.IdentityReference).Value == "S-1-3-4" &&
                        rule.AccessControlType == System.Security.AccessControl.AccessControlType.Allow));
                    PermissionTest.AssertUnelevatedDenied(file);
                }
                finally { File.Delete(file); }
            });
        }
#endif
        bool success = results.Values.All(value => value == "passed");
        Program.WriteOutput(output, new { success, count = results.Count, liveNetworkChecks = live, results });
        try { Directory.Delete(root, true); } catch (IOException) { }
        return success ? 0 : 1;
    }

    private static ProbeResult ProbeServer(string protocol, bool ipv6 = false)
    {
        string host = ipv6 ? "[::1]" : "127.0.0.1";
        using var listener = new TcpListener(ipv6 ? IPAddress.IPv6Loopback : IPAddress.Loopback, 0); listener.Start();
        int port = ((IPEndPoint)listener.LocalEndpoint).Port;
        var server = Task.Run(async () =>
        {
            using var tcp = await listener.AcceptTcpClientAsync();
            if (protocol == "ssh")
            {
                await tcp.GetStream().WriteAsync("SS"u8.ToArray());
                await Task.Delay(20);
                await tcp.GetStream().WriteAsync("H-2.0-LuoshuTest\r\n"u8.ToArray());
                return;
            }
            if (protocol == "https")
            {
                using var rsa = RSA.Create(2048);
                var request = new CertificateRequest("CN=localhost", rsa, HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1);
                using var created = request.CreateSelfSigned(DateTimeOffset.Now.AddDays(-1), DateTimeOffset.Now.AddDays(1));
                using var certificate = X509CertificateLoader.LoadPkcs12(created.Export(X509ContentType.Pfx), null);
                using var ssl = new SslStream(tcp.GetStream());
                try { await ssl.AuthenticateAsServerAsync(certificate); }
                catch (System.Security.Authentication.AuthenticationException) { }
                catch (IOException) { }
                return;
            }
            var bytes = new byte[2048]; int read = await tcp.GetStream().ReadAsync(bytes);
            if (read == 0) return;
            await tcp.GetStream().WriteAsync("HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"u8.ToArray());
        });
        var scene = new Scene { Checks = [new() { Name = protocol, Url = protocol + "://" + host + ":" + port + "/", Dependency = "auto" }] };
        var result = Probes.Run(new Configuration(), scene, new FakeNetwork { Offline = true }).GetAwaiter().GetResult()[0];
        server.Wait(TimeSpan.FromSeconds(10));
        return result;
    }

    private sealed class FakeGuard : IRecoveryGuard
    {
        public int Starts, Cleans; public bool Fail;
        public void Start(Session session) { Starts++; if (Fail) throw new IOException("guard unavailable"); }
        public void Clean(Session session) { Cleans++; }
    }
    private sealed class FakeNetwork : INetwork
    {
        public int Reads, Writes, Resolves;
        public bool Offline, FailProxyOnce, FailRemove, CoreUnavailable, GlobalTunnel, RequireTunOffForConnect;
        public ProxyState ProxyValue = new(9, "proxy-original", "<local>", "https://pac-original/");
        public List<InterfaceMetric> MetricValues = [new("wifi", 11, true, 25), new("eth", 10, true, 25)];
        public List<RouteInfo> RouteValues = [];
        public Dictionary<string, bool> VpnValues = new() { ["company"] = false, ["anheng"] = false };
        public List<string> Switches = [];
        public CoreState CoreValue = new("rule", false);
        public ProxyClient? DetectedProxy;
        public List<string> CoreControllers = [];
        public int? ProxyPort;
        public List<AdapterInfo> ExtraAdapters = [];
        public List<AdapterInfo> Adapters()
        {
            Reads++;
            if (Offline) return [];
            var values = new List<AdapterInfo> { new("eth", "Ethernet", 10, true, false, ["192.0.2.11"], true),
                new("wifi", "Wi-Fi", 11, true, true, ["192.0.2.20"], true) };
            values.InsertRange(0, ExtraAdapters);
            if (VpnValues.GetValueOrDefault("company")) values.Add(new("vpn-company", "VPN", 20, true, false, ["198.51.100.71"], false));
            if (VpnValues.GetValueOrDefault("anheng")) values.Add(new("vpn-anheng", "SecGateAccess", 21, true, false, ["203.0.113.70"], false));
            return values;
        }
        public List<SystemVpnProfile>? Inventory = [new("VPN", "Ikev2", "Disconnected", false)];
        public List<SystemVpnProfile> SystemVpns() => Inventory?.ToList() ?? throw new InvalidOperationException("Inventory unavailable");
        public List<InterfaceMetric> Metrics() { Reads++; return MetricValues.ToList(); }
        public void SetMetric(InterfaceMetric metric) { Writes++; MetricValues.RemoveAll(item => item.AdapterId == metric.AdapterId); MetricValues.Add(metric); }
        public ProxyState Proxy() { Reads++; return ProxyValue; }
        public void SetProxy(ProxyState value)
        {
            Writes++; ProxyValue = value;
            if (FailProxyOnce) { FailProxyOnce = false; throw new IOException("interrupted write"); }
        }
        public ProxyClient? FindProxy(ProxyClient client) => DetectedProxy;
        public CoreState? Core(ProxyClient client)
        {
            Reads++;
            if (CoreUnavailable) throw new IOException("closed proxy");
            return client.Kind == ProxyClient.Automatic && client.DetectedConfigPath == null ? null : CoreValue;
        }
        public void SetCore(ProxyClient client, CoreState value)
        {
            Writes++;
            CoreControllers.Add(client.Controller);
            CoreValue = value;
        }
        public int? ReachableProxyPort(ProxyClient client) => ProxyPort ?? client.HttpPort;
        public bool Connected(VpnClient client) { Reads++; return VpnValues.GetValueOrDefault(client.Id); }
        public void SwitchVpn(VpnClient client, bool connected)
        {
            Writes++;
            Switches.Add(client.Id);
            if (RequireTunOffForConnect && connected && CoreValue.Tun == true) throw new IOException("TUN intercepted VPN endpoint");
            VpnValues[client.Id] = connected;
        }
        public List<RouteInfo> Routes(string host) { Reads++; return RouteValues.Where(route => route.Host == host).ToList(); }
        public void AddRoute(RouteInfo route) { Writes++; if (!RouteValues.Contains(route)) RouteValues.Add(route); }
        public void RemoveRoute(RouteInfo route) { Writes++; if (FailRemove) throw new IOException("route busy"); RouteValues.Remove(route); }
        public string[] Resolve(string host, ProxyClient client) { Resolves++; return [host == "code.example.test" ? "203.0.113.1" : host]; }
        public int EffectiveInterface(string host) => RouteValues.Find(route => route.Host == host)?.Index ?? 11;
        public bool HasGlobalTunnel() => GlobalTunnel;
    }
}
