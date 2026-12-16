using System.Net;
using YamlDotNet.Core;
using YamlDotNet.Core.Events;

namespace Luoshu;

internal static class ProxyDiscovery
{
    internal static IEnumerable<string> Sources(ProxyClient client, string appData, string profile)
    {
        if (!string.IsNullOrWhiteSpace(client.ConfigPath)) return [client.ConfigPath];
        return
        [
            Path.Combine(appData, @"com.follow\clash\config.yaml"),
            Path.Combine(appData, @"com.follow\flclash\config.yaml"),
            Path.Combine(appData, @"io.github.clash-verge-rev.clash-verge-rev\clash-verge.yaml"),
            Path.Combine(profile, @".config\mihomo\config.yaml"),
            Path.Combine(profile, @".config\clash\config.yaml")
        ];
    }

    internal static (Uri Controller, string Token)? Read(string path)
    {
        try
        {
            string? root = Path.GetPathRoot(path);
            if (root?.Length != 3 || root[1] != ':' || !Path.IsPathFullyQualified(path) ||
                new DriveInfo(root).DriveType == DriveType.Network) return null;
            using var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete);
            if (stream.Length > 8 * 1024 * 1024) return null;
            using var reader = new StreamReader(stream);
            return Parse(reader);
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or ArgumentException or YamlException)
        { return null; }
    }

    private static (Uri Controller, string Token)? Parse(TextReader reader)
    {
        var parser = new Parser(reader);
        parser.Consume<StreamStart>();
        if (!parser.TryConsume<DocumentStart>(out _) || !parser.TryConsume<MappingStart>(out _)) return null;
        var fields = new Dictionary<string, string>();
        while (!parser.Accept<MappingEnd>(out _))
        {
            if (parser.TryConsume<Scalar>(out var key))
            {
                if (key.Value is "external-controller" or "secret")
                {
                    if (!parser.TryConsume<Scalar>(out var value) || !fields.TryAdd(key.Value, value.Value)) return null;
                    if (value.Style == ScalarStyle.Plain && value.Value is "~" or "null" or "Null" or "NULL")
                        fields[key.Value] = "";
                    continue;
                }
            }
            else parser.SkipThisAndNestedEvents();
            parser.SkipThisAndNestedEvents();
        }
        parser.Consume<MappingEnd>();
        parser.Consume<DocumentEnd>();
        if (!parser.TryConsume<StreamEnd>(out _)) return null;
        string address = fields.GetValueOrDefault("external-controller", "");
        if (!Uri.TryCreate("http://" + address, UriKind.Absolute, out var endpoint) ||
            endpoint.UserInfo.Length > 0 || endpoint.AbsolutePath != "/" || endpoint.Query.Length > 0 ||
            endpoint.Fragment.Length > 0 || !address.EndsWith(":" + endpoint.Port, StringComparison.Ordinal) ||
            endpoint.Port == 0) return null;
        string host = endpoint.IdnHost;
        if (host == "0.0.0.0") host = "127.0.0.1";
        if (host == "::") host = "::1";
        if (host != "localhost" && (!IPAddress.TryParse(host, out var ip) || !IPAddress.IsLoopback(ip))) return null;
        return (new UriBuilder("http", host, endpoint.Port).Uri, fields.GetValueOrDefault("secret", ""));
    }
}
