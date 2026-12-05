using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Security;
using System.Text;
using System.Web.Script.Serialization;

namespace GeminiMcpDesktop
{
    internal sealed class ApprovalScopeSettingsStore
    {
        internal static readonly KeyValuePair<string, string>[] Scopes =
        {
            Pair("window_grants", "窗口控制"),
            Pair("app_launch", "启动应用"),
            Pair("clipboard_read", "读取剪贴板"),
            Pair("clipboard_write", "写入剪贴板"),
            Pair("destructive_delete", "删除数据"),
            Pair("sensitive_actions", "发送、支付、上传等敏感操作"),
            Pair("browser", "浏览器"),
            Pair("shell", "Shell 命令"),
            Pair("filesystem", "文件操作"),
        };

        private readonly string root;

        internal ApprovalScopeSettingsStore(string root)
        {
            this.root = root;
        }

        private static KeyValuePair<string, string> Pair(string key, string label)
        {
            return new KeyValuePair<string, string>(key, label);
        }

        internal Dictionary<string, object> Read()
        {
            return Run(null);
        }

        internal Dictionary<string, object> Save(bool scopeOnly, Dictionary<string, bool> scopes)
        {
            return Run(new { approval_mode = scopeOnly ? "scope_only" : "interactive", approval_scopes = scopes });
        }

        private Dictionary<string, object> Run(object selection)
        {
            var script = Path.Combine(root, "desktop", "approval_settings.py");
            var start = new ProcessStartInfo
            {
                FileName = Path.Combine(root, ".venv", "Scripts", "python.exe"),
                Arguments = "-I -B -X utf8 \"" + script + "\" " + (selection == null ? "read" : "write"),
                WorkingDirectory = root,
                CreateNoWindow = true,
                UseShellExecute = false,
                RedirectStandardInput = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8,
            };
            var serializer = new JavaScriptSerializer { MaxJsonLength = 4096, RecursionLimit = 5 };
            using (var process = Process.Start(start))
            {
                if (process == null)
                    throw new InvalidDataException();
                var output = process.StandardOutput.ReadToEndAsync();
                process.BeginErrorReadLine();
                using (var input = process.StandardInput)
                {
                    if (selection != null)
                    {
                        var payload = Encoding.UTF8.GetBytes(serializer.Serialize(selection));
                        input.BaseStream.Write(payload, 0, payload.Length);
                    }
                }
                if (!process.WaitForExit(5000))
                {
                    try { process.Kill(); }
                    catch (InvalidOperationException) { }
                    throw new InvalidDataException();
                }
                if (process.ExitCode != 0)
                    throw new InvalidDataException();
                return serializer.Deserialize<Dictionary<string, object>>(output.GetAwaiter().GetResult());
            }
        }

        internal static bool IsSettingsError(Exception error)
        {
            return error is IOException || error is InvalidDataException || error is Win32Exception ||
                error is UnauthorizedAccessException || error is SecurityException ||
                error is InvalidOperationException || error is ArgumentException;
        }
    }
}
