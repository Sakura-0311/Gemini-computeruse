using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Threading;

namespace GeminiMcpDesktop
{
    public enum LauncherMode
    {
        Idle, Starting, Connecting, Online, Reconnecting, Stopping, Faulted
    }

    public enum ControlActivity
    {
        Unavailable, Idle, Active, Pausing, Paused, Emergency
    }

    public sealed class RuntimeController : IDisposable
    {
        private const string StatusPrefix = "MCP_GUI\t";
        private const string ProjectName = "Gemini-Computer-Use-MCP-V2";
        private const int StopTimeoutMilliseconds = 15000;
        private static readonly Regex ControlTargetFormat = new Regex(@"\A[a-z0-9][a-z0-9._ -]{0,59}\.exe\z");
        private static readonly HashSet<string> Reasons = new HashSet<string>(StringComparer.Ordinal)
        {
            "missing-config", "port-busy", "start-failed", "backend-exited",
            "ssh-failed", "gateway-check", "already-running", "backend-timeout",
            "job-failed", "shutdown-timeout"
        };

        private sealed class Run
        {
            public readonly Process Process;
            public readonly object InputLock = new object();
            public readonly DateTimeOffset StartedUtc;
            public readonly TaskCompletionSource<object> Finished = new TaskCompletionSource<object>();
            public bool StopRequested;
            public bool ReportedStopped;
            public volatile bool ForcedStop;
            public int StopSignalSent;
            public string FailureReason;

            public Run(Process process, DateTimeOffset startedUtc)
            {
                Process = process;
                StartedUtc = startedUtc;
            }
        }

        private readonly Dispatcher dispatcher;
        private Run current;
        private bool disposed;

        public RuntimeController(Dispatcher dispatcher)
        {
            if (dispatcher == null)
                throw new ArgumentNullException("dispatcher");
            this.dispatcher = dispatcher;
            Root = FindRoot();
            Mode = CanStart ? LauncherMode.Idle : LauncherMode.Faulted;
            Reason = CanStart ? "" : "missing-config";
        }

        public string Root { get; private set; }
        public LauncherMode Mode { get; private set; }
        public bool LocalReady { get; private set; }
        public bool ObservingExternal { get; private set; }
        public ControlActivity Activity { get; private set; }
        public string ControlTarget { get; private set; }
        public string Reason { get; private set; }
        public event EventHandler Changed;

        public bool CanToggleControl
        {
            get
            {
                return LocalReady && !ObservingExternal && current != null && !current.StopRequested &&
                    (Activity == ControlActivity.Idle || Activity == ControlActivity.Active ||
                     Activity == ControlActivity.Paused);
            }
        }

        public bool CanStart
        {
            get
            {
                McpEndpointSettings endpoint;
                return Root != null && McpEndpoint.TryLoad(Root, out endpoint) &&
                    File.Exists(Path.Combine(Root, "start-public.py")) &&
                    File.Exists(Path.Combine(Root, "mcp-endpoint.json")) &&
                    File.Exists(Path.Combine(Root, ".venv", "Scripts", "python.exe")) &&
                    File.Exists(StatePath("gateway.json")) &&
                    File.Exists(StatePath("known_hosts")) &&
                    File.Exists(StatePath("id_ed25519"));
            }
        }

        public bool HasUrl
        {
            get
            {
                return Root != null && File.Exists(StatePath("gateway.json")) &&
                    File.Exists(StatePath("public-url.dpapi"));
            }
        }

        private static bool IsProject(string directory)
        {
            return Directory.Exists(directory) &&
                File.Exists(Path.Combine(directory, "start-public.py")) &&
                    File.Exists(Path.Combine(directory, "mcp-endpoint.json")) &&
                File.Exists(Path.Combine(directory, "src", "gemini_computer_use", "__main__.py"));
        }

        private static string FindRoot()
        {
            var documents = Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments);
            var defaultPath = Path.Combine(documents, "ChatGPT", ProjectName);
            if (documents.Length > 0 && IsProject(defaultPath))
                return defaultPath;

