using System.Text.Json;

namespace Luoshu;

internal static class Program
{
    static int Main() => SelfTest.Run(output: null, live: false);

    internal static void WriteOutput(string? _, object report) =>
        Console.WriteLine(JsonSerializer.Serialize(report, JsonData.Options));
}
