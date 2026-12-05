using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Automation.Peers;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Markup;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Media.Imaging;
using System.Windows.Shapes;
using System.Windows.Threading;

namespace GeminiMcpDesktop
{
    internal static class DesktopApp
    {
        [STAThread]
        public static int Main(string[] args)
        {
            if (args.Length > 0 && args[0] == FullAccessShim.Argument)
                return FullAccessShim.Run(args);

            AppContext.SetSwitch("Switch.System.Windows.DoNotScaleForDpiChanges", false);
            var application = new Application();
            application.ShutdownMode = ShutdownMode.OnMainWindowClose;
            try
            {
                var window = LoadWindow();
                FitWorkArea(window);
                var view = new DesktopView(window);
                application.MainWindow = window;
                application.Run(window);
                GC.KeepAlive(view);
                return 0;
            }
            catch (Exception error)
            {
                System.Diagnostics.Debug.WriteLine(error.GetType().Name);
                MessageBox.Show("无法打开 Gemini MCP 控制台。请重新运行已安装的应用。", "Gemini MCP",
                    MessageBoxButton.OK, MessageBoxImage.Error);
                return 1;
            }
        }

        private static Window LoadWindow()
        {
            var code = Assembly.GetExecutingAssembly();
            Window window;
            using (var stream = code.GetManifestResourceStream("GeminiMcpDesktop.View.xaml"))
                window = (Window)XamlReader.Load(stream);
            using (var icon = code.GetManifestResourceStream("GeminiMcpDesktop.App.ico"))
            {
                if (icon != null)
                    window.Icon = BitmapFrame.Create(icon, BitmapCreateOptions.None, BitmapCacheOption.OnLoad);
            }
            return window;
        }

        private static void FitWorkArea(Window window)
        {
            var available = SystemParameters.WorkArea;
            var width = Math.Max(1, available.Width - 20);
            var height = Math.Max(1, available.Height - 20);
            window.MinWidth = Math.Min(window.MinWidth, width);
            window.MinHeight = Math.Min(window.MinHeight, height);
            window.Width = Math.Min(window.Width, width);
            window.Height = Math.Min(window.Height, height);
        }
    }

    /// <summary>A brush the console can cross-fade when the mode changes.</summary>
    internal sealed class Tone
    {
        private readonly Color from;
        internal readonly SolidColorBrush Brush;

        internal Tone(string hexadecimal)
        {
            from = (Color)ColorConverter.ConvertFromString(hexadecimal);
            Brush = new SolidColorBrush(from);
        }

        internal void To(string hexadecimal, bool animate)
        {
            var target = (Color)ColorConverter.ConvertFromString(hexadecimal);
            if (Brush.Color == target)
                return;
            if (!animate || !SystemParameters.ClientAreaAnimation)
            {
                Brush.BeginAnimation(SolidColorBrush.ColorProperty, null);
                Brush.Color = target;
                return;
            }
            Brush.BeginAnimation(SolidColorBrush.ColorProperty, new ColorAnimation(target, ModeTransition.Duration)
            {
                EasingFunction = ModeTransition.Ease
            });
        }
    }

    internal static class ModeTransition
    {
        internal static readonly Duration Duration = new Duration(TimeSpan.FromMilliseconds(320));
        internal static readonly IEasingFunction Ease = new CubicEase { EasingMode = EasingMode.EaseOut };
    }

    internal sealed class DesktopView
    {
        private const string AddressNotice = "此地址含访问凭据，请妥善保管。";
        private const string CopyShape = "M 4,1 H 11 V 9 H 4 Z M 2,4 H 1 V 12 H 8 V 11";
        private const string CheckShape = "M 1,6 L 4.5,9.5 L 11,2.5";
        private const string PlayShape = "M 2,1 L 12,7 L 2,13 Z";
        private const string StopShape = "M 2,2 H 12 V 12 H 2 Z";

        private static readonly Brush Muted = Paint.Brush("#52665D");
        private static readonly Brush OnlineInk = Paint.Brush("#1D5B44");
        private static readonly Brush PendingInk = Paint.Brush("#71551B");
        private static readonly Brush ErrorInk = Paint.Brush("#954635");
        private static readonly Brush AmberInk = Paint.Brush("#8A4A12");

        private readonly Window window;
        private readonly RuntimeController runtime;
        private readonly FullAccessController fullAccess;
        private readonly FullAccessTunnelMonitor fullAccessTunnelMonitor;
        private readonly RouteDrawing route;
        private readonly DispatcherTimer feedbackTimer;
        private readonly DispatcherTimer connectorTimer;
        private readonly DispatcherTimer fullAccessTunnelTimer;
        private readonly Button action;
        private readonly Button control;
        private readonly Button reveal;
        private readonly Button copy;
        private readonly Button authorization;
        private readonly Button safeModeButton;
        private readonly Button fullModeButton;
        private readonly TextBlock heroState;
        private readonly TextBlock description;
        private readonly TextBlock controlStatus;
        private readonly TextBlock connectorStatus;
        private readonly TextBlock addressFeedback;
        private readonly TextBox address;
        private readonly CheckBox scopeOnly;
        private readonly WrapPanel scopeChecks;
        private readonly TextBlock scopeStatus;
        private bool scopeStatusReplaced;
        private readonly Dictionary<string, ToggleButton> scopeOptions = new Dictionary<string, ToggleButton>();
        private readonly Border modeSwitchHost;
        private readonly TranslateTransform modeThumbTransform;
        private readonly Tone heroBorder = new Tone("#25483A");
        private readonly Tone badgeTone = new Tone("#315648");
        private readonly Tone dotTone = new Tone("#B4C9B7");
        private readonly Tone heroModeBackground = new Tone("#1F4A3B");
        private readonly Tone heroModeBorder = new Tone("#2F6350");
        private readonly Tone headerChipBackground = new Tone("#E7EDE0");
        private readonly Tone headerChipBorder = new Tone("#D6DDCB");
        private readonly Tone headerDot = new Tone("#3E7A5C");
        private readonly Tone modeCardBorder = new Tone("#DCE0D3");
        private readonly Tone thumbBackground = new Tone("#FCFCF6");
        private readonly Tone thumbBorder = new Tone("#CBD2C2");
        private readonly Tone actionBackground = new Tone("#E0F2A3");
        private readonly Tone actionInk = new Tone("#182C22");
        private readonly Storyboard breathing;
        private readonly Ellipse statusDot;
        private readonly ScaleTransform copyScale = new ScaleTransform(1, 1);

        private AuthorizationSettingsWindow authorizationDialog;
        private ConsoleModeStore modeStore;
        private string mode = ConsoleModeStore.SafeMode;
        private bool loadingScopes;
        private LauncherMode? lastMode;
        private FullAccessMode? lastFullMode;
        private bool lastFull;
        private bool revealed;
        private bool breathingActive;
        private bool? arrangedWide;
        private bool closing;
        private bool closeApproved;
        private FullAccessTunnelState fullAccessTunnelStatus = FullAccessTunnelState.Unconfigured;
        private string fullAccessPublicAddress;
        private int fullAccessProbeInProgress;

