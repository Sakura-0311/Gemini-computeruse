using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Security;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Automation.Peers;
using System.Windows.Controls;
using System.Windows.Media;

namespace GeminiMcpDesktop
{
    internal sealed class AuthorizationPreference
    {
        internal AuthorizationPreference(string mode, int minutes, string revision, string permissionMode, string[] customActions)
        {
            Mode = mode;
            Minutes = minutes;
            Revision = revision;
            PermissionMode = permissionMode;
            CustomActions = customActions;
        }

        internal string Mode { get; private set; }
        internal int Minutes { get; private set; }
        internal string Revision { get; private set; }
        internal string PermissionMode { get; private set; }
        internal string[] CustomActions { get; private set; }
    }

    internal sealed class AuthorizationPreferencesStore
    {
        internal const int MinMinutes = 1;
        internal const int MaxMinutes = 480;
        private const int MaxFileBytes = 4096;
        private static readonly UTF8Encoding Utf8 = new UTF8Encoding(false, true);
        private readonly string path;
        internal static KeyValuePair<string, string>[] WindowActions
        {
            get
            {
                return new KeyValuePair<string, string>[]
                {
                    Pair("chrome_home", I18n.T("auth_dlg.win.chrome_home")),
                    Pair("scroll", I18n.T("auth_dlg.win.scroll")),
                    Pair("navigation_keys", I18n.T("auth_dlg.win.navigation_keys")),
                    Pair("notepad_text", I18n.T("auth_dlg.win.notepad_text")),
                    Pair("chrome_url", I18n.T("auth_dlg.win.chrome_url")),
                    Pair("type_text", I18n.T("auth_dlg.win.type_text")),
                    Pair("other_keys", I18n.T("auth_dlg.win.other_keys")),
                    Pair("click", I18n.T("auth_dlg.win.click")),
                    Pair("drag", I18n.T("auth_dlg.win.drag")),
                    Pair("background_invoke", I18n.T("auth_dlg.win.background_invoke")),
                    Pair("background_edit", I18n.T("auth_dlg.win.background_edit")),
                    Pair("window_state", I18n.T("auth_dlg.win.window_state"))
                };
            }
        }
        internal static KeyValuePair<string, string>[] McpActions
        {
            get
            {
                return new KeyValuePair<string, string>[]
                {
                    Pair("app_launch", I18n.T("auth_dlg.mcp.app_launch")),
                    Pair("browser_start", I18n.T("auth_dlg.mcp.browser_start")),
                    Pair("browser_navigation", I18n.T("auth_dlg.mcp.browser_navigation")),
                    Pair("browser_click", I18n.T("auth_dlg.mcp.browser_click")),
                    Pair("browser_type", I18n.T("auth_dlg.mcp.browser_type")),
                    Pair("browser_scroll", I18n.T("auth_dlg.mcp.browser_scroll")),
                    Pair("browser_download", I18n.T("auth_dlg.mcp.browser_download")),
                    Pair("browser_close", I18n.T("auth_dlg.mcp.browser_close")),
                    Pair("workspace_read", I18n.T("auth_dlg.mcp.workspace_read")),
                    Pair("workspace_create", I18n.T("auth_dlg.mcp.workspace_create")),
                    Pair("workspace_move", I18n.T("auth_dlg.mcp.workspace_move")),
                    Pair("powershell_diagnostics", I18n.T("auth_dlg.mcp.powershell_diagnostics"))
                };
            }
        }
        internal static KeyValuePair<string, string>[] Actions
        {
            get { return WindowActions.Concat(McpActions).ToArray(); }
        }
        private static readonly string[] DefaultActions =
        {
            "chrome_home", "scroll", "navigation_keys", "notepad_text", "app_launch",
            "browser_start", "browser_navigation", "browser_scroll", "browser_close", "workspace_read"
        };

        private static KeyValuePair<string, string> Pair(string key, string label)
        {
            return new KeyValuePair<string, string>(key, label);
        }

        internal AuthorizationPreferencesStore(string root)
        {
            path = Path.GetFullPath(Path.Combine(root, ".state", "desktop-authorization.json"));
        }

        internal static AuthorizationPreference Default
        {
            get
            {
                return new AuthorizationPreference("session", 120, "", "custom", DefaultActions);
            }
        }

