using System;
using System.Runtime.InteropServices;
using System.Text;

namespace GeminiMcpDesktop
{
    /// <summary>
    /// Console-side launcher for the backend's own full-access entry point.
    /// Windows disables CTRL+C in every process group that owns a fresh console, so a
    /// console-hosted child can never receive the graceful interrupt the backend relies on.
    /// This shim allocates that console, re-enables CTRL+C for the group and then starts the
    /// interpreter inside it, so the console can later deliver a real CTRL+C and let the
    /// backend unwind its own shutdown path. It adds no privilege and bypasses no gate.
    /// </summary>
    internal static class FullAccessShim
    {
        internal const string Argument = "--full-access-shim";

        private const int StdInputHandle = -10;
        private const int StdOutputHandle = -11;
        private const int StdErrorHandle = -12;
        private const uint GenericRead = 0x80000000;
        private const uint GenericWrite = 0x40000000;
        private const uint FileShareReadWrite = 0x00000003;
        private const uint OpenExisting = 3;
        private const uint StartfUseStdHandles = 0x00000100;
        private const uint Infinite = 0xFFFFFFFF;
        private const uint CtrlCEvent = 0;
        private const uint ControlCExit = 0xC000013A;

        private delegate bool HandlerRoutine(uint controlType);

        private static readonly HandlerRoutine ConsoleHandler = HandleConsoleControl;
        private static volatile bool interrupted;
        private static volatile bool waitingForAcknowledgment;

        [StructLayout(LayoutKind.Sequential)]
        private struct SecurityAttributes
        {
            public int length;
            public IntPtr descriptor;
            public bool inherit;
        }

        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        private struct StartupInfo
        {
            public int cb;
            public string reserved;
            public string desktop;
            public string title;
            public int x, y, xSize, ySize, xCountChars, yCountChars, fillAttribute;
            public int flags;
            public short showWindow;
            public short reserved2;
            public IntPtr reserved3;
            public IntPtr standardInput, standardOutput, standardError;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct ProcessInformation
        {
            public IntPtr process, thread;
            public int processId, threadId;
        }

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool AllocConsole();

        [DllImport("kernel32.dll")]
        private static extern IntPtr GetConsoleWindow();

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern bool SetConsoleTitleW(string title);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool SetConsoleCtrlHandler(IntPtr handler, bool add);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool SetConsoleCtrlHandler(HandlerRoutine handler, bool add);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern IntPtr CreateFileW(string name, uint access, uint share,
            ref SecurityAttributes attributes, uint disposition, uint flags, IntPtr template);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool SetStdHandle(int handle, IntPtr value);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern bool CreateProcessW(string application, string commandLine,
            IntPtr processAttributes, IntPtr threadAttributes, bool inheritHandles, uint creationFlags,
            IntPtr environment, string directory, ref StartupInfo startup, out ProcessInformation created);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern uint WaitForSingleObject(IntPtr handle, uint milliseconds);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool GetExitCodeProcess(IntPtr handle, out uint code);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool SetConsoleOutputCP(uint codePageId);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool CloseHandle(IntPtr handle);

        private static bool HandleConsoleControl(uint controlType)
        {
            if (controlType != CtrlCEvent)
                return true;

            // The interpreter owns graceful shutdown while it is running.
            interrupted = true;
            return !waitingForAcknowledgment;
        }

        private static IntPtr OpenConsoleDevice(string name, uint access)
        {
            var attributes = new SecurityAttributes
            {
                length = Marshal.SizeOf(typeof(SecurityAttributes)),
                descriptor = IntPtr.Zero,
                inherit = true,
            };
            return CreateFileW(name, access, FileShareReadWrite, ref attributes, OpenExisting, 0, IntPtr.Zero);
        }

        internal static int Run(string[] args)
        {
            if (args.Length < 3)
                return 2;

            var interpreter = args[1];
            var command = new StringBuilder("\"").Append(interpreter).Append('"');
            for (var i = 2; i < args.Length; i++)
                command.Append(" \"").Append(args[i]).Append('"');

            if (GetConsoleWindow() == IntPtr.Zero && !AllocConsole())
                return 3;
            SetConsoleTitleW("Gemini MCP · " + string.Join(" ", args, 2, args.Length - 2));

            // Re-enable CTRL+C for this process group so the interpreter inherits it.
            SetConsoleCtrlHandler(IntPtr.Zero, false);
            SetConsoleCtrlHandler(ConsoleHandler, true);

            var input = OpenConsoleDevice("CONIN$", GenericRead | GenericWrite);
            var output = OpenConsoleDevice("CONOUT$", GenericRead | GenericWrite);
            if (input == IntPtr.Zero || input == new IntPtr(-1) ||
                output == IntPtr.Zero || output == new IntPtr(-1))
                return 4;
            SetStdHandle(StdInputHandle, input);
            SetStdHandle(StdOutputHandle, output);
            SetStdHandle(StdErrorHandle, output);

            var startup = new StartupInfo
            {
                cb = Marshal.SizeOf(typeof(StartupInfo)),
                flags = (int)StartfUseStdHandles,
                showWindow = 1,
                standardInput = input,
                standardOutput = output,
                standardError = output,
            };

            ProcessInformation created;
            if (!CreateProcessW(null, command.ToString(), IntPtr.Zero, IntPtr.Zero, true, 0,
                    IntPtr.Zero, null, ref startup, out created))
                return 5;

            WaitForSingleObject(created.process, Infinite);
            uint code;
            var known = GetExitCodeProcess(created.process, out code);
            CloseHandle(created.thread);
            CloseHandle(created.process);
            try
            {
                waitingForAcknowledgment = true;
                if (known && code != 0 && code != ControlCExit && !interrupted)
                {
                    try
                    {
                        SetConsoleOutputCP(65001);
                        Console.OutputEncoding = Encoding.UTF8;
                    }
                    catch (Exception) { }
                    Console.Error.WriteLine(I18n.F("app.shim_exit_prompt", unchecked((int)code)));
                    Console.ReadLine();
                }
            }
            finally
            {
                CloseHandle(input);
                CloseHandle(output);
            }

            return known ? unchecked((int)code) : 0;
        }
    }
}
