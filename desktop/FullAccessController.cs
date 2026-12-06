using System;
using System.Diagnostics;
using System.IO;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Threading;

namespace GeminiMcpDesktop
{
    public enum FullAccessMode
    {
        Idle, Launching, Running, Stopping, Faulted
    }

    /// <summary>
    /// Starts the backend's own full-access entry point in a visible Windows Console Host
    /// window so every gate the backend enforces stays in force: interactive TTY, unelevated
    /// operator, visible console window, local confirmation, credential dialog and hotkey.
    /// The console never bypasses or reimplements those gates.
    /// </summary>
    internal sealed class FullAccessController : IDisposable
    {
        private const int StopTimeoutMilliseconds = 12000;
        private const int ProbeTimeoutMilliseconds = 350;

        private readonly Dispatcher dispatcher;
        private readonly string root;
        private readonly McpEndpointSettings endpoint;
        private readonly DispatcherTimer poll;
        private readonly object tunnelSync = new object();
        private Process current;
        private Process tunnelSupervisor;
        private bool disposed;
        private bool stopRequested;
        private bool everListened;
        private bool exitCleanupPending;
        private bool tunnelSupervisorAttempted;

        internal FullAccessController(Dispatcher dispatcher, string root)
        {
            this.dispatcher = dispatcher;
            this.root = root;
            McpEndpointSettings loadedEndpoint;
            endpoint = McpEndpoint.TryLoad(root, out loadedEndpoint) ? loadedEndpoint : null;
            poll = new DispatcherTimer(DispatcherPriority.Background) { Interval = TimeSpan.FromMilliseconds(900) };
            poll.Tick += Sample;
        }

        internal FullAccessMode Mode { get; private set; }
        internal string Reason { get; private set; }
        internal bool IsElevated { get; private set; }
        internal event EventHandler Changed;

        internal bool CanStart
        {
            get
            {
                McpEndpointSettings loadedEndpoint;
                return endpoint != null && root != null && McpEndpoint.TryLoad(root, out loadedEndpoint) &&
                    File.Exists(Path.Combine(root, ".venv", "Scripts", "python.exe")) &&
                    File.Exists(Path.Combine(root, "src", "gemini_computer_use", "__main__.py")) &&
                    File.Exists(ShimPath);
            }
        }

        internal int Port { get { return endpoint == null ? 0 : endpoint.BindPort; } }
        internal int TunnelPort { get { return endpoint == null ? 0 : endpoint.TunnelPort; } }
        internal string LocalAddress
        {
            get { return endpoint == null ? I18n.T("state.unconfigured") : endpoint.BindHost + ":" + Port.ToString(System.Globalization.CultureInfo.InvariantCulture); }
        }
        internal string TunnelDisplay
        {
            get { return endpoint == null ? I18n.T("state.unconfigured") : I18n.F("tile.tunnel_ssh_fmt", TunnelPort.ToString(System.Globalization.CultureInfo.InvariantCulture)); }
        }

        private static string ShimPath
        {
            get
            {
                var code = System.Reflection.Assembly.GetEntryAssembly();
                return code == null ? null : code.Location;
            }
        }

        internal bool IsRunning
        {
            get { return Mode == FullAccessMode.Launching || Mode == FullAccessMode.Running || Mode == FullAccessMode.Stopping; }
        }

        internal bool IsPortListening
        {
            get { return PortInUse(); }
        }

        private static bool Elevated()
        {
            try
            {
                using (var identity = WindowsIdentity.GetCurrent())
                    return new WindowsPrincipal(identity).IsInRole(WindowsBuiltInRole.Administrator);
            }
            catch (Exception)
            {
                return false;
            }
        }