            var folder = new DirectoryInfo(AppDomain.CurrentDomain.BaseDirectory);
            for (int depth = 0; folder != null && depth < 5; depth++, folder = folder.Parent)
            {
                if (IsProject(folder.FullName))
                    return folder.FullName;
            }
            return null;
        }

        private string StatePath(string name)
        {
            return Path.Combine(Root, ".state", "ssh-v2", name);
        }

        public void Start()
        {
            dispatcher.VerifyAccess();
            if (disposed || current != null)
                return;
            if (Root == null)
                Root = FindRoot();
            if (!CanStart)
            {
                SetState(LauncherMode.Faulted, false, "missing-config");
                return;
            }

            var start = new ProcessStartInfo
            {
                FileName = Path.Combine(Root, ".venv", "Scripts", "python.exe"),
                Arguments = "-u \"start-public.py\" --gui",
                WorkingDirectory = Root,
                CreateNoWindow = true,
                UseShellExecute = false,
                RedirectStandardInput = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8
            };
            start.EnvironmentVariables["PYTHONUTF8"] = "1";

            var process = new Process();
            process.StartInfo = start;
            var startedUtc = DateTimeOffset.UtcNow;
            try
            {
                if (!process.Start())
                {
                    process.Dispose();
                    SetState(LauncherMode.Faulted, false, "start-failed");
                    return;
                }
            }
            catch (Win32Exception)
            {
                process.Dispose();
                SetState(LauncherMode.Faulted, false, "start-failed");
                return;
            }
            catch (InvalidOperationException)
            {
                process.Dispose();
                SetState(LauncherMode.Faulted, false, "start-failed");
                return;
            }

            // Drain diagnostics without surfacing raw child output in the desktop app.
            process.ErrorDataReceived += delegate { };
            process.BeginErrorReadLine();
            var run = new Run(process, startedUtc);
            current = run;
            SetState(LauncherMode.Starting, false, "");
            Task.Run(() => Observe(run));
        }

        private void Observe(Run run)
        {
            var process = run.Process;
            var exitCode = -1;
            try
            {
                string line;
                while ((line = process.StandardOutput.ReadLine()) != null)
                {
                    if (!line.StartsWith(StatusPrefix, StringComparison.Ordinal))
                        continue;
                    var fields = line.Split('\t');
                    if (fields.Length != 3)
                        continue;
                    var phase = fields[1];
                    var detail = phase == "control-activity" || phase == "control-target" || Reasons.Contains(fields[2])
                        ? fields[2] : "";
                    Post(() => AcceptStatus(run, phase, detail));
                }
                process.WaitForExit();
                exitCode = process.ExitCode;
            }
            catch (IOException)
            {
                RequestStop(run);
            }
            catch (InvalidOperationException)
            {
                RequestStop(run);
            }
            finally
            {
                var result = exitCode;
                if (!Post(() => AcceptExit(run, result)))
                {
                    process.Dispose();
                    run.Finished.TrySetResult(null);
                }
            }
        }

        private bool Post(Action action)
        {
            if (dispatcher.HasShutdownStarted || dispatcher.HasShutdownFinished)
                return false;
            dispatcher.BeginInvoke(DispatcherPriority.Normal, action);
            return true;
        }

        private void AcceptStatus(Run run, string phase, string reason)
        {
            if (current != run)
                return;
            if (phase == "error")
            {
                run.FailureReason = reason.Length == 0 ? "start-failed" : reason;
                return;
            }
            if (phase == "stopped")
            {
                run.ReportedStopped = true;
                return;
            }
            if (disposed || run.StopRequested)
                return;

            switch (phase)
            {
                case "control-activity":
                    switch (reason)
                    {
                        case "idle": SetActivity(ControlActivity.Idle); break;
                        case "active": SetActivity(ControlActivity.Active); break;
                        case "pausing": SetActivity(ControlActivity.Pausing); break;
                        case "paused": SetActivity(ControlActivity.Paused); break;
                        case "emergency": SetActivity(ControlActivity.Emergency); break;
                    }
                    break;
                case "control-target":
                    var target = (Activity == ControlActivity.Active || Activity == ControlActivity.Pausing) &&
                        ControlTargetFormat.IsMatch(reason) ? reason : "";
                    if (ControlTarget != target)
                    {
                        ControlTarget = target;
                        NotifyChanged();
                    }
                    break;
                case "starting":
                    SetState(LauncherMode.Starting, false, reason);
                    break;
                case "external":
                    ObservingExternal = true;
                    SetState(LauncherMode.Connecting, true, "");
                    break;
                case "local-ready":
                case "connecting":
                    SetState(LauncherMode.Connecting, true, reason);
                    break;
                case "online":
                    SetState(LauncherMode.Online, true, "");
                    break;
                case "reconnecting":
                    SetState(LauncherMode.Reconnecting, true, reason);
                    break;
                case "stopping":
                    SetState(LauncherMode.Stopping, LocalReady, "");
                    break;
            }
        }

