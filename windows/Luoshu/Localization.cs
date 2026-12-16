global using static Luoshu.Localization;
using System.Globalization;
using System.Text.Json;

namespace Luoshu;

// The persisted configuration contains stable legacy action names. Only labels are localized.
// Keys are the original simplified Chinese UI text. Each resource row is [zh-Hant, en, ja].
internal static class Localization
{
    internal const string Preference = "language.json";
    internal const string SystemLanguage = "system";
    private static readonly string[] Tags = ["zh-Hans", "zh-Hant", "en", "ja"];
    private static readonly Lazy<Dictionary<string, string[]>> Resources = new(() =>
    {
        using var stream = typeof(Localization).Assembly.GetManifestResourceStream("Luoshu.Translations.json")
            ?? throw new InvalidOperationException("Missing LuoShift language resources.");
        return JsonSerializer.Deserialize<Dictionary<string, string[]>>(stream)!;
    });

    private static volatile int current;
    internal static string Language => Tags[current];
    internal static string PreferenceTag { get; private set; } = "zh-Hans";
    internal static string ListSeparator => Language == "en" ? ", " : "、";
    internal static string Resolve(string culture)
    {
        string[] pieces = culture.Replace('_', '-').ToLowerInvariant().Split('-');
        return pieces[0] switch
        {
            "ja" => "ja",
            "zh" when pieces.Contains("hans") => "zh-Hans",
            "zh" when pieces.Any(p => p is "hant" or "tw" or "hk" or "mo" or "cht") => "zh-Hant",
            "zh" => "zh-Hans",
            _ => "en"
        };
    }

    internal static void Load(Store store)
    {
        string? saved;
        try { saved = store.Read<string>(Preference); }
        catch (Exception error) when (error is InvalidOperationException or UnauthorizedAccessException or IOException)
        {
            // A damaged display preference must not block recovery or modify any network data.
            saved = null;
        }
        SelectLanguage(saved != null && Tags.Contains(saved) ? saved : SystemLanguage);
    }

    internal static void SaveLanguage(Store store, string tag)
    {
        if (tag != SystemLanguage && !Tags.Contains(tag)) throw new ArgumentOutOfRangeException(nameof(tag));
        store.Write(Preference, tag);
        SelectLanguage(tag);
    }

    internal static void SelectLanguage(string tag)
    {
        int index = Array.IndexOf(Tags, tag == SystemLanguage ? Resolve(CultureInfo.CurrentUICulture.Name) : tag);
        if (index < 0) throw new ArgumentOutOfRangeException(nameof(tag));
        PreferenceTag = tag;
        current = index;
    }

    internal static string Translate(string key)
    {
        int index = current;
        if (index == 0 || !Resources.Value.TryGetValue(key, out var row) || row.Length < index) return key;
        return row[index - 1];
    }

    internal static string FormatText(string key, params object?[] values) =>
        string.Format(CultureInfo.InvariantCulture, Translate(key), values);

    internal static string ActionLabel(string value) => value switch
    {
        "SecGateAccess / 安恒" => Translate("外部客户端（旧配置）"),
        "关闭" => Translate("停用"),
        "rule" => Translate("规则"),
        "global" => Translate("全局"),
        "direct" => Translate("直连"),
        _ => Translate(value)
    };

    internal static bool ValidResources()
    {
        foreach (var (key, row) in Resources.Value)
        {
            if (row.Length != Tags.Length - 1 || row.Any(string.IsNullOrWhiteSpace)) return false;
            var format = System.Text.CompositeFormat.Parse(key);
            if (row.Any(text => System.Text.CompositeFormat.Parse(text).MinimumArgumentCount != format.MinimumArgumentCount))
                return false;
        }
        return Resources.Value.Count > 0;
    }
}
