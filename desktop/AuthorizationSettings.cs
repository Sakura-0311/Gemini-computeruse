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
        internal static readonly KeyValuePair<string, string>[] WindowActions =
        {
            Pair("chrome_home", "打开 Chrome HTTPS 首页"),
            Pair("scroll", "滚动窗口"),
            Pair("navigation_keys", "导航按键"),
            Pair("notepad_text", "记事本文字输入"),
            Pair("chrome_url", "打开 Chrome 其他 HTTPS 网址"),
            Pair("type_text", "通用文字输入"),
            Pair("other_keys", "其他按键（含回车）"),
            Pair("click", "点击（可能提交、上传或删除）"),
            Pair("drag", "拖拽（可能移动或上传）"),
            Pair("background_invoke", "后台触发或切换控件"),
            Pair("background_edit", "后台修改控件内容"),
            Pair("window_state", "更改窗口状态")
        };
        internal static readonly KeyValuePair<string, string>[] McpActions =
        {
            Pair("app_launch", "启动预设 Windows 应用"),
            Pair("browser_start", "启动独立浏览器"),
            Pair("browser_navigation", "在独立浏览器打开网页"),
            Pair("browser_click", "点击独立网页控件"),
            Pair("browser_type", "填写独立网页内容"),
            Pair("browser_scroll", "滚动独立浏览器网页"),
            Pair("browser_download", "下载独立网页文件"),
            Pair("browser_close", "关闭独立浏览器"),
            Pair("workspace_read", "读取 V2 文件区文本"),
            Pair("workspace_create", "在 V2 文件区新建文本"),
            Pair("workspace_move", "在 V2 文件区移动文本"),
            Pair("powershell_diagnostics", "固定只读 PowerShell 诊断")
        };
        internal static readonly KeyValuePair<string, string>[] Actions = WindowActions.Concat(McpActions).ToArray();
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
            Title = "桌面授权设置";
            WindowStartupLocation = WindowStartupLocation.CenterOwner;
            ResizeMode = ResizeMode.NoResize;
            SizeToContent = SizeToContent.Height;
            ShowInTaskbar = false;
            Width = Math.Min(440, Math.Max(210, SystemParameters.WorkArea.Width - 24));
            MaxHeight = Math.Max(180, SystemParameters.WorkArea.Height - 24);
            FontFamily = owner.FontFamily;
            Foreground = Ink;
            Background = Paint.Brush("#F3F1E8");
            UseLayoutRounding = true;

            store = new AuthorizationPreferencesStore(root);
            buttonStyle = (Style)owner.FindResource("PlainButton");
            var page = new StackPanel { Margin = new Thickness(23, 19, 23, 18) };
            page.Children.Add(Text("授权有效期", 18, Ink, new Thickness(0, 0, 0, 12), true));

            session = Option("本次会话", "任务结束时失效；普通 MCP 最长 120 分钟，Google 连接器最长 15 分钟。");
            duration = Option("自定义时长", "从批准时起计时，到期后需重新授权。");
            var sessionGroup = new StackPanel();
            sessionGroup.Children.Add(session);
            sessionGroup.Children.Add(Text("任务结束时失效；普通 MCP 最长 120 分钟，Google 连接器最长 15 分钟。", 12, Muted,
                new Thickness(22, 4, 0, 0), false));
            page.Children.Add(Card(sessionGroup, new Thickness(0, 0, 0, 7)));

            minutes = new TextBox
            {
                Width = 66, MinHeight = 27, Padding = new Thickness(4, 2, 4, 2), MaxLength = 3,
                FontSize = 13, Foreground = Ink, Background = Paper, BorderBrush = Line,
                HorizontalContentAlignment = HorizontalAlignment.Center,
                VerticalContentAlignment = VerticalAlignment.Center
            };
            AutomationProperties.SetName(minutes, "授权时长（分钟）");
            AutomationProperties.SetHelpText(minutes, "输入 1 到 480 之间的整数。");
            var minuteRow = new WrapPanel { Margin = new Thickness(22, 7, 0, 0) };
            minuteRow.Children.Add(minutes);
            var units = Text("分钟", 12, Ink, new Thickness(8, 0, 0, 0), false);
            units.VerticalAlignment = VerticalAlignment.Center;
            minuteRow.Children.Add(units);
            var durationGroup = new StackPanel();
            durationGroup.Children.Add(duration);
            durationGroup.Children.Add(minuteRow);
            durationGroup.Children.Add(Text("从批准时起计时，到期后需重新授权。", 12, Muted,
                new Thickness(22, 5, 0, 0), false));
            page.Children.Add(Card(durationGroup, new Thickness(0, 0, 0, 10)));

            var applications = Action("管理附加应用", Paper, Ink, new Thickness(0, 0, 0, 11));
            applications.HorizontalAlignment = HorizontalAlignment.Left;
            applications.Click += delegate { new ApplicationSettingsWindow(this, root, buttonStyle).ShowDialog(); };
            page.Children.Add(applications);

            page.Children.Add(Text("任务权限范围", 16, Ink, new Thickness(0, 3, 0, 5), true));
            page.Children.Add(Text("自定义模式会在任务首次本地批准时一并授权勾选的操作，未勾选项仍逐次确认。切换到完全权限会保留这些勾选。", 12, Muted,
                new Thickness(0, 0, 0, 8), false));
            customPermission = Option("按范围自定义", "只把下方勾选项纳入首次任务授权。", "PermissionScope");
            fullPermission = Option("完全权限", "首次批准后授权本任务的全部操作；删除用户数据仍单独确认。", "PermissionScope");
            var permissionModeGroup = new StackPanel();
            permissionModeGroup.Children.Add(customPermission);
            permissionModeGroup.Children.Add(Text("只把下方勾选项纳入首次任务授权。", 12, Muted,
                new Thickness(22, 3, 0, 7), false));
            permissionModeGroup.Children.Add(fullPermission);
            permissionModeGroup.Children.Add(Text("首次批准后，本任务所有受支持窗口及 MCP 操作均授权；只有删除用户数据时逐次确认。", 12, Muted,
                new Thickness(22, 3, 0, 0), false));
            page.Children.Add(Card(permissionModeGroup, new Thickness(0, 0, 0, 8)));
            var capabilityOptions = new StackPanel();
            foreach (var option in AuthorizationPreferencesStore.WindowActions)
            {
                AddActionOption(capabilityOptions, option);
            }
            capabilityOptions.Children.Add(Text("MCP 工具操作", 13, Muted, new Thickness(0, 11, 0, 3), true));
            foreach (var option in AuthorizationPreferencesStore.McpActions)
            {
                AddActionOption(capabilityOptions, option);
            }
            page.Children.Add(Card(capabilityOptions, new Thickness(0, 0, 0, 8)));
            page.Children.Add(Text("完全权限仍受本机应用白名单、网页域名和工具能力限制；识别到删除、移除、清空用户数据或拖入回收站时单独确认。权限范围或有效期变化会立即撤销已有授权。",
                12, Muted, new Thickness(), false));

            var revoke = Action("撤销现有授权", Paper, ErrorInk, new Thickness(0, 12, 0, 0));
            revoke.HorizontalAlignment = HorizontalAlignment.Left;
            AutomationProperties.SetHelpText(revoke, "下一次操作时会要求重新授权，V2 继续运行。");
            page.Children.Add(revoke);
            notice = Text("", 12, Muted, new Thickness(0, 6, 0, 10), false);
            notice.MinHeight = 17;
            AutomationProperties.SetLiveSetting(notice, AutomationLiveSetting.Polite);
            page.Children.Add(notice);

            var actions = new WrapPanel { HorizontalAlignment = HorizontalAlignment.Right };
            var cancel = Action("关闭", Paper, Ink, new Thickness(0, 0, 8, 0));
            cancel.IsCancel = true;
            var save = Action("保存", Paint.Brush("#E0F2A3"), Ink, new Thickness());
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
                ShowFeedback("无法读取保存的设置。可重新选择并保存。", ErrorInk);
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
                ShowFeedback("请输入 1 到 480 之间的整数。", ErrorInk);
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
                ShowFeedback("无法保存授权设置，请重试。", ErrorInk);
            }
        }

        private void RevokePreference(object sender, RoutedEventArgs e)
        {
            try
            {
                store.Revoke();
                ShowFeedback("已撤销。下一次操作需重新授权。", FeedbackInk);
            }
            catch (Exception error)
            {
                if (!AuthorizationPreferencesStore.IsPreferenceError(error))
                    throw;
                ShowFeedback("无法撤销授权，请重试。", ErrorInk);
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