        internal void Start()
        {
            dispatcher.VerifyAccess();
            if (disposed || current != null)
                return;

            if (!CanStart)
            {
                SetState(FullAccessMode.Faulted, "missing-config");
                return;
            }
            IsElevated = Elevated();
            if (IsElevated)
            {
                SetState(FullAccessMode.Faulted, "elevated");
                return;
            }
            if (PortInUse())
            {
                SetState(FullAccessMode.Faulted, "port-busy");
                return;
            }

            var start = new ProcessStartInfo
            {
                FileName = ShimPath,
                Arguments = FullAccessShim.Argument + " \"" +
                    Path.Combine(root, ".venv", "Scripts", "python.exe") + "\" -m gemini_computer_use serve --access-mode full",
                WorkingDirectory = root,
                // The shim allocates the visible console the backend requires and re-enables
                // CTRL+C inside it; a piped or hidden console would fail the backend's gates.
                UseShellExecute = true,
                WindowStyle = ProcessWindowStyle.Normal,
            };

            try
            {
                // The backend runs as a module from the checkout's src directory, which only
                // the production launcher puts on PYTHONPATH. Shell execution cannot carry a
                // per-child environment, so the console supplies it for this launch alone.
                var previousPythonPath = Environment.GetEnvironmentVariable("PYTHONPATH");
                Environment.SetEnvironmentVariable("PYTHONPATH", Path.Combine(root, "src"));
                try
                {
                    current = Process.Start(start);
                }
                finally
                {
                    Environment.SetEnvironmentVariable("PYTHONPATH", previousPythonPath);
                }
            }
            catch (Exception error)
            {
                if (!(error is System.ComponentModel.Win32Exception) && !(error is InvalidOperationException))
                    throw;
                current = null;
                SetState(FullAccessMode.Faulted, "start-failed");
                return;
            }

            if (current == null)
            {
                SetState(FullAccessMode.Faulted, "start-failed");
                return;
            }

            stopRequested = false;
            everListened = false;
            tunnelSupervisorAttempted = false;
            SetState(FullAccessMode.Launching, "");
            poll.Start();
        }

        private void Sample(object sender, EventArgs e)
        {
            Sample();
        }

        private void Sample()
        {
            if (current == null)
            {
                poll.Stop();
                return;
            }

            bool exited;
            try { exited = current.HasExited; }
            catch (InvalidOperationException) { exited = true; }

            if (exited)
            {
                var code = SafeExitCode();
                current = null;
                poll.Stop();
                if (exitCleanupPending)
                    return;
                exitCleanupPending = true;
                var requested = stopRequested;
                var listened = everListened;
                var reason = requested ? "" : listened ? "exited" : code == 2 ? "gates" : "exited";
                SetState(FullAccessMode.Stopping, "");
                Task.Run((Action)delegate
                {
                    StopTunnelSupervisor();
                    dispatcher.BeginInvoke(DispatcherPriority.Background, new Action(delegate
                    {
                        exitCleanupPending = false;
                        SetState(requested ? FullAccessMode.Idle : FullAccessMode.Faulted, reason);
                    }));
                });
                return;
            }

            if (PortInUse())
            {
                everListened = true;
                if (!tunnelSupervisorAttempted)
                    StartTunnelSupervisor();
                if (Mode != FullAccessMode.Running && !stopRequested)
                    SetState(FullAccessMode.Running, "");
            }
        }

        private int SafeExitCode()
        {
            try { return current.ExitCode; }
            catch (InvalidOperationException) { return -1; }
        }

        private bool PortInUse()
        {
            if (endpoint == null)
                return false;
            try
            {
                using (var client = new TcpClient())
                {
                    var connect = client.ConnectAsync(endpoint.BindHost, endpoint.BindPort);
                    if (!connect.Wait(ProbeTimeoutMilliseconds))
                        return false;
                    return client.Connected;
                }
            }
            catch (AggregateException) { return false; }
            catch (SocketException) { return false; }
            catch (ObjectDisposedException) { return false; }
        }

        private void StartTunnelSupervisor()
        {
            if (endpoint == null || tunnelSupervisor != null || tunnelSupervisorAttempted || disposed)
                return;
            tunnelSupervisorAttempted = true;
            var python = Path.Combine(root, ".venv", "Scripts", "python.exe");
            var start = new ProcessStartInfo
            {
                FileName = python,
                Arguments = "-u \"start-public.py\" --gui --tunnel-only --access-mode full",
                WorkingDirectory = root,
                CreateNoWindow = true,
                UseShellExecute = false,
                RedirectStandardInput = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8,
            };
            start.EnvironmentVariables["PYTHONUTF8"] = "1";
            var process = new Process { StartInfo = start };
            process.OutputDataReceived += delegate { };
            process.ErrorDataReceived += delegate { };
            try
            {
                if (!process.Start())
                {
                    process.Dispose();
                    return;
                }
                lock (tunnelSync)
                    tunnelSupervisor = process;
                process.BeginOutputReadLine();
                process.BeginErrorReadLine();
            }
            catch (Exception)
            {
                lock (tunnelSync)
                {
                    if (tunnelSupervisor == process)
                        tunnelSupervisor = null;
                }
                try
                {
                    if (!process.HasExited)
                    {
                        try { process.StandardInput.WriteLine("STOP"); process.StandardInput.Flush(); }
                        catch (IOException) { }
                        catch (InvalidOperationException) { }
                        if (!process.WaitForExit(3000))
                            KillTree(process.Id);
                    }
                }
                catch (InvalidOperationException) { }
                catch (System.ComponentModel.Win32Exception) { }
                finally { process.Dispose(); }
            }
        }