        internal DesktopView(Window window)
        {
            this.window = window;
            runtime = new RuntimeController(window.Dispatcher);
            fullAccess = new FullAccessController(window.Dispatcher, runtime.Root);
            fullAccessTunnelMonitor = new FullAccessTunnelMonitor();
            action = Find<Button>("ActionButton");
            control = Find<Button>("ControlButton");
            reveal = Find<Button>("RevealButton");
            copy = Find<Button>("CopyButton");
            authorization = Find<Button>("AuthorizationButton");
            safeModeButton = Find<Button>("SafeModeButton");
            fullModeButton = Find<Button>("FullModeButton");
            modeSwitchHost = Find<Border>("ModeSwitchHost");
            modeThumbTransform = Find<TranslateTransform>("ModeThumbTransform");
            heroState = Find<TextBlock>("HeroState");
            description = Find<TextBlock>("HeroDescription");
            controlStatus = Find<TextBlock>("ControlStatus");
            connectorStatus = Find<TextBlock>("ConnectorStatus");
            addressFeedback = Find<TextBlock>("AddressFeedback");
            address = Find<TextBox>("AddressText");
            scopeOnly = Find<CheckBox>("ScopeOnlyToggle");
            scopeChecks = Find<WrapPanel>("ApprovalScopeChecks");
            scopeStatus = Find<TextBlock>("ApprovalScopeStatus");

            Find<Border>("Hero").BorderBrush = heroBorder.Brush;
            Find<Border>("StatusBadge").Background = badgeTone.Brush;
            statusDot = Find<Ellipse>("StatusDot");
            statusDot.Fill = dotTone.Brush;
            Find<Border>("HeroModeBadge").Background = heroModeBackground.Brush;
            Find<Border>("HeroModeBadge").BorderBrush = heroModeBorder.Brush;
            Find<Border>("HeaderModeChip").Background = headerChipBackground.Brush;
            Find<Border>("HeaderModeChip").BorderBrush = headerChipBorder.Brush;
            Find<Ellipse>("HeaderModeDot").Fill = headerDot.Brush;
            Find<Border>("ModeCard").BorderBrush = modeCardBorder.Brush;
            Find<Border>("ModeThumb").Background = thumbBackground.Brush;
            Find<Border>("ModeThumb").BorderBrush = thumbBorder.Brush;
            action.Background = actionBackground.Brush;
            action.Foreground = actionInk.Brush;

            copy.RenderTransform = copyScale;
            copy.RenderTransformOrigin = new Point(0.5, 0.5);

            breathing = new Storyboard();
            var pulse = new DoubleAnimation(1.0, 0.42, new Duration(TimeSpan.FromMilliseconds(1500)))
            {
                AutoReverse = true,
                RepeatBehavior = RepeatBehavior.Forever,
                EasingFunction = new SineEase { EasingMode = EasingMode.EaseInOut }
            };
            Storyboard.SetTarget(pulse, statusDot);
            Storyboard.SetTargetProperty(pulse, new PropertyPath(UIElement.OpacityProperty));
            breathing.Children.Add(pulse);

            route = new RouteDrawing();
            Find<Grid>("TraceHost").Children.Add(route);

            feedbackTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(2.4) };
            feedbackTimer.Tick += delegate { ResetCopyFeedback(); };
            connectorTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(2) };
            connectorTimer.Tick += delegate { UpdateConnectorStatus(); };
            fullAccessTunnelTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(5) };
            fullAccessTunnelTimer.Tick += ProbeFullAccessTunnel;

            InitializeApprovalScopes();
            LoadMode();
            ApplyMode(animate: false);

            action.Click += ToggleConnection;
            control.Click += ToggleControl;
            reveal.Click += ToggleAddress;
            copy.Click += CopyAddress;
            authorization.Click += ShowAuthorizationSettings;
            safeModeButton.Click += delegate { SelectMode(ConsoleModeStore.SafeMode); };
            fullModeButton.Click += delegate { SelectMode(ConsoleModeStore.FullAccessMode); };
            address.AddHandler(CommandManager.PreviewExecutedEvent,
                new ExecutedRoutedEventHandler(CopyRevealedAddress));
            Find<Button>("MinimizeButton").Click += delegate { SystemCommands.MinimizeWindow(window); };
            Find<Button>("MaximizeButton").Click += delegate
            {
                if (window.WindowState == WindowState.Maximized)
                    SystemCommands.RestoreWindow(window);
                else
                    SystemCommands.MaximizeWindow(window);
            };
            Find<Button>("CloseButton").Click += delegate { window.Close(); };
            window.StateChanged += delegate { UpdateMaximizeIcon(); };
            window.SourceInitialized += delegate { UseSystemCorners(); };
            window.Deactivated += delegate { if (revealed) HideAddress(); };
            window.PreviewKeyDown += OnKeyDown;
            window.Closing += OnClosing;
            window.Closed += delegate
            {
                feedbackTimer.Stop();
                connectorTimer.Stop();
                fullAccessTunnelTimer.Stop();
                if (breathingActive)
                    breathing.Stop(statusDot);
                route.Dispose();
                fullAccess.Dispose();
                runtime.Dispose();
            };
            window.SizeChanged += delegate { FitLayout(); };
            runtime.Changed += delegate { UpdateView(); };
            fullAccess.Changed += delegate { UpdateView(); };

            UpdateView();
            connectorTimer.Start();
            RefreshAuthorizationLabel();
            FitLayout();
        }

        private T Find<T>(string name) where T : class
        {
            return (T)window.FindName(name);
        }

        private bool FullAccess
        {
            get { return mode == ConsoleModeStore.FullAccessMode; }
        }

        private bool AnythingRunning
        {
            get
            {
                return runtime.Mode != LauncherMode.Idle && runtime.Mode != LauncherMode.Faulted ||
                    fullAccess.IsRunning || (FullAccess && fullAccess.IsPortListening);
            }
        }

        private void LoadMode()
        {
            if (runtime.Root == null)
                return;
            modeStore = new ConsoleModeStore(runtime.Root);
            try
            {
                mode = modeStore.Read();
            }
            catch (Exception error)
            {
                if (!ConsoleModeStore.IsSettingsError(error))
                    throw;
                mode = ConsoleModeStore.SafeMode;
            }
        }

        private void SelectMode(string target)
        {
            if (target == mode || closing)
                return;
            if (AnythingRunning)
            {
                Find<TextBlock>("ModeStatus").Text = "停止服务后可切换模式。";
                Find<TextBlock>("ModeStatus").Foreground = AmberInk;
                return;
            }
            mode = target;
            if (modeStore != null)
            {
                try
                {
                    modeStore.Save(mode);
                }
                catch (Exception error)
                {
                    if (!ConsoleModeStore.IsSettingsError(error))
                        throw;
                    Find<TextBlock>("ModeStatus").Text = "无法保存模式选择，请检查 .state 目录后重试。";
                    Find<TextBlock>("ModeStatus").Foreground = ErrorInk;
                    return;
                }
            }
            ApplyMode(animate: true);
            UpdateView();
            Notify(Find<TextBlock>("ModeStatus"));
        }

        private void ApplyMode(bool animate)
        {
            var full = FullAccess;
            heroBorder.To(full ? "#8A5528" : "#25483A", animate);
            heroModeBackground.To(full ? "#4A250C" : "#1F4A3B", animate);
            heroModeBorder.To(full ? "#8A5528" : "#2F6350", animate);
            headerChipBackground.To(full ? "#FBE9D2" : "#E7EDE0", animate);
            headerChipBorder.To(full ? "#E8C79A" : "#D6DDCB", animate);
            headerDot.To(full ? "#D9822B" : "#3E7A5C", animate);
            modeCardBorder.To(full ? "#E8C79A" : "#DCE0D3", animate);
            thumbBackground.To(full ? "#F6D9B0" : "#FCFCF6", animate);
            thumbBorder.To(full ? "#E0A868" : "#CBD2C2", animate);
            actionInk.To(full ? "#2E1606" : "#182C22", animate);
            window.Resources["FocusRingBrush"] = Paint.Brush(full ? "#B5732E" : "#526C47");

            var stops = new[] { Find<GradientStop>("HeroStop1"), Find<GradientStop>("HeroStop2"), Find<GradientStop>("HeroStop3") };
            var safeStops = new[] { "#112E27", "#13392E", "#1A4737" };
            var fullStops = new[] { "#2A1408", "#3D1A08", "#5A2409" };
            for (var index = 0; index < stops.Length; index++)
            {
                var target = (Color)ColorConverter.ConvertFromString(full ? fullStops[index] : safeStops[index]);
                if (!animate || !SystemParameters.ClientAreaAnimation)
                {
                    stops[index].BeginAnimation(GradientStop.ColorProperty, null);
                    stops[index].Color = target;
                }
                else
                {
                    stops[index].BeginAnimation(GradientStop.ColorProperty, new ColorAnimation(target, ModeTransition.Duration)
                    {
                        EasingFunction = ModeTransition.Ease
                    });
                }
            }

            Find<TextBlock>("HeaderModeText").Text = full ? "完全访问" : "安全日常";
            Find<TextBlock>("HeaderModeText").Foreground = Paint.Brush(full ? "#8A4A12" : "#28503F");
            Find<TextBlock>("HeroModeText").Text = full ? "完全访问 · 开发排障" : "安全日常";
            Find<TextBlock>("HeroModeText").Foreground = Paint.Brush(full ? "#FFD9A0" : "#CFE3D4");
            Find<TextBlock>("HeroTitle").Text = full ? "完全访问模式" : "连接你的电脑";
            Find<Border>("FullAccessNotice").Visibility = full ? Visibility.Visible : Visibility.Collapsed;
            Find<TextBlock>("SafeModeLabel").Foreground = full ? Muted : Paint.Brush("#1E322B");
            Find<TextBlock>("FullModeLabel").Foreground = full ? Paint.Brush("#5A2E0C") : Muted;
            Find<TextBlock>("SafeModeLabel").FontWeight = full ? FontWeights.Normal : FontWeights.SemiBold;
            Find<TextBlock>("FullModeLabel").FontWeight = full ? FontWeights.SemiBold : FontWeights.Normal;
            Find<TextBlock>("ModeDescription").Text = full
                ? "完全访问：开发/排障用的高权限模式。共用本机服务与公网隧道；完整 PowerShell 与窗口控制，文件操作限于 data_roots。"
                : "安全日常：受控桌面与浏览器自动化、隔离工作区与固定诊断。";
            Find<TextBlock>("LocalLabel").Text = "本机服务";
            Find<TextBlock>("LocalAddress").Text = fullAccess.LocalAddress;
            Find<TextBlock>("TunnelLabel").Text = "公网隧道";
            Find<TextBlock>("TunnelAddress").Text = fullAccess.TunnelDisplay;
            Find<TextBlock>("AddressHint").Text = full
                ? "共用 HTTPS 入口将在完全访问启动后检查。"
                : "将此地址粘贴到 Gemini 的 MCP 配置。";
            Find<TextBlock>("AddressMask").Text = "地址已隐藏";

            fullAccessTunnelTimer.Stop();
            fullAccessTunnelStatus = runtime.HasUrl
                ? FullAccessTunnelState.Disconnected : FullAccessTunnelState.Unconfigured;
            fullAccessPublicAddress = null;

            AnimateThumb(full, animate);
            route.ShowMode(full);
            lastFull = full;
        }

        private void AnimateThumb(bool full, bool animate)
        {
            var travel = Math.Max(0, (modeSwitchHost.ActualWidth - 6) / 2);
            var target = full ? travel : 0;
            if (!animate || !SystemParameters.ClientAreaAnimation)
            {
                modeThumbTransform.BeginAnimation(TranslateTransform.XProperty, null);
                modeThumbTransform.X = target;
                return;
            }
            modeThumbTransform.BeginAnimation(TranslateTransform.XProperty,
                new DoubleAnimation(target, new Duration(TimeSpan.FromMilliseconds(260)))
                {
                    EasingFunction = new CubicEase { EasingMode = EasingMode.EaseOut }
                });
        }

        private void FitLayout()
        {
            var width = window.ActualWidth > 0 ? window.ActualWidth : window.Width;
            var compact = width < 860;
            var tight = width < 620;
            var pageMargin = compact ? 20 : 32;
            var page = Find<Grid>("Page");
            page.Margin = new Thickness(pageMargin, 4, pageMargin, 28);
            page.Width = Math.Min(1180, Math.Max(240, width - pageMargin * 2 - 14));
            Find<Grid>("Header").Margin = compact ? new Thickness(20, 0, 10, 0) : new Thickness(32, 0, 16, 0);
            var iconOnly = width < 430;
            authorization.Width = iconOnly ? 36 : 104;
            Find<TextBlock>("AuthorizationLabel").Visibility = iconOnly ? Visibility.Collapsed : Visibility.Visible;
            Find<Border>("HeaderModeChip").Visibility = width < 560 ? Visibility.Collapsed : Visibility.Visible;

            Find<StackPanel>("HeroContent").Margin = compact ? new Thickness(24, 22, 16, 22) : new Thickness(32, 26, 24, 24);
            Find<StackPanel>("HeroContent").Width = tight ? Math.Min(330, Math.Max(150, width - 100)) : compact ? 360 : 392;
            Find<TextBlock>("HeroTitle").FontSize = width < 420 ? 28 : compact ? 34 : 40;
            Find<TextBlock>("HeroTitle").Margin = new Thickness(0, 12, 0, 0);
            Find<WrapPanel>("HeroActions").Margin = new Thickness(0, compact ? 12 : 14, 0, 0);
            Find<Grid>("TraceHost").Width = compact ? Math.Max(170, width - 340) : Math.Min(560, width * 0.48);
            Find<Grid>("TraceHost").Opacity = tight ? 0.35 : compact ? 0.6 : 1;

            var content = Math.Max(240, width - pageMargin * 2);
            var twoColumn = width >= 860;
            ArrangeBody(twoColumn);

            var padding = compact ? new Thickness(18, 16, 18, 16) : new Thickness(24, 18, 24, 18);
            Find<Border>("ModeCard").Padding = padding;
            Find<Border>("ScopeCard").Padding = padding;
            Find<Border>("AddressCard").Padding = padding;

            var modeWidth = (twoColumn ? content / 2.16 : content) - padding.Left - padding.Right;
            modeSwitchHost.Width = modeWidth < 360 ? 240 : 264;
            AnimateThumb(FullAccess, animate: false);

            var statusWidth = (twoColumn ? content * 1.16 / 2.16 : content) - 8;
            var singleColumn = statusWidth < 400;
            var health = Find<Grid>("Health");
            Grid.SetColumn(Find<Border>("TunnelTile"), singleColumn ? 0 : 1);
            Grid.SetRow(Find<Border>("TunnelTile"), singleColumn ? 1 : 0);
            Grid.SetRow(Find<Border>("LocalTile"), 0);
            health.RowDefinitions.Clear();
            health.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            if (singleColumn)
                health.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            Find<Border>("LocalTile").Margin = singleColumn ? new Thickness(0) : new Thickness(0, 0, 8, 0);
            Find<Border>("TunnelTile").Margin = singleColumn ? new Thickness(0, 8, 0, 0) : new Thickness(8, 0, 0, 0);
        }

        private void ArrangeBody(bool twoColumn)
        {
            if (twoColumn == arrangedWide)
                return;
            arrangedWide = twoColumn;
            var body = Find<Grid>("Body");
            var left = Find<StackPanel>("LeftColumn");
            var right = Find<StackPanel>("RightColumn");
            var modeCard = Find<Border>("ModeCard");
            var scopeCard = Find<Border>("ScopeCard");
            var addressCard = Find<Border>("AddressCard");
            var health = Find<Grid>("Health");
            var requestCard = Find<Border>("RequestCard");
            foreach (var element in new FrameworkElement[] { modeCard, scopeCard, addressCard, health, requestCard })
            {
                var parent = element.Parent as Panel;
                if (parent != null)
                    parent.Children.Remove(element);
            }
            modeCard.Margin = new Thickness(0);
            scopeCard.Margin = new Thickness(0, 12, 0, 0);
            health.Margin = new Thickness(0, 12, 0, 0);
            requestCard.Margin = new Thickness(0, 12, 0, 0);
            body.ColumnDefinitions.Clear();
            body.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            if (twoColumn)
            {
                body.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1.16, GridUnitType.Star) });
                left.Children.Add(modeCard);
                left.Children.Add(scopeCard);
                right.Children.Add(addressCard);
                right.Children.Add(health);
                right.Children.Add(requestCard);
                left.Margin = new Thickness(0, 0, 8, 0);
                right.Margin = new Thickness(8, 0, 0, 0);
                right.Visibility = Visibility.Visible;
            }
            else
            {
                addressCard.Margin = new Thickness(0, 12, 0, 0);
                left.Children.Add(modeCard);
                left.Children.Add(addressCard);
                left.Children.Add(health);
                left.Children.Add(requestCard);
                left.Children.Add(scopeCard);
                left.Margin = new Thickness(0);
                right.Visibility = Visibility.Collapsed;
            }
        }

        private async void ToggleConnection(object sender, RoutedEventArgs e)
        {
            if (FullAccess)
            {
                if (fullAccess.Mode == FullAccessMode.Idle || fullAccess.Mode == FullAccessMode.Faulted)
                    fullAccess.Start();
                else if (fullAccess.Mode != FullAccessMode.Stopping)
                    await fullAccess.StopAsync();
                return;
            }

            if (runtime.Mode == LauncherMode.Idle || runtime.Mode == LauncherMode.Faulted)
            {
                if (runtime.CanStart && UpdateApprovalSettings(save: true))
                    runtime.Start();
            }
            else if (runtime.Mode != LauncherMode.Stopping)
                await runtime.StopAsync();
        }

        private void InitializeApprovalScopes()
        {
            foreach (var scope in ApprovalScopeSettingsStore.Scopes)
            {
                var chip = new ToggleButton
                {
                    Content = scope.Value,
                    Style = (Style)window.FindResource("ScopeChip"),
                };
                AutomationProperties.SetName(chip, scope.Value);
                scopeOptions.Add(scope.Key, chip);
                scopeChecks.Children.Add(chip);
                chip.Checked += ApprovalSelectionChanged;
                chip.Unchecked += ApprovalSelectionChanged;
            }
            scopeOnly.Checked += ApprovalSelectionChanged;
            scopeOnly.Unchecked += ApprovalSelectionChanged;
            if (runtime.Root != null)
                UpdateApprovalSettings(save: false);
            else
                scopeStatus.Text = "找到本机 V2 环境后可选择权限。";
        }

        private void ApprovalSelectionChanged(object sender, RoutedEventArgs e)
        {
            scopeChecks.IsEnabled = scopeOnly.IsChecked == true;
            if (loadingScopes)
                return;
            scopeStatus.Foreground = Muted;
            scopeStatus.Text = "启动时保存。工具开关、允许域名和数据目录仍以本机配置为准。";
        }

        private bool UpdateApprovalSettings(bool save)
        {
            try
            {
                var store = new ApprovalScopeSettingsStore(runtime.Root);
                var selected = new Dictionary<string, bool>();
                foreach (var option in scopeOptions)
                    selected.Add(option.Key, option.Value.IsChecked == true);
                var preference = save ? store.Save(scopeOnly.IsChecked == true, selected) : store.Read();
                var scopes = (Dictionary<string, object>)preference["approval_scopes"];
                foreach (var option in scopeOptions)
                {
                    if (!scopes.ContainsKey(option.Key))
                        throw new System.IO.InvalidDataException();
                }
                loadingScopes = true;
                scopeOnly.IsChecked = Equals(preference["approval_mode"], "scope_only");
                foreach (var option in scopeOptions)
                    option.Value.IsChecked = Equals(scopes[option.Key], true);
                scopeChecks.IsEnabled = scopeOnly.IsChecked == true;
                scopeStatus.Foreground = Muted;
                scopeStatus.Text = "启动时保存。工具开关、允许域名和数据目录仍以本机配置为准。";
                return true;
            }
            catch (Exception error)
            {
                if (!ApprovalScopeSettingsStore.IsSettingsError(error))
                    throw;
                scopeStatus.Foreground = ErrorInk;
                scopeStatus.Text = "无法" + (save ? "保存" : "读取") + "权限配置。请检查 config.toml 后重试。";
                Notify(scopeStatus);
                return false;
            }
            finally
            {
                loadingScopes = false;
            }
        }

        private void ToggleControl(object sender, RoutedEventArgs e)
        {
            if (!runtime.ToggleControl())
            {
                controlStatus.Text = "未能发送本机控制命令，请重试。";
                Notify(controlStatus);
            }
        }

        private void ToggleAddress(object sender, RoutedEventArgs e)
        {
            if (revealed)
            {
                HideAddress();
                return;
            }

            try
            {
                if (FullAccess)
                {
                    if (fullAccessTunnelStatus != FullAccessTunnelState.Connected ||
                        String.IsNullOrEmpty(fullAccessPublicAddress))
                        throw new InvalidOperationException("尚未检测到可用的完全访问公网入口。");
                    address.Text = fullAccessPublicAddress;
                }
                else
                {
                    address.Text = runtime.ReadPublicUrl();
                }
                revealed = true;
                address.Visibility = Visibility.Visible;
                Find<TextBlock>("AddressMask").Visibility = Visibility.Collapsed;
                Find<TextBlock>("RevealLabel").Text = "隐藏地址";
                AutomationProperties.SetName(reveal, "隐藏完整 MCP 地址");
                FitLayout();
                address.Focus();
            }
            catch (InvalidOperationException error)
            {
                ShowAddressError(error.Message);
            }
        }

        private void ShowAuthorizationSettings(object sender, RoutedEventArgs e)
        {
            if (runtime.Root == null)
                return;
            if (authorizationDialog != null)
            {
                authorizationDialog.Activate();
                return;
            }
            authorizationDialog = new AuthorizationSettingsWindow(window, runtime.Root);
            try
            {
                authorizationDialog.ShowDialog();
            }
            finally
            {
                authorizationDialog = null;
                RefreshAuthorizationLabel();
                authorization.Focus();
            }
        }

        private void RefreshAuthorizationLabel()
        {
            authorization.IsEnabled = runtime.Root != null;
            if (runtime.Root == null)
                return;
            try
            {
                var preference = new AuthorizationPreferencesStore(runtime.Root).Read();
                authorization.ToolTip = preference.Mode == "session"
                    ? "新授权对本次会话有效"
                    : "新授权有效 " + preference.Minutes + " 分钟";
            }
            catch (Exception error)
            {
                if (!AuthorizationPreferencesStore.IsPreferenceError(error))
                    throw;
                authorization.ToolTip = "打开桌面授权设置";
            }
        }

        private void HideAddress()
        {
            var hadFocus = address.IsKeyboardFocusWithin;
            revealed = false;
            address.Clear();
            address.Visibility = Visibility.Collapsed;
            Find<TextBlock>("AddressMask").Visibility = Visibility.Visible;
            Find<TextBlock>("RevealLabel").Text = "显示地址";
            AutomationProperties.SetName(reveal, "显示完整 MCP 地址");
            FitLayout();
            if (hadFocus && window.IsActive)
                reveal.Focus();
        }

        private void CopyAddress(object sender, RoutedEventArgs e)
        {
            try
            {
                if (FullAccess)
                {
                    if (fullAccessTunnelStatus != FullAccessTunnelState.Connected ||
                        String.IsNullOrEmpty(fullAccessPublicAddress))
                        throw new InvalidOperationException("尚未检测到可用的完全访问公网入口。");
                    CopyAddressText(fullAccessPublicAddress);
                }
                else
                {
                    runtime.CopyPublicUrl();
                }
                Find<TextBlock>("CopyLabel").Text = "已复制";
                Find<Path>("CopyIcon").Data = Geometry.Parse(CheckShape);
                addressFeedback.Text = FullAccess
                    ? "已复制公网地址。连接器仍需本次启动生成的一次性 Bearer 凭据。"
                    : "已复制。可直接粘贴到 Gemini。";
                addressFeedback.Foreground = OnlineInk;
                Notify(addressFeedback);
                feedbackTimer.Stop();
                feedbackTimer.Start();
                PulseCopy();
            }
            catch (InvalidOperationException error)
            {
                ShowAddressError(error.Message);
            }
        }

        private void PulseCopy()
        {
            if (!SystemParameters.ClientAreaAnimation)
                return;
            var pop = new DoubleAnimation(0.93, 1.0, new Duration(TimeSpan.FromMilliseconds(220)))
            {
                EasingFunction = new CubicEase { EasingMode = EasingMode.EaseOut }
            };
            copyScale.BeginAnimation(ScaleTransform.ScaleXProperty, pop);
            copyScale.BeginAnimation(ScaleTransform.ScaleYProperty, pop);
        }

        private void CopyRevealedAddress(object sender, ExecutedRoutedEventArgs e)
        {
            if (e.Command != ApplicationCommands.Copy)
                return;
            e.Handled = true;
            CopyAddress(sender, e);
        }

        private void ResetCopyFeedback()
        {
            feedbackTimer.Stop();
            Find<TextBlock>("CopyLabel").Text = "复制地址";
            Find<Path>("CopyIcon").Data = Geometry.Parse(CopyShape);
            addressFeedback.Text = FullAccess
                ? "远程接入需为该实例另配独立 HTTPS 转发入口。"
                : runtime.HasUrl ? AddressNotice : "完成公网配置后即可获取地址。";
            addressFeedback.Foreground = Muted;
        }

        private void ShowAddressError(string message)
        {
            ResetCopyFeedback();
            addressFeedback.Text = message;
            addressFeedback.Foreground = ErrorInk;
            Notify(addressFeedback);
        }

        private void UpdateView()
        {
            var full = FullAccess;
            if (full != lastFull)
                ApplyMode(animate: false);

            if (full)
                UpdateFullAccessView();
            else
                UpdateSafeView();

            UpdateModeControls();
            UpdateAddressControls();
        }

        private void UpdateSafeView()
        {
            var state = runtime.Mode;
            string stateText;
            string detail;
            string tunnelText;
            string badgeColor;
            string dotColor;
            double signal;
            switch (state)
            {
                case LauncherMode.Starting:
                    stateText = "正在启动"; detail = "正在启动本机 MCP 服务。"; tunnelText = "未连接";
                    badgeColor = "#445B41"; dotColor = "#E1CC84"; signal = 0.14; break;
                case LauncherMode.Connecting:
                    stateText = "正在连接"; detail = "本机服务已启动，正在验证公网入口。"; tunnelText = "连接中";
                    badgeColor = "#445B41"; dotColor = "#E1CC84"; signal = 0.55; break;
                case LauncherMode.Online:
                    stateText = "已连接"; detail = "Gemini 现在可以通过公网地址连接这台电脑。"; tunnelText = "已连接";
                    badgeColor = "#335B3E"; dotColor = "#DCFC92"; signal = 1; break;
                case LauncherMode.Reconnecting:
                    if (runtime.Reason == "gateway-check")
                    {
                        stateText = "重新验证"; detail = "公网入口暂时不可用，正在重新验证连接。"; tunnelText = "验证中";
                    }
                    else
                    {
                        stateText = "正在重连"; detail = "本机服务仍在运行，公网隧道会自动重连。"; tunnelText = "重连中";
                    }
                    badgeColor = "#445B41"; dotColor = "#E1CC84"; signal = 0.37; break;
                case LauncherMode.Stopping:
                    stateText = "正在停止"; detail = "正在关闭本机服务和公网隧道。"; tunnelText = "断开中";
                    badgeColor = "#3C554B"; dotColor = "#B7C8B6"; signal = 0.11; break;
                case LauncherMode.Faulted:
                    stateText = "启动失败"; detail = Explain(runtime.Reason); tunnelText = "未连接";
                    badgeColor = "#604D3D"; dotColor = "#F1BBAB"; signal = 0; break;
                default:
                    stateText = "未运行";
                    detail = runtime.CanStart ? "启动后，Gemini 可通过专用隧道连接这台电脑。" : Explain("missing-config");
                    tunnelText = "未连接";
                    badgeColor = "#315648"; dotColor = "#B4C9B7"; signal = 0; break;
            }

            if (runtime.ObservingExternal)
            {
                if (state == LauncherMode.Online)
                    detail = "本机服务和公网入口已验证。服务由另一个启动器管理。";
                else if (state == LauncherMode.Stopping)
                    detail = "正在结束连接监控。";
            }

            heroState.Text = stateText;
            description.Text = detail;
            badgeTone.To(badgeColor, animate: true);
            dotTone.To(dotColor, animate: true);

            var local = Find<TextBlock>("LocalState");
            local.Text = runtime.LocalReady ? "运行中" : state == LauncherMode.Starting ? "启动中" : "未运行";
            local.Foreground = runtime.LocalReady ? OnlineInk : state == LauncherMode.Starting ? PendingInk : Muted;
            var tunnel = Find<TextBlock>("TunnelState");
            tunnel.Text = tunnelText;
            tunnel.Foreground = state == LauncherMode.Online ? OnlineInk :
                state == LauncherMode.Connecting || state == LauncherMode.Reconnecting ? PendingInk : Muted;

            var idle = state == LauncherMode.Idle || state == LauncherMode.Faulted;
            var actionLabel = state == LauncherMode.Stopping ? "正在停止" :
                idle ? "启动 MCP" : runtime.ObservingExternal ? "结束监控" : "停止 MCP";
            Find<TextBlock>("ActionLabel").Text = actionLabel;
            AutomationProperties.SetName(action, actionLabel);
            Find<Path>("ActionIcon").Data = Geometry.Parse(idle ? PlayShape : StopShape);
            actionBackground.To(idle ? "#E0F2A3" : "#E9ECE0", animate: true);
            action.IsEnabled = !closing && state != LauncherMode.Stopping && (!idle || runtime.CanStart);

            UpdateControlActivity();

            if (lastMode != state)
            {
                route.ShowSignal(signal);
                Notify(heroState);
                UpdateConnectorStatus();
            }
            lastMode = state;
            UpdateBreathing(state == LauncherMode.Online);
        }

        private void UpdateFullAccessView()
        {
            var state = fullAccess.Mode;
            var externalListener = state == FullAccessMode.Idle && fullAccess.IsPortListening;
            if (state == FullAccessMode.Running)
            {
                if (!fullAccessTunnelTimer.IsEnabled)
                {
                    fullAccessTunnelStatus = FullAccessTunnelState.Checking;
                    fullAccessTunnelTimer.Start();
                    ProbeFullAccessTunnel(this, EventArgs.Empty);
                }
            }
            else if (fullAccessTunnelTimer.IsEnabled)
            {
                fullAccessTunnelTimer.Stop();
                fullAccessTunnelStatus = runtime.HasUrl
                    ? FullAccessTunnelState.Disconnected : FullAccessTunnelState.Unconfigured;
                fullAccessPublicAddress = null;
            }
            string stateText;
            string detail;
            string badgeColor;
            string dotColor;
            double signal;
            switch (state)
            {
                case FullAccessMode.Launching:
                    stateText = "等待本机确认"; detail = "请在弹出的控制台窗口与本机对话框中完成确认。";
                    badgeColor = "#6E441A"; dotColor = "#FFC46B"; signal = 0.4; break;
                case FullAccessMode.Running:
                    stateText = "完全访问运行中";
                    detail = fullAccessTunnelStatus == FullAccessTunnelState.Connected
                        ? "完全访问使用 " + fullAccess.LocalAddress + "；共用 HTTPS 入口已验证。"
                        : fullAccessTunnelStatus == FullAccessTunnelState.Checking
                            ? "完全访问使用 " + fullAccess.LocalAddress + "；正在检查共用 HTTPS 入口。"
                            : fullAccessTunnelStatus == FullAccessTunnelState.Unconfigured
                                ? "完全访问已在共用回环端口运行；公网状态尚未验证。"
                                : "完全访问已在共用回环端口运行；共用 SSH 隧道当前未连通。";
                    badgeColor = "#7A4A16"; dotColor = "#FFE1B0"; signal = 1; break;
                case FullAccessMode.Stopping:
                    stateText = "正在结束"; detail = "正在结束完全访问服务与它启动的隧道监管器。";
                    badgeColor = "#5A3A20"; dotColor = "#D9B48A"; signal = 0.15; break;
                case FullAccessMode.Faulted:
                    stateText = "未能启动"; detail = ExplainFull(fullAccess.Reason);
                    badgeColor = "#6B2E1E"; dotColor = "#F1BBAB"; signal = 0; break;
                default:
                    if (externalListener)
                    {
                        stateText = "本机服务占用中";
                        detail = fullAccess.LocalAddress + " 已有 MCP 服务监听；当前控制台未启动此实例。";
                        badgeColor = "#7A4A16"; dotColor = "#FFE1B0"; signal = 1;
                    }
                    else
                    {
                        stateText = "未运行";
                        detail = fullAccess.CanStart
                            ? "启动后会在可见控制台窗口中以完全访问模式运行，并要求本机确认。"
                            : "未找到本机 V2 环境。请在已部署的电脑上运行。";
                        badgeColor = "#5E3717"; dotColor = "#D9B48A"; signal = 0;
                    }
                    break;
            }

            heroState.Text = stateText;
            description.Text = detail;
            badgeTone.To(badgeColor, animate: true);
            dotTone.To(dotColor, animate: true);

            var local = Find<TextBlock>("LocalState");
            local.Text = state == FullAccessMode.Running || externalListener ? "运行中" :
                state == FullAccessMode.Launching ? "启动中" :
                state == FullAccessMode.Stopping ? "停止中" :
                state == FullAccessMode.Faulted ? "启动失败" : "未运行";
            local.Foreground = state == FullAccessMode.Running || externalListener ? AmberInk :
                state == FullAccessMode.Launching ? PendingInk :
                state == FullAccessMode.Faulted ? ErrorInk : Muted;

            UpdateFullAccessTunnelView();

            var idle = (state == FullAccessMode.Idle || state == FullAccessMode.Faulted) && !externalListener;
            var actionLabel = state == FullAccessMode.Stopping ? "正在结束" :
                externalListener ? "本机服务占用中" : idle ? "启动完全访问" : "结束完全访问";
            Find<TextBlock>("ActionLabel").Text = actionLabel;
            AutomationProperties.SetName(action, actionLabel);
            Find<Path>("ActionIcon").Data = Geometry.Parse(idle ? PlayShape : StopShape);
            actionBackground.To(idle ? "#FFC46B" : "#F3E3CB", animate: true);
            action.IsEnabled = !closing && !externalListener && state != FullAccessMode.Stopping && (!idle || fullAccess.CanStart);

            control.Visibility = Visibility.Collapsed;
            controlStatus.Visibility = Visibility.Collapsed;
            connectorStatus.Text = "完全访问直接使用共用 MCP 服务地址。";

            if (lastFullMode != state)
            {
                route.ShowSignal(signal);
                Notify(heroState);
            }
            lastFullMode = state;
            UpdateBreathing(state == FullAccessMode.Running);
        }

        private void UpdateModeControls()
        {
            var running = AnythingRunning;
            var locked = running || closing;
            safeModeButton.IsEnabled = !locked;
            fullModeButton.IsEnabled = !locked;
            var tip = locked ? "停止服务后可切换模式" : "切换后点击启动生效";
            safeModeButton.ToolTip = tip;
            fullModeButton.ToolTip = tip;
            AutomationProperties.SetHelpText(safeModeButton, tip);
            AutomationProperties.SetHelpText(fullModeButton, tip);

            var status = Find<TextBlock>("ModeStatus");
            status.Foreground = Muted;
            if (running)
                status.Text = "运行中不可切换模式。停止服务后可切换。";
            else if (FullAccess)
                status.Text = "完全访问与安全日常共用 " + fullAccess.LocalAddress + " 和 " + fullAccess.TunnelDisplay + "。";
            else
                status.Text = "安全日常使用 " + fullAccess.LocalAddress + " 与现有公网隧道。";

            scopeOnly.IsEnabled = !FullAccess && !running && runtime.Root != null && !closing;
            scopeChecks.IsEnabled = scopeOnly.IsEnabled && scopeOnly.IsChecked == true;
            scopeOnly.Visibility = FullAccess ? Visibility.Collapsed : Visibility.Visible;
            scopeChecks.Visibility = FullAccess ? Visibility.Collapsed : Visibility.Visible;
            if (FullAccess)
            {
                scopeStatus.Foreground = Muted;
                scopeStatus.Text = "完全访问使用独立启动设置与本机确认，不读取本机 config.toml 的权限范围。";
                scopeStatusReplaced = true;
            }
            else if (scopeStatusReplaced)
            {
                scopeStatusReplaced = false;
                if (runtime.Root != null && scopeOptions.Count > 0)
                    UpdateApprovalSettings(save: false);
                else
                    scopeStatus.Text = "找到本机 V2 环境后可选择权限。";
            }
        }

        private void UpdateAddressControls()
        {
            var available = FullAccess
                ? fullAccessTunnelStatus == FullAccessTunnelState.Connected &&
                    !String.IsNullOrEmpty(fullAccessPublicAddress)
                : runtime.HasUrl;
            reveal.IsEnabled = available;
            copy.IsEnabled = available;
            if (FullAccess && revealed && !available)
                HideAddress();
            if (!feedbackTimer.IsEnabled)
            {
                if (FullAccess)
                {
                    addressFeedback.Text = fullAccessTunnelStatus == FullAccessTunnelState.Connected
                        ? "公网入口已验证。仍需使用本次完全访问启动时生成的一次性 Bearer 凭据。"
                        : fullAccessTunnelStatus == FullAccessTunnelState.Checking
                            ? "正在探测公网入口；按需隧道启动后会自动更新此状态。"
                            : fullAccessTunnelStatus == FullAccessTunnelState.Unconfigured
                                ? "未找到共用 SSH 入口配置。"
                                : "尚未检测到共用 SSH 隧道；完全访问启动后会自动复用 V2 入口。";
                }
                else
                {
                    addressFeedback.Text = runtime.HasUrl ? AddressNotice : "完成公网配置后即可获取地址。";
                }
                addressFeedback.Foreground = Muted;
            }
        }

        private void ProbeFullAccessTunnel(object sender, EventArgs e)
        {
            if (!FullAccess || closing || Interlocked.CompareExchange(ref fullAccessProbeInProgress, 1, 0) != 0)
                return;

            Task.Run(() =>
            {
                try { return fullAccessTunnelMonitor.Probe(runtime.ReadPublicUrl()); }
                catch (InvalidOperationException)
                {
                    return new FullAccessTunnelProbeResult(FullAccessTunnelState.Unconfigured, null);
                }
            }).ContinueWith(task =>
            {
                var result = task.Status == TaskStatus.RanToCompletion
                    ? task.Result
                    : new FullAccessTunnelProbeResult(FullAccessTunnelState.Disconnected, null);

                if (window.Dispatcher.HasShutdownStarted || window.Dispatcher.HasShutdownFinished)
                {
                    Interlocked.Exchange(ref fullAccessProbeInProgress, 0);
                    return;
                }

                window.Dispatcher.BeginInvoke(DispatcherPriority.Background, new Action(delegate
                {
                    Interlocked.Exchange(ref fullAccessProbeInProgress, 0);
                    if (closing || !FullAccess)
                        return;

                    fullAccessTunnelStatus = result.State;
                    fullAccessPublicAddress = result.Address;
                    if (revealed && fullAccessTunnelStatus != FullAccessTunnelState.Connected)
                        HideAddress();
                    UpdateFullAccessView();
                    UpdateAddressControls();
                }));
            });
        }

        private void UpdateFullAccessTunnelView()
        {
            var tunnel = Find<TextBlock>("TunnelState");
            var tunnelAddress = Find<TextBlock>("TunnelAddress");
            var mask = Find<TextBlock>("AddressMask");
            var hint = Find<TextBlock>("AddressHint");

            switch (fullAccessTunnelStatus)
            {
                case FullAccessTunnelState.Connected:
                    tunnel.Text = "已连接";
                    tunnel.Foreground = OnlineInk;
                    tunnelAddress.Text = "HTTPS · 共用 MCP 地址";
                    mask.Text = "公网入口已验证";
                    hint.Text = "共用 HTTPS 入口已验证，可显示或复制地址。";
                    break;
                case FullAccessTunnelState.Checking:
                    tunnel.Text = "检查中";
                    tunnel.Foreground = PendingInk;
                    tunnelAddress.Text = "HTTPS · 共用 MCP 地址";
                    mask.Text = "正在检查公网入口";
                    hint.Text = "正在检查共用 HTTPS 入口。";
                    break;
                case FullAccessTunnelState.Unconfigured:
                    tunnel.Text = "未配置";
                    tunnel.Foreground = Muted;
                    tunnelAddress.Text = "未配置";
                    mask.Text = "尚未配置公网入口";
                    hint.Text = "未找到共用 HTTPS 入口配置。";
                    break;
                default:
                    tunnel.Text = "未连接";
                    tunnel.Foreground = Muted;
                    tunnelAddress.Text = "HTTPS · 共用 MCP 地址";
                    mask.Text = "等待按需隧道";
                    hint.Text = "完全访问启动后自动复用 V2 SSH 隧道；停止服务会关闭本次隧道监管器。";
                    break;
            }
        }

        private static void CopyAddressText(string value)
        {
            try
            {
                using (var privacyMarker = new System.IO.MemoryStream(new byte[] { 1 }))
                {
                    var data = new DataObject();
                    data.SetData(DataFormats.UnicodeText, value, false);
                    data.SetData("ExcludeClipboardContentFromMonitorProcessing", privacyMarker, false);
                    Clipboard.SetDataObject(data, true);
                }
            }
            catch (ExternalException error)
            {
                throw new InvalidOperationException("无法访问剪贴板，请重试。", error);
            }
        }

        private void UpdateBreathing(bool active)
        {
            if (!SystemParameters.ClientAreaAnimation || active == breathingActive)
                return;
            breathingActive = active;
            if (active)
            {
                breathing.Begin(statusDot);
            }
            else
            {
                breathing.Stop(statusDot);
                statusDot.Opacity = 1;
            }
        }

        private void UpdateConnectorStatus()
        {
            if (FullAccess)
                return;
            var text = runtime.ReadConnectorStatus();
            if (connectorStatus.Text != text)
                connectorStatus.Text = text;
        }

        private void UpdateControlActivity()
        {
            var visible = runtime.LocalReady && runtime.Mode != LauncherMode.Stopping;
            control.Visibility = visible ? Visibility.Visible : Visibility.Collapsed;
            controlStatus.Visibility = control.Visibility;
            control.IsEnabled = !closing && runtime.CanToggleControl;
            var label = "暂停控制";
            var text = "正在连接本机控制服务";
            switch (runtime.Activity)
            {
                case ControlActivity.Active:
                    text = "正在使用电脑";
                    break;
                case ControlActivity.Idle:
                    text = "等待电脑操作";
                    break;
                case ControlActivity.Pausing:
                    label = "正在暂停";
                    text = "已拦截新操作，正在等待当前操作结束。";
                    break;
                case ControlActivity.Paused:
                    label = "继续控制";
                    text = "控制已暂停。你可以操作电脑，MCP 保持运行。";
                    break;
                case ControlActivity.Emergency:
                    text = "已紧急停止。重启 MCP 后可恢复控制。";
                    break;
            }
            if (!string.IsNullOrEmpty(runtime.ControlTarget))
                text += " · 当前目标 " + runtime.ControlTarget;
            Find<TextBlock>("ControlLabel").Text = label;
            AutomationProperties.SetName(control, label);
            if (controlStatus.Text != text)
            {
                controlStatus.Text = text;
                if (visible)
                    Notify(controlStatus);
            }
        }

        private string Explain(string reason)
        {
            switch (reason)
            {
                case "missing-config": return "未找到本机 V2 环境或公网配置。请在已部署的电脑上运行。";
                case "port-busy": return "端口 " + fullAccess.LocalAddress + " 已被使用。关闭占用它的程序后再试。";
                case "already-running": return "已有 V2 启动器正在运行。请先停止它。";
                case "backend-exited": return "本机 MCP 服务已退出。请重新启动。";
                case "ssh-failed": return "未能连接公网隧道。请检查网络后重试。";
                case "gateway-check": return "公网入口暂不可用。请检查网络或远端状态。";
                case "backend-timeout": return "本机服务启动超时。请检查 " + fullAccess.LocalAddress + " 后重试。";
                case "job-failed": return "Windows 无法建立进程清理保护。请从桌面重新打开。";
                case "shutdown-timeout": return "关停未在预计时间内确认。请关闭窗口后重试。";
                default: return "MCP 未能启动。请检查本机配置后重试。";
            }
        }

        private string ExplainFull(string reason)
        {
            switch (reason)
            {
                case "missing-config": return "未找到本机 V2 环境。请在已部署的电脑上运行。";
                case "elevated": return "控制台以管理员身份运行，完全访问要求非提权会话。请以普通用户重新打开。";
                case "port-busy": return "端口 " + fullAccess.LocalAddress + " 已被占用。请先停止占用它的 MCP 服务。";
                case "start-failed": return "未能打开控制台窗口。请检查系统后重试。";
                case "gates": return "实例在启动前被拒绝。请确认 Windows 默认终端为 Windows Console Host，并在本机对话框中完成确认。";
                case "exited": return "完全访问服务已退出。请查看控制台窗口中的提示后重试。";
                default: return "完全访问实例未能启动。";
            }
        }

        private static void Notify(UIElement element)
        {
            var peer = UIElementAutomationPeer.FromElement(element);
            if (peer != null)
                peer.RaiseAutomationEvent(AutomationEvents.LiveRegionChanged);
        }

        private void OnKeyDown(object sender, KeyEventArgs e)
        {
            if (e.Key == Key.Escape && revealed)
            {
                HideAddress();
                e.Handled = true;
            }
        }

        private async void OnClosing(object sender, CancelEventArgs e)
        {
            var safeIdle = runtime.Mode == LauncherMode.Idle || runtime.Mode == LauncherMode.Faulted;
            if (closeApproved || (safeIdle && !fullAccess.IsRunning))
                return;
            e.Cancel = true;
            if (closing)
                return;
            closing = true;
            UpdateView();
            if (!safeIdle)
                await runtime.StopAsync();
            if (fullAccess.IsRunning)
                await fullAccess.StopAsync();
            closeApproved = true;
            window.Close();
        }

        private void UpdateMaximizeIcon()
        {
            var restore = window.WindowState == WindowState.Maximized;
            Find<Path>("MaximizeIcon").Data = Geometry.Parse(restore ? "M 2,3 H 9 V 10 H 2 Z M 4,2 V 1 H 11 V 8 H 10" : "M 1,1 H 11 V 10 H 1 Z");
            var button = Find<Button>("MaximizeButton");
            button.ToolTip = restore ? "还原" : "最大化";
            AutomationProperties.SetName(button, restore ? "还原窗口" : "最大化");
        }

        private void UseSystemCorners()
        {
            const int windowCornerPreference = 33;
            var rounded = 2;
            try { DwmSetWindowAttribute(new WindowInteropHelper(window).Handle, windowCornerPreference, ref rounded, sizeof(int)); }
            catch (DllNotFoundException) { }
            catch (EntryPointNotFoundException) { }
        }

        [DllImport("dwmapi.dll")]
        private static extern int DwmSetWindowAttribute(IntPtr handle, int attribute, ref int value, int size);
    }

    internal static class Paint
    {
        internal static SolidColorBrush Brush(string hexadecimal)
        {
            var color = (Color)ColorConverter.ConvertFromString(hexadecimal);
            var brush = new SolidColorBrush(color);
            brush.Freeze();
            return brush;
        }
    }
}