        internal AuthorizationPreference Read()
        {
            try
            {
                using (var stream = File.Open(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
                {
                    if (stream.Length > MaxFileBytes)
                        throw new InvalidDataException();
                    using (var data = new MemoryStream())
                    {
                        stream.CopyTo(data);
                        if (data.Length > MaxFileBytes)
                            throw new InvalidDataException();
                        return Parse(Utf8.GetString(data.ToArray()));
                    }
                }
            }
            catch (FileNotFoundException)
            {
                return Default;
            }
            catch (DirectoryNotFoundException)
            {
                return Default;
            }
            catch (DecoderFallbackException)
            {
                throw new InvalidDataException();
            }
        }

        private static AuthorizationPreference Parse(string json)
        {
            Dictionary<string, object> decoded;
            try
            {
                decoded = new JavaScriptSerializer().DeserializeObject(json) as Dictionary<string, object>;
            }
            catch (ArgumentException)
            {
                throw new InvalidDataException();
            }
            catch (InvalidOperationException)
            {
                throw new InvalidDataException();
            }

            object mode;
            object minutes;
            object revision;
            object permissionMode;
            if (decoded == null || !decoded.TryGetValue("mode", out mode) ||
                !decoded.TryGetValue("minutes", out minutes) || !decoded.TryGetValue("revision", out revision) ||
                (mode as string != "session" && mode as string != "duration") ||
                !(minutes is int) || (int)minutes < MinMinutes || (int)minutes > MaxMinutes ||
                !(revision is string) || ((string)revision).Length > 128)
                throw new InvalidDataException();

            permissionMode = decoded.ContainsKey("permission_mode") ? decoded["permission_mode"] : "custom";
            if (permissionMode as string != "custom" && permissionMode as string != "full")
                throw new InvalidDataException();

            object rawActions;
            var actions = Default.CustomActions;
            if (decoded.TryGetValue("bundled_actions", out rawActions))
            {
                var items = rawActions as object[];
                if (items == null || items.Length > Actions.Length || items.Any(item => !(item is string)))
                    throw new InvalidDataException();
                actions = items.Cast<string>().ToArray();
                if (actions.Distinct(StringComparer.Ordinal).Count() != actions.Length ||
                    actions.Any(action => !Actions.Any(option => option.Key == action)))
                    throw new InvalidDataException();
            }
            // Older full-mode saves wrote every available action and discarded the custom selection.
            object customActionsSaved;
            if ((string)permissionMode == "full" &&
                (!decoded.TryGetValue("bundled_actions_are_custom", out customActionsSaved) || !Equals(customActionsSaved, true)))
                actions = Default.CustomActions;
            return new AuthorizationPreference((string)mode, (int)minutes, (string)revision, (string)permissionMode, actions);
        }

        internal void Save(bool session, int minutes, string permissionMode, string[] customActions)
        {
            if (minutes < MinMinutes || minutes > MaxMinutes)
                throw new ArgumentOutOfRangeException("minutes");
            if (permissionMode != "custom" && permissionMode != "full")
                throw new ArgumentOutOfRangeException("permissionMode");
            Update(current =>
            {
                var mode = session ? "session" : "duration";
                var sameScope = current.Mode == mode && current.Minutes == minutes && current.PermissionMode == permissionMode &&
                    (permissionMode == "full" ||
                     new HashSet<string>(current.CustomActions, StringComparer.Ordinal).SetEquals(customActions));
                var revision = sameScope ? current.Revision : Guid.NewGuid().ToString("D");
                return new AuthorizationPreference(mode, minutes, revision, permissionMode, customActions);
            });
        }

        internal void Revoke()
        {
            Update(current => new AuthorizationPreference(
                current.Mode, current.Minutes, Guid.NewGuid().ToString("D"), current.PermissionMode, current.CustomActions));
        }

        private void Update(Func<AuthorizationPreference, AuthorizationPreference> change)
        {
            string lockName;
            using (var sha256 = SHA256.Create())
                lockName = @"Local\GeminiMcpV2Authorization-" +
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

                    AuthorizationPreference current;
                    try { current = Read(); }
                    catch (InvalidDataException)
                    {
                        current = new AuthorizationPreference("session", 120, Guid.NewGuid().ToString("D"),
                            "custom", Default.CustomActions);
                    }

                    Write(change(current));
                }
                finally
                {
                    if (acquired)
                        gate.ReleaseMutex();
                }
            }
        }

