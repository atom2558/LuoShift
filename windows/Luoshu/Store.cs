using System.Diagnostics;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

namespace Luoshu;

public sealed class Store
{
    public string DirectoryPath { get; }
    private readonly bool protectedData;
    public Store(string? directory = null)
    {
        DirectoryPath = Path.GetFullPath(directory ?? RecoverySecurity.DefaultDirectory());
        string protectedRoot = Path.GetFullPath(RecoverySecurity.BaseDirectory);
        protectedData = DirectoryPath.StartsWith(protectedRoot + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase);
        if (protectedData)
        {
            RecoverySecurity.EnsureDirectory(protectedRoot);
            var missing = new Stack<string>();
            for (var path = new DirectoryInfo(DirectoryPath); path != null && path.FullName.Length > protectedRoot.Length; path = path.Parent)
                missing.Push(path.FullName);
            foreach (string path in missing) RecoverySecurity.EnsureDirectory(path);
        }
        else Directory.CreateDirectory(DirectoryPath);
    }
    public string PathFor(string name) => Path.Combine(DirectoryPath, name);
    public T? Read<T>(string name)
    {
        var path = PathFor(name);
        if (!File.Exists(path)) return default;
        try
        {
            T? value = JsonSerializer.Deserialize<T>(File.ReadAllText(path), JsonData.Options);
            if (value is null) throw new JsonException(Translate("缺少配置内容。"));
            return value;
        }
        catch (Exception error) when (error is JsonException or IOException)
        { throw new InvalidOperationException(name + Translate("需要修复，原始文件已保留。"), error); }
    }
    public void Write<T>(string name, T value)
    {
        string target = PathFor(name), temporary = target + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            using (var stream = new FileStream(temporary, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            {
                JsonSerializer.Serialize(stream, value, JsonData.Options);
                stream.Flush(true);
            }
            File.Move(temporary, target, true);
        }
        finally { if (File.Exists(temporary)) File.Delete(temporary); }
    }
    public Configuration LoadConfiguration() => Read<Configuration>("config.json") ?? new Configuration();
    public void SaveConfiguration(Configuration value)
    {
        value.Validate();
        if (File.Exists(PathFor("config.json")))
        {
            try { Read<Configuration>("config.json")?.Validate(); }
            catch { File.Copy(PathFor("config.json"), PathFor("config-damaged-" + DateTime.UtcNow.Ticks + ".json")); }
        }
        Write("config.json", value);
    }
    public IDisposable Lock()
    {
        var key = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(DirectoryPath.ToUpperInvariant())));
        var mutex = new Mutex(false, @"Local\Luoshu.Operation." + key);
        bool acquired;
        try { acquired = mutex.WaitOne(TimeSpan.FromSeconds(1)); }
        catch (AbandonedMutexException) { acquired = true; }
        if (!acquired) { mutex.Dispose(); throw new InvalidOperationException(Translate("另一项络枢操作仍在执行，请等其完成后重试。")); }
        return new MutexLease(mutex);
    }
    private sealed class MutexLease(Mutex mutex) : IDisposable
    {
        public void Dispose() { mutex.ReleaseMutex(); mutex.Dispose(); }
    }
    public void SaveBaseline(Configuration configuration, Snapshot snapshot)
    {
        if (File.Exists(PathFor("baseline.json"))) { Baseline(); return; }
        var value = new BaselineData { Configuration = JsonData.Clone(configuration), Before = JsonData.Clone(snapshot) };
        string json = JsonSerializer.Serialize(value, JsonData.Options);
        Write("baseline.json", new BaselineEnvelope(json, Hash(json)));
    }
    public BaselineData? Baseline()
    {
        var envelope = Read<BaselineEnvelope>("baseline.json");
        if (envelope is null) return null;
        if (string.IsNullOrWhiteSpace(envelope.Payload) || envelope.Hash != Hash(envelope.Payload)) throw new InvalidOperationException(Translate("持久基线校验失败，恢复资料已保留。"));
        try
        {
            var value = JsonSerializer.Deserialize<BaselineData>(envelope.Payload, JsonData.Options);
            if (value is not { Schema: 1, Configuration: not null, Before: not null }) throw new JsonException();
            return value;
        }
        catch (JsonException error)
        { throw new InvalidOperationException(Translate("持久基线内容需要核对，恢复资料已保留。"), error); }
    }
    public void Receipt(string action, bool success, IEnumerable<string> details)
    {
        if (!protectedData)
        {
            // Self-tests and isolated profiles must not write to the live user's log.
            Write("receipt-" + Guid.NewGuid().ToString("N") + ".json", new { action, success, at = DateTimeOffset.Now, details });
            return;
        }
        RecoverySecurity.EnsureDirectory(RecoverySecurity.BaseDirectory);
        var logs = Path.Combine(RecoverySecurity.BaseDirectory, "Logs");
        RecoverySecurity.EnsureDirectory(logs);
        var path = Path.Combine(logs, System.Security.Principal.WindowsIdentity.GetCurrent().User!.Value);
        RecoverySecurity.EnsureDirectory(path);
        File.WriteAllText(Path.Combine(path, DateTime.UtcNow.ToString("yyyyMMdd-HHmmss-fffffff") + ".json"),
            JsonSerializer.Serialize(new { action, success, at = DateTimeOffset.Now, details }, JsonData.Options));
    }
    private static string Hash(string value) => Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(value)));
    private sealed record BaselineEnvelope(string Payload, string Hash);
}

