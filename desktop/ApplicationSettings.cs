using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Security;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;

namespace GeminiMcpDesktop
{
    internal sealed class ApplicationSettingsWindow : Window
    {
        private const int MaximumApps = 24;
        private const int ConfigLimit = 32768;
        private readonly string root;
        private readonly string path;
        private readonly ListBox applications = new ListBox();
        private readonly TextBlock notice = new TextBlock { TextWrapping = TextWrapping.Wrap };
        private readonly Button add;
        private readonly Button remove;
        private bool closed;
        private bool checking;

        public ApplicationSettingsWindow(Window owner, string root, Style buttonStyle)
        {
            this.root = root;
            path = Path.Combine(root, ".state", "desktop-applications.json");
            Owner = owner;
            Title = I18n.T("app_dlg.title");
            WindowStartupLocation = WindowStartupLocation.CenterOwner;
            Width = Math.Min(560, Math.Max(280, SystemParameters.WorkArea.Width - 28));
            Height = Math.Min(410, Math.Max(260, SystemParameters.WorkArea.Height - 28));
            ShowInTaskbar = false;
            FontFamily = owner.FontFamily;
            Background = Paint.Brush("#F3F1E8");
            Foreground = Paint.Brush("#1E322B");
            Closed += delegate { closed = true; };

            var page = new DockPanel { Margin = new Thickness(19) };
            var intro = new TextBlock {
                Text = I18n.T("app_dlg.intro"),
                TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 0, 0, 9)
            };
            DockPanel.SetDock(intro, Dock.Top);
            page.Children.Add(intro);

            var actions = new StackPanel { Margin = new Thickness(0, 10, 0, 0) };
            DockPanel.SetDock(actions, Dock.Bottom);
            page.Children.Add(actions);
            notice.Margin = new Thickness(0, 0, 0, 8);
            actions.Children.Add(notice);
            var row = new WrapPanel();
            actions.Children.Add(row);
            add = SettingsButton(I18n.T("app_dlg.add"), buttonStyle);
            remove = SettingsButton(I18n.T("app_dlg.remove"), buttonStyle);
            var close = SettingsButton(I18n.T("app_dlg.close"), buttonStyle);
            close.IsCancel = true;
            add.Click += AddApplication;
            remove.Click += RemoveApplication;
            row.Children.Add(add);
            row.Children.Add(remove);
            row.Children.Add(close);

            AutomationProperties.SetName(applications, I18n.T("app_dlg.list_name"));
            applications.SelectionChanged += delegate { remove.IsEnabled = !checking && applications.SelectedItem != null; };
            applications.SetValue(ScrollViewer.HorizontalScrollBarVisibilityProperty, ScrollBarVisibility.Auto);
            page.Children.Add(applications);
            Content = page;
            DialogTheme.Apply(this, owner, Title);
            Reload();
        }

        private static Button SettingsButton(string label, Style style)
        {
            return new Button {
                Content = label, Style = style, Background = Paint.Brush("#EBEFE2"),
                Margin = new Thickness(0, 0, 8, 0), MinHeight = 34, Padding = new Thickness(9, 4, 9, 4),
            };
        }

        private void Reload(string feedback = null)
        {
            try
            {
                var entries = ReadEntries();
                applications.ItemsSource = entries.Keys.OrderBy(item => item, StringComparer.OrdinalIgnoreCase).ToArray();
                notice.Text = feedback ?? (entries.Count == 0 ? I18n.T("app_dlg.empty") : "");
                add.IsEnabled = entries.Count < MaximumApps;
                remove.IsEnabled = applications.SelectedItem != null;
            }
            catch (Exception error)
            {
                if (!Expected(error))
                    throw;
                notice.Text = I18n.T("app_dlg.load_failed");
                add.IsEnabled = remove.IsEnabled = false;
            }
        }

        private async void AddApplication(object sender, RoutedEventArgs e)
        {
            var picker = new Microsoft.Win32.OpenFileDialog {
                Title = I18n.T("app_dlg.pick_title"),
                Filter = I18n.T("app_dlg.pick_filter"), CheckFileExists = true, Multiselect = false,
            };
            if (picker.ShowDialog(this) != true)
                return;
            checking = true;
            add.IsEnabled = remove.IsEnabled = false;
            notice.Text = I18n.T("app_dlg.verifying");
            try
            {
                var entry = await Task.Run(() => Verify(picker.FileName));
                checking = false;
                if (closed)
                    return;
                Change(entries =>
                {
                    if (entries.Count >= MaximumApps && !entries.ContainsKey(entry.Key))
                        throw new InvalidDataException();
                    entries[entry.Key] = entry.Value;
                });
                Reload(I18n.T("app_dlg.added"));
            }
            catch (Exception error)
            {
                checking = false;
                if (!Expected(error))
                    throw;
                if (!closed)
                    Reload(I18n.T("app_dlg.add_failed"));
            }
        }

        private void RemoveApplication(object sender, RoutedEventArgs e)
        {
            var selected = applications.SelectedItem as string;
            if (selected == null)
                return;
            try
            {
                Change(entries => entries.Remove(selected));
                Reload(I18n.T("app_dlg.removed"));
            }
            catch (Exception error)
            {
                if (!Expected(error))
                    throw;
                Reload(I18n.T("app_dlg.remove_failed"));
            }
        }