        private void Write(AuthorizationPreference value)
        {
            var folder = Path.GetDirectoryName(path);
            Directory.CreateDirectory(folder);
            var temporary = Path.Combine(folder, ".desktop-authorization-" + Guid.NewGuid().ToString("N") + ".tmp");
            var json = new JavaScriptSerializer().Serialize(new
            {
                mode = value.Mode,
                minutes = value.Minutes,
                revision = value.Revision,
                permission_mode = value.PermissionMode,
                bundled_actions = value.CustomActions,
                bundled_actions_are_custom = true
            });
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

        internal static bool IsPreferenceError(Exception error)
        {
            return error is IOException || error is UnauthorizedAccessException ||
                error is SecurityException || error is InvalidDataException;
        }
    }

    internal sealed class AuthorizationSettingsWindow : Window
    {
        private static readonly Brush Ink = Paint.Brush("#1E322B");
        private static readonly Brush Muted = Paint.Brush("#52665D");
        private static readonly Brush Line = Paint.Brush("#DCE0D3");
        private static readonly Brush Paper = Paint.Brush("#FCFCF6");
        private static readonly Brush ErrorInk = Paint.Brush("#954635");
        private static readonly Brush FeedbackInk = Paint.Brush("#1D5B44");
        private readonly AuthorizationPreferencesStore store;
        private readonly Style buttonStyle;
        private readonly RadioButton session;
        private readonly RadioButton duration;
        private readonly RadioButton customPermission;
        private readonly RadioButton fullPermission;
        private readonly TextBox minutes;
        private readonly Dictionary<string, CheckBox> actionOptions = new Dictionary<string, CheckBox>();
        private readonly TextBlock notice;
        private int previousMinutes;

