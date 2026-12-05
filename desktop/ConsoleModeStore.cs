using System;
using System.Collections.Generic;
using System.IO;
using System.Security;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;

namespace GeminiMcpDesktop
{
    internal sealed class ConsoleModeStore
    {
        internal const string SafeMode = "policy_auto";
        internal const string FullAccessMode = "policy_full_access";
        private const int MaxFileBytes = 4096;
        private static readonly UTF8Encoding Utf8 = new UTF8Encoding(false, true);
        private readonly string path;

        internal ConsoleModeStore(string root)
        {
            path = Path.GetFullPath(Path.Combine(root, ".state", "console-mode.json"));
        }

        internal static bool IsKnownMode(string mode)
        {
            return mode == SafeMode || mode == FullAccessMode;
        }

        internal string Read()
        {
            try
            {
                using (var stream = File.Open(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
                {
                    if (stream.Length <= 0 || stream.Length > MaxFileBytes)
                        throw new InvalidDataException();
                    using (var data = new MemoryStream())
                    {
                        stream.CopyTo(data);
                        return Parse(Utf8.GetString(data.ToArray()));
                    }
                }
            }
            catch (FileNotFoundException) { return SafeMode; }
            catch (DirectoryNotFoundException) { return SafeMode; }
            catch (DecoderFallbackException) { throw new InvalidDataException(); }
        }

        private static string Parse(string json)
        {
            Dictionary<string, object> decoded;
            try
            {
                decoded = new JavaScriptSerializer().DeserializeObject(json) as Dictionary<string, object>;
            }
            catch (ArgumentException) { throw new InvalidDataException(); }
            catch (InvalidOperationException) { throw new InvalidDataException(); }

            object schema, mode;
            if (decoded == null || !decoded.TryGetValue("schema_version", out schema) || !Equals(schema, 1) ||
                !decoded.TryGetValue("policy_mode", out mode) || !IsKnownMode(mode as string))
                throw new InvalidDataException();
            return (string)mode;
        }

        internal void Save(string mode)
        {
            if (!IsKnownMode(mode))
                throw new ArgumentOutOfRangeException("mode");

            string lockName;
            using (var sha256 = System.Security.Cryptography.SHA256.Create())
                lockName = @"Local\GeminiMcpV2ConsoleMode-" +
                    BitConverter.ToString(sha256.ComputeHash(Utf8.GetBytes(path.ToUpperInvariant())));

            using (var gate = new Mutex(false, lockName))
            {
                var acquired = false;
                try
                {
                    try { acquired = gate.WaitOne(1200); }
                    catch (AbandonedMutexException) { acquired = true; }
                    if (!acquired)
                        throw new IOException();

                    Write(mode);
                }
                finally
                {
                    if (acquired)
                        gate.ReleaseMutex();
                }
            }
        }

        private void Write(string mode)
        {
            var folder = Path.GetDirectoryName(path);
            Directory.CreateDirectory(folder);
            var temporary = Path.Combine(folder, ".console-mode-" + Guid.NewGuid().ToString("N") + ".tmp");
            var json = new JavaScriptSerializer().Serialize(new { schema_version = 1, policy_mode = mode });
            try
            {
                using (var output = File.Open(temporary, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                {
                    var content = Utf8.GetBytes(json);
                    output.Write(content, 0, content.Length);
                    output.Flush(true);
                }

                for (var attempt = 0; ; attempt++)
                {
                    try
                    {
                        if (File.Exists(path))
                            File.Replace(temporary, path, null);
                        else
                            File.Move(temporary, path);
                        return;
                    }
                    catch (IOException error)
                    {
                        var code = error.HResult & 0xFFFF;
                        if (attempt == 4 || (code != 32 && code != 33))
                            throw;
                        Thread.Sleep(25);
                    }
                }
            }
            finally
            {
                try { File.Delete(temporary); }
                catch (IOException) { }
                catch (UnauthorizedAccessException) { }
            }
        }

        internal static bool IsSettingsError(Exception error)
        {
            return error is IOException || error is UnauthorizedAccessException ||
                error is SecurityException || error is InvalidDataException;
        }
    }
}
