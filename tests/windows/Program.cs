using System.Text.Json;

namespace Luoshu;

internal static class Program
{
    private record ProbeCase(string Url, string Expected, string? Wired, string? Requested);

    private record RecoveryCase(bool Automatic, bool Original, bool Current, bool Change);

    static int Main()
    {
        using var data = typeof(Program).Assembly.GetManifestResourceStream("LuoShift.ProbeCases")!;
        var cases = JsonSerializer.Deserialize<ProbeCase[]>(data, JsonData.Options)!;
        foreach (var item in cases)
        {
            var target = new CheckTarget { Url = item.Url, Dependency = item.Requested ?? "auto" };
            var scene = new Scene();
            if (item.Wired != null) scene.Routes.Add(new RouteTarget { Host = item.Wired, Exit = "wired" });
            Uri uri;
            try { uri = target.GetUri(); }
            catch (InvalidOperationException) when (item.Expected == "invalid") { continue; }
            if (Probes.Dependency(scene, target, uri) != item.Expected)
                throw new InvalidDataException("Unexpected dependency for " + item.Url);
        }
        Console.Error.WriteLine($"Shared probe fixtures passed: {cases.Length}");
        using var states = typeof(Program).Assembly.GetManifestResourceStream("LuoShift.RecoveryCases")!;
        var decisions = JsonSerializer.Deserialize<RecoveryCase[]>(states, JsonData.Options)!;
        foreach (var row in decisions)
            if (SharedCore.ShouldRestoreVpn(row.Automatic, row.Original, row.Current) != row.Change)
                throw new InvalidDataException("Unexpected VPN recovery decision " + row);
        Console.Error.WriteLine($"Shared recovery fixtures passed: {decisions.Length}");
        return SelfTest.Run(output: null, live: false);
    }

    internal static void WriteOutput(string? _, object report) =>
        Console.WriteLine(JsonSerializer.Serialize(report, JsonData.Options));
}