        internal AuthorizationSettingsWindow(Window owner, string root)
        {
            Owner = owner;
            Title = I18n.T("auth_dlg.title");
            WindowStartupLocation = WindowStartupLocation.CenterOwner;
            ResizeMode = ResizeMode.NoResize;
            SizeToContent = SizeToContent.Height;
            ShowInTaskbar = false;
            Width = Math.Min(540, Math.Max(260, SystemParameters.WorkArea.Width - 24));
            MaxHeight = Math.Max(180, SystemParameters.WorkArea.Height - 24);
            FontFamily = owner.FontFamily;
            Foreground = Ink;
            Background = Paint.Brush("#F3F1E8");
            UseLayoutRounding = true;

            store = new AuthorizationPreferencesStore(root);
            buttonStyle = (Style)owner.FindResource("PlainButton");
            var page = new StackPanel { Margin = new Thickness(23, 19, 23, 18) };
            page.Children.Add(Text(I18n.T("auth_dlg.validity_heading"), 18, Ink, new Thickness(0, 0, 0, 12), true));

            session = Option(I18n.T("auth_dlg.session"), I18n.T("auth_dlg.session_help"));
            duration = Option(I18n.T("auth_dlg.duration"), I18n.T("auth_dlg.duration_help"));
            var sessionGroup = new StackPanel();
            sessionGroup.Children.Add(session);
            sessionGroup.Children.Add(Text(I18n.T("auth_dlg.session_help"), 12, Muted,
                new Thickness(22, 4, 0, 0), false));
            page.Children.Add(Card(sessionGroup, new Thickness(0, 0, 0, 7)));

            minutes = new TextBox
            {
                Width = 66, MinHeight = 27, Padding = new Thickness(4, 2, 4, 2), MaxLength = 3,
                FontSize = 13, Foreground = Ink, Background = Paper, BorderBrush = Line,
                HorizontalContentAlignment = HorizontalAlignment.Center,
                VerticalContentAlignment = VerticalAlignment.Center
            };
            AutomationProperties.SetName(minutes, I18n.T("auth_dlg.minutes_name"));
            AutomationProperties.SetHelpText(minutes, I18n.T("auth_dlg.minutes_help"));
            var minuteRow = new WrapPanel { Margin = new Thickness(22, 7, 0, 0) };
            minuteRow.Children.Add(minutes);
            var units = Text(I18n.T("auth_dlg.minutes_unit"), 12, Ink, new Thickness(8, 0, 0, 0), false);
            units.VerticalAlignment = VerticalAlignment.Center;
            minuteRow.Children.Add(units);
            var durationGroup = new StackPanel();
            durationGroup.Children.Add(duration);
            durationGroup.Children.Add(minuteRow);
            durationGroup.Children.Add(Text(I18n.T("auth_dlg.duration_help"), 12, Muted,
                new Thickness(22, 5, 0, 0), false));
            page.Children.Add(Card(durationGroup, new Thickness(0, 0, 0, 10)));

            var applications = Action(I18n.T("auth_dlg.manage_apps"), Paper, Ink, new Thickness(0, 0, 0, 11));
            applications.HorizontalAlignment = HorizontalAlignment.Left;
            applications.Click += delegate { new ApplicationSettingsWindow(this, root, buttonStyle).ShowDialog(); };
            page.Children.Add(applications);

            page.Children.Add(Text(I18n.T("auth_dlg.scope_heading"), 16, Ink, new Thickness(0, 3, 0, 5), true));
            page.Children.Add(Text(I18n.T("auth_dlg.scope_intro"), 12, Muted,
                new Thickness(0, 0, 0, 8), false));
            customPermission = Option(I18n.T("auth_dlg.custom_perm"), I18n.T("auth_dlg.custom_perm_help"), "PermissionScope");
            fullPermission = Option(I18n.T("auth_dlg.full_perm"), I18n.T("auth_dlg.full_perm_help"), "PermissionScope");
            var permissionModeGroup = new StackPanel();
            permissionModeGroup.Children.Add(customPermission);
            permissionModeGroup.Children.Add(Text(I18n.T("auth_dlg.custom_perm_help"), 12, Muted,
                new Thickness(22, 3, 0, 7), false));
            permissionModeGroup.Children.Add(fullPermission);
            permissionModeGroup.Children.Add(Text(I18n.T("auth_dlg.full_perm_note"), 12, Muted,
                new Thickness(22, 3, 0, 0), false));
            page.Children.Add(Card(permissionModeGroup, new Thickness(0, 0, 0, 8)));
            var capabilityOptions = new StackPanel();
            foreach (var option in AuthorizationPreferencesStore.WindowActions)
            {
                AddActionOption(capabilityOptions, option);
            }
            capabilityOptions.Children.Add(Text(I18n.T("auth_dlg.mcp_actions_heading"), 13, Muted, new Thickness(0, 11, 0, 3), true));
            foreach (var option in AuthorizationPreferencesStore.McpActions)
            {
                AddActionOption(capabilityOptions, option);
            }
            page.Children.Add(Card(capabilityOptions, new Thickness(0, 0, 0, 8)));
            page.Children.Add(Text(I18n.T("auth_dlg.safety_note"),
                12, Muted, new Thickness(), false));

            var revoke = Action(I18n.T("auth_dlg.revoke"), Paper, ErrorInk, new Thickness(0, 12, 0, 0));
            revoke.HorizontalAlignment = HorizontalAlignment.Left;
            AutomationProperties.SetHelpText(revoke, I18n.T("auth_dlg.revoke_help"));
            page.Children.Add(revoke);
            notice = Text("", 12, Muted, new Thickness(0, 6, 0, 10), false);
            notice.MinHeight = 17;
            AutomationProperties.SetLiveSetting(notice, AutomationLiveSetting.Polite);
            page.Children.Add(notice);

            var actions = new WrapPanel { HorizontalAlignment = HorizontalAlignment.Right };
            var cancel = Action(I18n.T("auth_dlg.close"), Paper, Ink, new Thickness(0, 0, 8, 0));
            cancel.IsCancel = true;
            var save = Action(I18n.T("auth_dlg.save"), Paint.Brush("#E0F2A3"), Ink, new Thickness());
            save.IsDefault = true;
            actions.Children.Add(cancel);
            actions.Children.Add(save);
            page.Children.Add(actions);
            Content = new ScrollViewer
            {
                Content = page,
                VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
                HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled,
                Focusable = false
            };

            ReadPreference();
            session.Checked += delegate { minutes.IsEnabled = false; };
            duration.Checked += delegate { minutes.IsEnabled = true; };
            customPermission.Checked += delegate { SetPermissionOptionsEnabled(true); };
            fullPermission.Checked += delegate { SetPermissionOptionsEnabled(false); };
            save.Click += SavePreference;
            revoke.Click += RevokePreference;
            DialogTheme.Apply(this, owner, Title);
            Loaded += delegate
            {
                if (duration.IsChecked == true)
                    duration.Focus();
                else
                    session.Focus();
            };
        }

        private void ReadPreference()
        {
            AuthorizationPreference value;
            try { value = store.Read(); }
            catch (Exception error)
            {
                if (!AuthorizationPreferencesStore.IsPreferenceError(error))
                    throw;
                value = AuthorizationPreferencesStore.Default;
                ShowFeedback(I18n.T("auth_dlg.load_failed"), ErrorInk);
            }
            previousMinutes = value.Minutes;
            minutes.Text = value.Minutes.ToString(CultureInfo.InvariantCulture);
            minutes.IsEnabled = value.Mode == "duration";
            session.IsChecked = value.Mode == "session";
            duration.IsChecked = value.Mode == "duration";
            fullPermission.IsChecked = value.PermissionMode == "full";
            customPermission.IsChecked = value.PermissionMode != "full";
            foreach (var option in actionOptions)
            {
                option.Value.IsChecked = value.CustomActions.Contains(option.Key);
                option.Value.IsEnabled = value.PermissionMode != "full";
            }
        }

