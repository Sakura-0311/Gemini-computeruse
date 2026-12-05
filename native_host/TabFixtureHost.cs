using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using Microsoft.Win32.SafeHandles;

internal static class TabFixtureHost
{
    private const int Limit = 65536;
    private const int RetryLimit = 40;
    private const int RetryDelay = 200;
    private const string Extension = "chrome-extension://mlpbfolfbhdcgikodafakfpgbcghgmgf/";
    private static readonly JavaScriptSerializer Json =
        new JavaScriptSerializer { MaxJsonLength = Limit, RecursionLimit = 12 };

    [DllImport("kernel32", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern SafeFileHandle CreateFile(string name, uint access, uint share,
        IntPtr security, uint disposition, uint flags, IntPtr template);

    [DllImport("kernel32", SetLastError = true)]
    private static extern bool GetNamedPipeServerProcessId(SafeFileHandle pipe, out uint pid);

    private static byte[] Read(Stream stream)
    {
        int first = stream.ReadByte();
        if (first < 0) return null;
        var header = new byte[4];
        header[0] = (byte)first;
        ReadFull(stream, header, 1);
        int size = BitConverter.ToInt32(header, 0);
        if (size <= 0 || size > Limit) throw new InvalidDataException();
        var body = new byte[size];
        ReadFull(stream, body, 0);
        return body;
    }

    private static void ReadFull(Stream stream, byte[] buffer, int position)
    {
        while (position < buffer.Length)
        {
            int count = stream.Read(buffer, position, buffer.Length - position);
            if (count == 0) throw new EndOfStreamException();
            position += count;
        }
    }

    private static void Write(Stream stream, byte[] body)
    {
        if (body == null || body.Length == 0 || body.Length > Limit) throw new InvalidDataException();
        var packet = new byte[body.Length + 4];
        Buffer.BlockCopy(BitConverter.GetBytes(body.Length), 0, packet, 0, 4);
        Buffer.BlockCopy(body, 0, packet, 4, body.Length);
        stream.Write(packet, 0, packet.Length);
        stream.Flush();
    }

    private static int Main(string[] args)
    {
        if (args.Length == 0 || args[0] != Extension) return 1;
        try
        {
            for (int attempt = 0; attempt < RetryLimit; attempt++)
            {
                Dictionary<string, object> descriptor;
                try
                {
                    descriptor = Json.Deserialize<Dictionary<string, object>>(File.ReadAllText(
                        Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "instance.json")));
                }
                catch (Exception)
                {
                    // V2 may be rotating the descriptor during a restart.
                    Thread.Sleep(RetryDelay);
                    continue;
                }
                var name = descriptor["pipe"] as string;
                var epoch = descriptor["epoch"] as string;
                var prefix = @"\\.\pipe\GeminiTab-";
                if (name == null || epoch == null || !name.StartsWith(prefix, StringComparison.Ordinal) ||
                    !System.Text.RegularExpressions.Regex.IsMatch(name.Substring(prefix.Length), "^[a-f0-9]{32}$"))
                    throw new InvalidDataException();
                // Generic write would include create-instance rights.
                var handle = CreateFile(name, 0x12018b, 0, IntPtr.Zero, 3, 0x00110000, IntPtr.Zero);
                if (handle.IsInvalid)
                {
                    handle.Dispose();
                    Thread.Sleep(RetryDelay);
                    continue;
                }
                uint pid;
                if (!GetNamedPipeServerProcessId(handle, out pid) ||
                    pid != Convert.ToUInt32(descriptor["pid"]) ||
                    Process.GetProcessById((int)pid).SessionId != Process.GetCurrentProcess().SessionId)
                {
                    handle.Dispose();
                    Thread.Sleep(RetryDelay);
                    continue;
                }
                using (handle)
                using (var pipe = new FileStream(handle, FileAccess.ReadWrite, 4096, false))
                using (var input = Console.OpenStandardInput())
                using (var output = Console.OpenStandardOutput())
                {
                    Write(pipe, Encoding.UTF8.GetBytes(Json.Serialize(new {
                        v = 1, type = "hello", secret = descriptor["secret"]
                    })));
                    var hello = Json.Deserialize<Dictionary<string, object>>(Encoding.UTF8.GetString(Read(pipe)));
                    // A stale descriptor must not authenticate against a rotated bridge.
                    if (!Equals(hello["ok"], true) || !Equals(hello["epoch"], epoch)) return 1;
                    Write(output, Encoding.UTF8.GetBytes(Json.Serialize(new { type = "ready", epoch })));
                    byte[] body;
                    while ((body = Read(input)) != null)
                    {
                        Write(pipe, body);
                        var reply = Read(pipe);
                        if (reply == null) break;
                        Write(output, reply);
                    }
                }
                return 0;
            }
            throw new IOException("The V2 bridge did not become available.");
        }
        catch (Exception error)
        {
            var windowsError = error as System.ComponentModel.Win32Exception;
            Console.Error.WriteLine("Gemini tab fixture host: " + error.GetType().Name +
                " (0x" + error.HResult.ToString("X8") + ")" +
                (windowsError == null ? "." : ", Win32 " + windowsError.NativeErrorCode + "."));
            return 1;
        }
    }
}