        private void AcceptExit(Run run, int exitCode)
        {
            if (current == run)
            {
                current = null;
                ObservingExternal = false;
                Activity = ControlActivity.Unavailable;
                ControlTarget = "";
                if (!disposed)
                {
                    if (run.ForcedStop && !run.ReportedStopped)
                        SetState(LauncherMode.Faulted, false, "shutdown-timeout");
                    else if (run.FailureReason != null && !run.StopRequested)
                        SetState(LauncherMode.Faulted, false, run.FailureReason);
                    else if (run.StopRequested || (run.ReportedStopped && exitCode == 0))
                        SetState(LauncherMode.Idle, false, "");
                    else
                        SetState(LauncherMode.Faulted, false, "backend-exited");
                }
            }
            run.Process.Dispose();
            run.Finished.TrySetResult(null);
        }

        public Task StopAsync()
        {
            dispatcher.VerifyAccess();
            var run = current;
            if (run == null)
                return Task.FromResult<object>(null);
            if (!run.StopRequested)
            {
                run.StopRequested = true;
                SetState(LauncherMode.Stopping, LocalReady, "");
                Task.Run(() => RequestStop(run));
            }
            return run.Finished.Task;
        }

        public bool ToggleControl()
        {
            dispatcher.VerifyAccess();
            var run = current;
            if (!CanToggleControl || run == null)
                return false;
            try
            {
                lock (run.InputLock)
                {
                    var input = run.Process.StandardInput;
                    input.WriteLine(Activity == ControlActivity.Paused ? "RESUME" : "PAUSE");
                    input.Flush();
                }
                return true;
            }
            catch (IOException) { return false; }
            catch (InvalidOperationException) { return false; }
        }

        private static void RequestStop(Run run)
        {
            if (Interlocked.Exchange(ref run.StopSignalSent, 1) != 0)
                return;
            var process = run.Process;
            try
            {
                lock (run.InputLock)
                {
                    var input = process.StandardInput;
                    try
                    {
                        input.WriteLine("STOP");
                    }
                    finally
                    {
                        input.Close();
                    }
                }
            }
            catch (IOException)
            {
                // The process may have already closed its end of the lifecycle pipe.
            }
            catch (InvalidOperationException)
            {
                // A concurrent normal exit may have already disposed this process.
            }

            try
            {
                if (!process.WaitForExit(StopTimeoutMilliseconds))
                {
                    run.ForcedStop = true;
                    process.Kill();
                }
            }
            catch (InvalidOperationException)
            {
                // A concurrent normal exit may have already disposed this process.
            }
            catch (Win32Exception)
            {
                // The child may have exited just before the owned process was signalled.
            }
        }

        private void SetState(LauncherMode mode, bool localReady, string reason)
        {
            if (Mode == mode && LocalReady == localReady && Reason == reason)
                return;
            Mode = mode;
            LocalReady = localReady;
            Reason = reason;
            NotifyChanged();
        }

        private void SetActivity(ControlActivity activity)
        {
            if (Activity == activity)
                return;
            Activity = activity;
            if (activity != ControlActivity.Active && activity != ControlActivity.Pausing)
                ControlTarget = "";
            NotifyChanged();
        }

