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
        internal static KeyValuePair<string, string>[] Scopes
        {
            get
            {
                return new KeyValuePair<string, string>[]
                {
                    Pair("window_grants", I18n.T("scope.window_grants")),
                    Pair("app_launch", I18n.T("scope.app_launch")),
                    Pair("clipboard_read", I18n.T("scope.clipboard_read")),
                    Pair("clipboard_write", I18n.T("scope.clipboard_write")),
                    Pair("destructive_delete", I18n.T("scope.destructive_delete")),
                    Pair("sensitive_actions", I18n.T("scope.sensitive_actions")),
                    Pair("browser", I18n.T("scope.browser")),
                    Pair("shell", I18n.T("scope.shell")),
                    Pair("filesystem", I18n.T("scope.filesystem")),
                };
            }
        }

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