        private void AddActionOption(Panel panel, KeyValuePair<string, string> option)
        {
            var check = new CheckBox
            {
                Content = Text(option.Value, 13, Ink, new Thickness(), false),
                Margin = new Thickness(0, 5, 0, 5),
                VerticalContentAlignment = VerticalAlignment.Center,
            };
            AutomationProperties.SetName(check, option.Value);
            actionOptions.Add(option.Key, check);
            panel.Children.Add(check);
        }

        private void SavePreference(object sender, RoutedEventArgs e)
        {
            var sessionMode = session.IsChecked == true;
            var configured = previousMinutes;
            if (!sessionMode &&
                (!int.TryParse(minutes.Text, NumberStyles.None, CultureInfo.InvariantCulture, out configured) ||
                 configured < AuthorizationPreferencesStore.MinMinutes ||
                 configured > AuthorizationPreferencesStore.MaxMinutes))
            {
                ShowFeedback(I18n.T("auth_dlg.invalid_minutes"), ErrorInk);
                minutes.Focus();
                minutes.SelectAll();
                return;
            }

            try
            {
                var customActions = AuthorizationPreferencesStore.Actions
                    .Where(option => actionOptions[option.Key].IsChecked == true)
                    .Select(option => option.Key).ToArray();
                store.Save(sessionMode, configured, fullPermission.IsChecked == true ? "full" : "custom", customActions);
                DialogResult = true;
            }
            catch (Exception error)
            {
                if (!AuthorizationPreferencesStore.IsPreferenceError(error))
                    throw;
                ShowFeedback(I18n.T("auth_dlg.save_failed"), ErrorInk);
            }
        }

        private void RevokePreference(object sender, RoutedEventArgs e)
        {
            try
            {
                store.Revoke();
                ShowFeedback(I18n.T("auth_dlg.revoked"), FeedbackInk);
            }
            catch (Exception error)
            {
                if (!AuthorizationPreferencesStore.IsPreferenceError(error))
                    throw;
                ShowFeedback(I18n.T("auth_dlg.revoke_failed"), ErrorInk);
            }
        }

        private void ShowFeedback(string message, Brush color)
        {
            notice.Text = message;
            notice.Foreground = color;
            var peer = UIElementAutomationPeer.FromElement(notice);
            if (peer != null)
                peer.RaiseAutomationEvent(AutomationEvents.LiveRegionChanged);
        }

        private static RadioButton Option(string caption, string help)
        {
            var option = new RadioButton
            {
                Content = caption,
                GroupName = "AuthorizationLifetime",
                Foreground = Ink,
                FontSize = 13,
                FontWeight = FontWeights.SemiBold
            };
            AutomationProperties.SetHelpText(option, help);
            return option;
        }

        private static RadioButton Option(string caption, string help, string groupName)
        {
            var option = Option(caption, help);
            option.GroupName = groupName;
            return option;
        }

        private void SetPermissionOptionsEnabled(bool enabled)
        {
            foreach (var option in actionOptions.Values)
                option.IsEnabled = enabled;
        }

        private static Border Card(UIElement child, Thickness margin)
        {
            return new Border
            {
                Child = child,
                Margin = margin,
                Padding = new Thickness(12, 9, 12, 9),
                Background = Paper,
                BorderBrush = Line,
                BorderThickness = new Thickness(1),
                CornerRadius = new CornerRadius(8)
            };
        }

        private Button Action(string caption, Brush background, Brush foreground, Thickness margin)
        {
            return new Button
            {
                Content = caption, Style = buttonStyle, Background = background, Foreground = foreground,
                BorderBrush = Line, MinWidth = 72, MinHeight = 35, Margin = margin,
                Padding = new Thickness(12, 2, 12, 2)
            };
        }

        private static TextBlock Text(string value, double size, Brush color, Thickness margin, bool bold)
        {
            return new TextBlock
            {
                Text = value, FontSize = size, Foreground = color, Margin = margin, TextWrapping = TextWrapping.Wrap,
                FontWeight = bold ? FontWeights.SemiBold : FontWeights.Normal
            };
        }
    }
}