        private static bool Expected(Exception error)
        {
            return error is IOException || error is InvalidDataException || error is UnauthorizedAccessException ||
                error is SecurityException || error is Win32Exception || error is InvalidOperationException ||
                error is ArgumentException;
        }

        private static KeyValuePair<string, string> ParseEntry(Dictionary<string, object> item)
        {
            object rawPath, rawDigest;
            if (item == null || !item.TryGetValue("path", out rawPath) || !item.TryGetValue("sha256", out rawDigest))
                throw new InvalidDataException();
            var image = rawPath as string;
            var digest = rawDigest as string;
            if (String.IsNullOrEmpty(image) || image.Length > 480 || image.IndexOfAny(new[] {'\r', '\n', '\0'}) >= 0 ||
                !Regex.IsMatch(image, @"\A[A-Za-z]:\\") || !String.Equals(Path.GetExtension(image), ".exe", StringComparison.OrdinalIgnoreCase) ||
                digest == null || !Regex.IsMatch(digest, @"\A[0-9a-f]{64}\z"))
                throw new InvalidDataException();
            return new KeyValuePair<string, string>(image, digest);
        }

        private KeyValuePair<string, string> Verify(string selectedPath)
        {
            var script = Path.Combine(root, "src", "gemini_computer_use", "application_policy.py");
            var start = new ProcessStartInfo {
                FileName = Path.Combine(root, ".venv", "Scripts", "python.exe"),
                Arguments = "-I -B -X utf8 \"" + script + "\" --check-local",
                WorkingDirectory = root, CreateNoWindow = true, UseShellExecute = false,
                RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8,
            };
            using (var process = Process.Start(start))
            {
                if (process == null)
                    throw new InvalidDataException();
                var response = process.StandardOutput.ReadToEndAsync();
                process.BeginErrorReadLine();
                using (var input = process.StandardInput)
                {
                    var payload = Encoding.UTF8.GetBytes(selectedPath + "\n");
                    input.BaseStream.Write(payload, 0, payload.Length);
                }
                if (!process.WaitForExit(15000))
                {
                    try { process.Kill(); }
                    catch (InvalidOperationException) { }
                    throw new InvalidDataException();
                }
                var json = response.GetAwaiter().GetResult();
                if (process.ExitCode != 0 || json.Length > 8192)
                    throw new InvalidDataException();
                return ParseEntry(Serializer().Deserialize<Dictionary<string, object>>(json));
            }
        }

        private Dictionary<string, string> ReadEntries()
        {
            var result = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            byte[] bytes;
            try
            {
                using (var source = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
                {
                    if (source.Length <= 0 || source.Length > ConfigLimit)
                        throw new InvalidDataException();
                    bytes = new byte[(int)source.Length];
                    var position = 0;
                    while (position < bytes.Length)
                    {
                        var read = source.Read(bytes, position, bytes.Length - position);
                        if (read == 0)
                            throw new InvalidDataException();
                        position += read;
                    }
                    if (source.ReadByte() != -1)
                        throw new InvalidDataException();
                }
            }
            catch (FileNotFoundException) { return result; }
            catch (DirectoryNotFoundException) { return result; }

            var data = Serializer().Deserialize<Dictionary<string, object>>(Encoding.UTF8.GetString(bytes).TrimStart('\uFEFF'));
            object schema, revision, rawApps;
            if (data == null || !data.TryGetValue("schema_version", out schema) || !Equals(schema, 1) ||
                !data.TryGetValue("revision", out revision) || !(revision is string) ||
                !Regex.IsMatch((string)revision, @"\A[0-9a-f]{32}\z") ||
                !data.TryGetValue("apps", out rawApps) || !(rawApps is object[]) || ((object[])rawApps).Length > MaximumApps)
                throw new InvalidDataException();
            foreach (var item in (object[])rawApps)
            {
                var entry = ParseEntry(item as Dictionary<string, object>);
                result.Add(entry.Key, entry.Value);
            }
            return result;
        }

        private static JavaScriptSerializer Serializer()
        {
            return new JavaScriptSerializer { MaxJsonLength = ConfigLimit, RecursionLimit = 8 };
        }

        private void Change(Action<Dictionary<string, string>> update)
        {
            using (var gate = new Mutex(false, @"Local\GeminiMcpApplicationPolicy"))
            {
                var held = false;
                try
                {
                    try { held = gate.WaitOne(1200); }
                    catch (AbandonedMutexException) { held = true; }
                    if (!held)
                        throw new IOException();
                    var entries = ReadEntries();
                    update(entries);
                    var content = Serializer().Serialize(new {
                        schema_version = 1, revision = Guid.NewGuid().ToString("N"),
                        apps = entries.Select(item => new { path = item.Key, sha256 = item.Value }).ToArray(),
                    });
                    var folder = Path.GetDirectoryName(path);
                    var temporary = Path.Combine(folder, ".desktop-applications-" + Guid.NewGuid().ToString("N") + ".tmp");
                    Directory.CreateDirectory(folder);
                    try
                    {
                        var bytes = new UTF8Encoding(false).GetBytes(content);
                        if (bytes.Length > ConfigLimit)
                            throw new InvalidDataException();
                        File.WriteAllBytes(temporary, bytes);
                        for (var attempt = 0; ; ++attempt)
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
                                if (attempt >= 4 || (code != 32 && code != 33))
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
                finally
                {
                    if (held)
                        gate.ReleaseMutex();
                }
            }
        }
    }
}