        private void NotifyChanged()
        {
            var changed = Changed;
            if (!disposed && changed != null)
                changed(this, EventArgs.Empty);
        }

        public string ReadConnectorStatus()
        {
            if (!LocalReady || current == null)
                return I18n.T("connector.start_hint");
            try
            {
                var path = Path.Combine(Root, ".state", "connector-status.json");
                var data = ReadLimitedFile(path, 4096, FileShare.ReadWrite | FileShare.Delete);
                var serializer = new JavaScriptSerializer { MaxJsonLength = 4096, RecursionLimit = 8 };
                var values = serializer.Deserialize<Dictionary<string, object>>(Encoding.UTF8.GetString(data));
                return FormatConnectorStatus(values, current.StartedUtc);
            }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
            catch (FormatException) { }
            catch (ArgumentException) { }
            catch (InvalidOperationException) { }
            return I18n.T("connector.none");
        }

        internal static string FormatConnectorStatus(Dictionary<string, object> values, DateTimeOffset startedUtc)
        {
            object schema, timestamp, stage, reason, http, toolOutcome;
            DateTimeOffset time;
            if (values == null || !values.TryGetValue("schema_version", out schema) || !Equals(schema, 1) ||
                !values.TryGetValue("time", out timestamp) ||
                !DateTimeOffset.TryParse(timestamp as string, CultureInfo.InvariantCulture, DateTimeStyles.None, out time) ||
                time < startedUtc || time > DateTimeOffset.UtcNow.AddMinutes(1) ||
                !values.TryGetValue("stage", out stage))
                return I18n.T("connector.none");

            values.TryGetValue("reason", out reason);
            string message;
            switch (stage as string)
            {
                case "waiting": return I18n.T("connector.waiting");
                case "ingress": message = I18n.T("connector.ingress"); break;
                case "mcp_response":
                    values.TryGetValue("tool_outcome", out toolOutcome);
                    switch (toolOutcome as string)
                    {
                        case "success": message = I18n.T("connector.tool_success"); break;
                        case "denied": message = I18n.T("connector.tool_denied"); break;
                        case "failed": message = I18n.T("connector.tool_failed"); break;
                        case "not_executed": message = I18n.T("connector.tool_not_executed"); break;
                        case "unknown": message = I18n.T("connector.tool_unknown"); break;
                        default: message = I18n.T("connector.tool_default"); break;
                    }
                    break;
                case "disconnected": message = I18n.T("connector.resp_disconnected"); break;
                case "failed": message = I18n.T("connector.resp_failed"); break;
                case "rejected":
                    switch (reason as string)
                    {
                        case "mcp_session_unavailable": message = I18n.T("connector.req_session_unavailable"); break;
                        case "origin":
                        case "host": message = I18n.T("connector.req_host"); break;
                        case "bearer": message = I18n.T("connector.req_bearer"); break;
                        case "path": message = I18n.T("connector.req_path"); break;
                        default: message = I18n.T("connector.req_default"); break;
                    }
                    break;
                default: return I18n.T("connector.none");
            }
            var status = values.TryGetValue("http_status", out http) && http is int &&
                (int)http >= 100 && (int)http <= 599 ? " · HTTP " + ((int)http).ToString(CultureInfo.InvariantCulture) : "";
            return time.ToLocalTime().ToString("HH:mm:ss", CultureInfo.InvariantCulture) + " · " + message + status;
        }

