using System;
using System.Collections.Generic;
using System.IO;
using System.Web.Script.Serialization;

namespace GeminiMcpDesktop
{
    internal sealed class McpEndpointSettings
    {
        internal string BindHost { get; private set; }
        internal int BindPort { get; private set; }
        internal string TunnelHost { get; private set; }
        internal int TunnelPort { get; private set; }
        internal string Path { get; private set; }

        internal McpEndpointSettings(string bindHost, int bindPort, string tunnelHost, int tunnelPort, string path)
        {
            BindHost = bindHost;
            BindPort = bindPort;
            TunnelHost = tunnelHost;
            TunnelPort = tunnelPort;
            Path = path;
        }
    }

    internal static class McpEndpoint
    {
        internal static bool TryLoad(string root, out McpEndpointSettings endpoint)
        {
            endpoint = null;
            if (String.IsNullOrEmpty(root))
                return false;

            try
            {
                var file = Path.Combine(root, "mcp-endpoint.json");
                var info = new FileInfo(file);
                if (!info.Exists || info.Length <= 0 || info.Length > 4096)
                    return false;
                var serializer = new JavaScriptSerializer { MaxJsonLength = 4096, RecursionLimit = 4 };
                var values = serializer.Deserialize<Dictionary<string, object>>(File.ReadAllText(file).TrimStart('\uFEFF'));
                object bindHostValue, bindPortValue, tunnelHostValue, tunnelPortValue, pathValue;
                if (values == null || !values.TryGetValue("bind_host", out bindHostValue) ||
                    !values.TryGetValue("bind_port", out bindPortValue) ||
                    !values.TryGetValue("tunnel_host", out tunnelHostValue) ||
                    !values.TryGetValue("tunnel_port", out tunnelPortValue) ||
                    !values.TryGetValue("path", out pathValue))
                    return false;

                var bindHost = bindHostValue as string;
                var tunnelHost = tunnelHostValue as string;
                var endpointPath = pathValue as string;
                if (bindHost != "127.0.0.1" || tunnelHost != "127.0.0.1" || endpointPath != "/mcp")
                    return false;
                var bindPort = Convert.ToInt32(bindPortValue);
                var tunnelPort = Convert.ToInt32(tunnelPortValue);
                if (bindPort < 1 || bindPort > 65535 || tunnelPort < 1 || tunnelPort > 65535 || bindPort == tunnelPort)
                    return false;
                endpoint = new McpEndpointSettings(bindHost, bindPort, tunnelHost, tunnelPort, endpointPath);
                return true;
            }
            catch (Exception)
            {
                return false;
            }
        }
    }
}