public sealed class BaselineData
{
    public int Schema { get; set; } = 1;
    public DateTimeOffset CapturedAt { get; set; } = DateTimeOffset.Now;
    public Configuration Configuration { get; set; } = new();
    public Snapshot Before { get; set; } = new();
}

public interface IRecoveryGuard
{
    void Start(Session session);
    void Clean(Session session);
}

public sealed class RecoveryGuard(Store store) : IRecoveryGuard
{
    private string TaskName(Session session) => "Luoshu-Recovery-" + session.Id;
    public void Start(Session session)
    {
        RecoverySecurity.RequireTrusted(store);
        string directory = store.PathFor("recovery-" + session.Id);
        RecoverySecurity.EnsureDirectory(directory);
        foreach (string source in Directory.EnumerateFiles(AppContext.BaseDirectory, "*", SearchOption.AllDirectories))
        {
            string relative = Path.GetRelativePath(AppContext.BaseDirectory, source);
            if (Path.GetFileName(source).StartsWith("unins", StringComparison.OrdinalIgnoreCase)) continue;
            if ((File.GetAttributes(source) & FileAttributes.ReparsePoint) != 0)
                throw new InvalidOperationException(Translate("恢复组件源文件包含重定向链接。"));
            string target = Path.Combine(directory, relative);
            RecoverySecurity.EnsureDirectory(Path.GetDirectoryName(target)!);
            if (File.Exists(target))
            {
                using var sourceStream = File.OpenRead(source);
                using var targetStream = File.OpenRead(target);
                if (SHA256.HashData(sourceStream).SequenceEqual(SHA256.HashData(targetStream))) continue;
            }
            string temporary = target + "." + Guid.NewGuid().ToString("N") + ".tmp";
            try
            {
                using (var input = File.OpenRead(source))
                using (var output = new FileStream(temporary, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                { input.CopyTo(output); output.Flush(true); }
                File.Move(temporary, target, true);
            }
            finally { if (File.Exists(temporary)) File.Delete(temporary); }
        }
        string copy = Path.Combine(directory, "LuoshuRecovery.exe");
        if (!File.Exists(copy)) throw new InvalidOperationException(Translate("原生恢复入口缺失，请重新安装完整程序。"));
        WindowsNetwork.PowerShell<bool>(
            "$sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value; " +
            "$service=New-Object -ComObject Schedule.Service; $service.Connect(); " +
            "$task=$service.NewTask(0); $task.Principal.UserId=$sid; $task.Principal.LogonType=3; $task.Principal.RunLevel=1; " +
            "$task.Settings.DisallowStartIfOnBatteries=$false; $task.Settings.StopIfGoingOnBatteries=$false; " +
            "$task.Settings.StartWhenAvailable=$true; $task.Settings.ExecutionTimeLimit='PT0S'; " +
            "$trigger=$task.Triggers.Create(9); $trigger.UserId=$sid; $trigger.Enabled=$true; " +
            "$action=$task.Actions.Create(0); $action.Path=$p.Executable; $action.Arguments=$p.Arguments; " +
            "$service.GetFolder('\\').RegisterTaskDefinition($p.Name,$task,22,$sid,$null,3," +
            "'D:P(A;;GA;;;BA)(A;;GA;;;SY)(A;;GR;;;OW)') | Out-Null; 'true'",
            new { Executable = copy, Arguments = "--guard " + session.Id + " --data-dir \"" + store.DirectoryPath + "\"", Name = TaskName(session) });
        string marker = store.PathFor("guard-" + session.Id + ".ready");
        if (File.Exists(marker))
        {
            try
            {
                var identity = JsonSerializer.Deserialize<GuardIdentity>(File.ReadAllText(marker), JsonData.Options);
                if (identity != null && ProcessIdentity.Alive(identity.Pid, identity.Started)) return;
            }
            catch (Exception error) when (error is JsonException or IOException) { }
            File.Delete(marker);
        }
        var start = new ProcessStartInfo(copy) { UseShellExecute = false, CreateNoWindow = true };
        foreach (var argument in new[] { "--guard", session.Id, "--data-dir", store.DirectoryPath }) start.ArgumentList.Add(argument);
        Process.Start(start)?.Dispose();
        for (int attempt = 0; attempt < 60; attempt++)
        {
            if (File.Exists(marker)) return;
            Thread.Sleep(100);
        }
        throw new InvalidOperationException(Translate("恢复守护尚未启动，网络修改已暂停。"));
    }
    public void Clean(Session session)
    {
        WindowsNetwork.PowerShell<bool>(
            "Get-ScheduledTask -TaskName $p.Name -ErrorAction SilentlyContinue | Unregister-ScheduledTask -Confirm:$false; 'true'",
            new { Name = TaskName(session) });
        string marker = store.PathFor("guard-" + session.Id + ".ready");
        if (File.Exists(marker)) File.Delete(marker);
    }
    public static int Run(Store store, string id)
    {
        if (!Guid.TryParseExact(id, "N", out _)) return 2;
        RecoverySecurity.RequireTrusted(store);
        using var singleton = new Mutex(true, @"Local\Luoshu.Guard." + id, out bool created);
        if (!created) return 0;
        using var process = Process.GetCurrentProcess();
        store.Write("guard-" + id + ".ready", new GuardIdentity(process.Id, process.StartTime.ToUniversalTime().Ticks));
        while (true)
        {
            try
            {
                var session = store.Read<Session>("session.json");
                if (session == null || session.Id != id) return 0;
                if (session.Status == "restored") { new RecoveryGuard(store).Clean(session); return 0; }
                if (!ProcessIdentity.Alive(session.OwnerPid, session.OwnerStarted))
                {
                    var coordinator = new Coordinator(store, new WindowsNetwork(), new RecoveryGuard(store));
                    coordinator.RestoreSession(automatic: true);
                    return 0;
                }
            }
            catch (Exception error)
            {
                store.Receipt("automatic-recovery", false, [error.Message]);
                return 1;
            }
            Thread.Sleep(1500);
        }
    }
    private sealed record GuardIdentity(int Pid, long Started);
}

public static class ProcessIdentity
{
    public static bool Alive(int pid, long started)
    {
        try { using var process = Process.GetProcessById(pid); return !process.HasExited && process.StartTime.ToUniversalTime().Ticks == started; }
        catch (ArgumentException) { return false; }
        catch (InvalidOperationException) { return false; }
        catch (System.ComponentModel.Win32Exception) { return true; }
    }
}