        public string ReadPublicUrl()
        {
            if (!HasUrl)
                throw new InvalidOperationException(I18n.T("address.url_unconfigured"));
            try
            {
                var origin = ReadOrigin();
                var encrypted = ReadLimitedFile(StatePath("public-url.dpapi"), 8192);
                var payload = ProtectedData.Unprotect(encrypted, null, DataProtectionScope.CurrentUser);
                try
                {
                    if (payload.Length > 2048 ||
                        Array.Exists(payload, octet => octet <= 32 || octet >= 127))
                        throw new FormatException();
                    var value = Encoding.ASCII.GetString(payload);
                    McpEndpointSettings endpoint;
                    if (!McpEndpoint.TryLoad(Root, out endpoint))
                        throw new FormatException();
                    Uri parsed;
                    if (!value.StartsWith(origin + "/", StringComparison.Ordinal) ||
                        value.IndexOfAny(new[] { '\\', '#', '?' }) >= 0 ||
                        !Uri.TryCreate(value, UriKind.Absolute, out parsed) ||
                        parsed.UserInfo.Length != 0 || parsed.AbsolutePath.Length <= 1 ||
                        !parsed.AbsolutePath.EndsWith(endpoint.Path, StringComparison.Ordinal))
                        throw new FormatException();
                    return value;
                }
                finally
                {
                    Array.Clear(payload, 0, payload.Length);
                }
            }
            catch (CryptographicException)
            {
                throw new InvalidOperationException(I18n.T("address.url_decrypt_user"));
            }
            catch (UnauthorizedAccessException)
            {
                throw new InvalidOperationException(I18n.T("address.url_unreadable_user"));
            }
            catch (IOException)
            {
                throw new InvalidOperationException(I18n.T("address.url_unreadable_retry"));
            }
            catch (FormatException)
            {
                throw new InvalidOperationException(I18n.T("address.url_invalid"));
            }
            catch (ArgumentException)
            {
                throw new InvalidOperationException(I18n.T("address.url_invalid"));
            }
            catch (InvalidOperationException)
            {
                throw new InvalidOperationException(I18n.T("address.url_invalid"));
            }
        }

        private string ReadOrigin()
        {
            var file = ReadLimitedFile(StatePath("gateway.json"), 16384);
            var json = Encoding.UTF8.GetString(file).TrimStart('\uFEFF');
            var parser = new JavaScriptSerializer { MaxJsonLength = 16384, RecursionLimit = 12 };
            var values = parser.Deserialize<Dictionary<string, object>>(json);
            object value;
            if (values == null || !values.TryGetValue("origin", out value))
                throw new FormatException();
            var origin = value as string;
            Uri parsed;
            if (String.IsNullOrEmpty(origin) ||
                !origin.StartsWith("https://", StringComparison.Ordinal) ||
                origin.IndexOfAny(new[] { '\\', '#', '?' }) >= 0 ||
                Array.Exists(origin.ToCharArray(), character => character <= 32 || character >= 127) ||
                !Uri.TryCreate(origin, UriKind.Absolute, out parsed) ||
                parsed.UserInfo.Length != 0 || parsed.AbsolutePath != "/")
                throw new FormatException();
            var exactOrigin = origin.TrimEnd('/');
            if (exactOrigin.Length == 0 || exactOrigin.IndexOf('/', "https://".Length) >= 0)
                throw new FormatException();
            return exactOrigin;
        }

        private static byte[] ReadLimitedFile(string path, int limit, FileShare sharing = FileShare.Read)
        {
            using (var stream = new FileStream(path, FileMode.Open, FileAccess.Read, sharing))
            {
                if (stream.Length <= 0 || stream.Length > limit)
                    throw new FormatException();
                var data = new byte[(int)stream.Length];
                var offset = 0;
                while (offset < data.Length)
                {
                    var count = stream.Read(data, offset, data.Length - offset);
                    if (count == 0)
                        throw new EndOfStreamException();
                    offset += count;
                }
                return data;
            }
        }

        public void CopyPublicUrl()
        {
            dispatcher.VerifyAccess();
            var value = ReadPublicUrl();
            try
            {
                using (var privacyMarker = new MemoryStream(new byte[] { 1 }))
                {
                    var data = new DataObject();
                    data.SetData(DataFormats.UnicodeText, value, false);
                    data.SetData("ExcludeClipboardContentFromMonitorProcessing", privacyMarker, false);
                    Clipboard.SetDataObject(data, true);
                }
            }
            catch (ExternalException)
            {
                throw new InvalidOperationException(I18n.T("address.clipboard_busy"));
            }
        }

        public void Dispose()
        {
            dispatcher.VerifyAccess();
            if (disposed)
                return;
            disposed = true;
            if (current != null && !current.StopRequested)
                StopAsync();
        }
    }
}