        private void StopTunnelSupervisor()
        {
            Process process;
            lock (tunnelSync)
            {
                process = tunnelSupervisor;
                tunnelSupervisor = null;
            }
            if (process == null)
                return;
            try
            {
                if (!process.HasExited)
                {
                    try
                    {
                        process.StandardInput.WriteLine("STOP");
                        process.StandardInput.Flush();
                    }
                    catch (IOException) { }
                    catch (InvalidOperationException) { }
                    try
                    {
                        if (!process.WaitForExit(StopTimeoutMilliseconds))
                            KillTree(process.Id);
                    }
                    catch (InvalidOperationException) { }
                    catch (System.ComponentModel.Win32Exception) { }
                }
            }
            finally
            {
                process.Dispose();
            }
        }

        internal Task StopAsync()
        {
            dispatcher.VerifyAccess();
            var process = current;
            if (process == null)
            {
                poll.Stop();
                if (Mode != FullAccessMode.Idle)
                    SetState(FullAccessMode.Idle, "");
                return Task.FromResult<object>(null);
            }

            stopRequested = true;
            SetState(FullAccessMode.Stopping, "");
            return Task.Run(() => RequestStop(process));
        }

        private static void RequestStop(Process process)
        {
            var pid = 0;
            try { pid = process.Id; }
            catch (InvalidOperationException) { return; }

            // Ctrl+C lets the backend unwind its own shutdown path (hotkey release and
            // worker teardown) instead of being terminated mid-flight.
            try
            {
                SetConsoleCtrlHandler(IntPtr.Zero, true);
                FreeConsole();
                if (AttachConsole((uint)pid))
                {
                    GenerateConsoleCtrlEvent(0, 0);
                    FreeConsole();
                }
                SetConsoleCtrlHandler(IntPtr.Zero, false);
            }
            catch (DllNotFoundException) { }
            catch (EntryPointNotFoundException) { }

            try
            {
                if (!process.WaitForExit(StopTimeoutMilliseconds))
                    KillTree(pid);
            }
            catch (InvalidOperationException) { }
            catch (System.ComponentModel.Win32Exception) { }
        }

        private static void KillTree(int pid)
        {
            try
            {
                using (var killer = Process.Start(new ProcessStartInfo("taskkill.exe", "/T /F /PID " + pid)
                {
                    CreateNoWindow = true,
                    UseShellExecute = false,
                }))
                {
                    if (killer != null)
                        killer.WaitForExit(6000);
                }
            }
            catch (System.ComponentModel.Win32Exception) { }
            catch (InvalidOperationException) { }
        }

        private void SetState(FullAccessMode mode, string reason)
        {
            if (Mode == mode && Reason == reason)
                return;
            Mode = mode;
            Reason = reason;
            var changed = Changed;
            if (!disposed && changed != null)
                changed(this, EventArgs.Empty);
        }

        public void Dispose()
        {
            dispatcher.VerifyAccess();
            if (disposed)
                return;
            disposed = true;
            poll.Stop();
            poll.Tick -= Sample;
            if (current != null && !stopRequested)
                Task.Run(() => RequestStop(current));
            Task.Run(new Action(StopTunnelSupervisor));
        }

        [DllImport("kernel32.dll")]
        private static extern bool AttachConsole(uint processId);

        [DllImport("kernel32.dll")]
        private static extern bool FreeConsole();

        [DllImport("kernel32.dll")]
        private static extern bool GenerateConsoleCtrlEvent(uint controlEvent, uint processGroupId);

        [DllImport("kernel32.dll")]
        private static extern bool SetConsoleCtrlHandler(IntPtr handler, bool add);
    }
}
