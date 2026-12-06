using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Net;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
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
            if (args.Length > 0 && args[0] == TemplateMatcher.FindCommand)
                return TemplateMatcher.RunCli(args);
            if (args.Length > 0 && args[0] == TemplateMatcher.WorkerCommand)
                return TemplateMatcher.RunWorker();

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
                MessageBox.Show(I18n.T("app.load_error_body"), I18n.T("app.load_error_title"),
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
        private static string AddressNotice { get { return I18n.T("address.notice"); } }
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
        private readonly UpdateManager updateManager;
        private readonly RouteDrawing route;
        private readonly DispatcherTimer feedbackTimer;
        private readonly DispatcherTimer connectorTimer;
        private readonly DispatcherTimer fullAccessTunnelTimer;
        private readonly DispatcherTimer updateCheckTimer;
        private readonly Button action;
        private readonly Button control;
        private readonly Button reveal;
        private readonly Button copy;
        private readonly Button authorization;
        private readonly Button updateButton;
        private readonly TextBlock updateLabel;
        private readonly ComboBox languageSelector;
        private readonly Button safeModeButton;
        private readonly Button fullModeButton;
        private readonly TextBlock heroState;
        private readonly TextBlock description;
        private readonly TextBlock controlStatus;
        private readonly TextBlock connectorStatus;
        private readonly TextBlock coordinationTitle;
        private readonly TextBlock coordinationSummary;
        private readonly TextBlock coordinationDetails;
        private readonly Button releaseAllLocksButton;
        private readonly Button cancelAllDispatchesButton;
        private readonly DispatcherTimer coordinationTimer;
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
        private bool updateInProgress;
        private bool updatingLanguageSelection;
        private int coordinationProbeInProgress;
        private string coordinationFeedbackOverride;
        private DateTime coordinationFeedbackUntil;

        internal DesktopView(Window window)
        {
            this.window = window;
            runtime = new RuntimeController(window.Dispatcher);
            fullAccess = new FullAccessController(window.Dispatcher, runtime.Root);
            fullAccessTunnelMonitor = new FullAccessTunnelMonitor();
            updateManager = new UpdateManager(runtime.Root);
            action = Find<Button>("ActionButton");
            control = Find<Button>("ControlButton");
            reveal = Find<Button>("RevealButton");
            copy = Find<Button>("CopyButton");
            authorization = Find<Button>("AuthorizationButton");
            updateButton = Find<Button>("UpdateButton");
            updateLabel = Find<TextBlock>("UpdateLabel");
            languageSelector = Find<ComboBox>("LanguageSelector");
            safeModeButton = Find<Button>("SafeModeButton");
            fullModeButton = Find<Button>("FullModeButton");
            modeSwitchHost = Find<Border>("ModeSwitchHost");
            modeThumbTransform = Find<TranslateTransform>("ModeThumbTransform");
            heroState = Find<TextBlock>("HeroState");
            description = Find<TextBlock>("HeroDescription");
            controlStatus = Find<TextBlock>("ControlStatus");
            connectorStatus = Find<TextBlock>("ConnectorStatus");
            coordinationTitle = Find<TextBlock>("CoordinationTitle");
            coordinationSummary = Find<TextBlock>("CoordinationSummary");
            coordinationDetails = Find<TextBlock>("CoordinationDetails");
            releaseAllLocksButton = Find<Button>("ReleaseAllLocksButton");
            cancelAllDispatchesButton = Find<Button>("CancelAllDispatchesButton");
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
            coordinationTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(2) };
            coordinationTimer.Tick += delegate { RefreshCoordinationStatusAsync(); };
            fullAccessTunnelTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(5) };
            fullAccessTunnelTimer.Tick += ProbeFullAccessTunnel;
            updateCheckTimer = new DispatcherTimer { Interval = TimeSpan.FromHours(24) };
            updateCheckTimer.Tick += delegate { updateManager.CheckSilentAsync(); };

            InitializeLanguageSelector();
            InitializeApprovalScopes();
            LoadMode();
            ApplyMode(animate: false);

            action.Click += ToggleConnection;
            control.Click += ToggleControl;
            reveal.Click += ToggleAddress;
            copy.Click += CopyAddress;
            authorization.Click += ShowAuthorizationSettings;
            updateButton.Click += HandleUpdateClick;
            releaseAllLocksButton.Click += ReleaseAllHubLocks;
            cancelAllDispatchesButton.Click += CancelAllHubDispatches;
            updateManager.Updated += delegate
            {
                if (!window.Dispatcher.HasShutdownStarted && !window.Dispatcher.HasShutdownFinished)
                    window.Dispatcher.BeginInvoke(DispatcherPriority.Background, new Action(RefreshUpdateButton));
            };
            safeModeButton.Click += delegate { SelectMode(ConsoleModeStore.SafeMode); };
            fullModeButton.Click += delegate { SelectMode(ConsoleModeStore.FullAccessMode); };
            modeSwitchHost.SizeChanged += delegate { AnimateThumb(FullAccess, animate: false); };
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
                I18n.Changed -= OnLanguageChanged;
                feedbackTimer.Stop();
                connectorTimer.Stop();
                coordinationTimer.Stop();
                fullAccessTunnelTimer.Stop();
                updateCheckTimer.Stop();
                if (breathingActive)
                    breathing.Stop(statusDot);
                route.Dispose();
                fullAccess.Dispose();
                runtime.Dispose();
            };
            window.SizeChanged += delegate { FitLayout(); };
            runtime.Changed += delegate { UpdateView(); };
            fullAccess.Changed += delegate { UpdateView(); };

            ApplyLanguage();
            UpdateView();
            connectorTimer.Start();
            coordinationTimer.Start();
            RefreshCoordinationStatusAsync();
            RefreshAuthorizationLabel();
            RefreshUpdateButton();
            updateCheckTimer.Start();
            updateManager.CheckSilentAsync();
            FitLayout();
        }

        private void InitializeLanguageSelector()
        {
            if (languageSelector == null)
                return;
            languageSelector.ItemsSource = I18n.SupportedLocales;
            SelectLanguageInDropdown(I18n.CurrentLocale);
            languageSelector.SelectionChanged += OnLanguageSelectionChanged;
            I18n.Changed += OnLanguageChanged;
        }

        private void SelectLanguageInDropdown(string locale)
        {
            if (languageSelector == null)
                return;
            updatingLanguageSelection = true;
            try
            {
                for (var i = 0; i < I18n.SupportedLocales.Length; i++)
                {
                    if (string.Equals(I18n.SupportedLocales[i].Code, locale, StringComparison.OrdinalIgnoreCase))
                    {
                        languageSelector.SelectedIndex = i;
                        return;
                    }
                }
            }
            finally
            {
                updatingLanguageSelection = false;
            }
        }

        private void OnLanguageSelectionChanged(object sender, SelectionChangedEventArgs e)
        {
            if (updatingLanguageSelection || languageSelector == null)
                return;
            var selected = languageSelector.SelectedItem as LocaleOption;
            if (selected != null)
                I18n.SetLocale(selected.Code, true);
        }

        private void OnLanguageChanged(object sender, EventArgs e)
        {
            if (window.Dispatcher.HasShutdownStarted || window.Dispatcher.HasShutdownFinished)
                return;
            window.Dispatcher.BeginInvoke(DispatcherPriority.Normal, new Action(delegate
            {
                SelectLanguageInDropdown(I18n.CurrentLocale);
                ApplyLanguage();
                ApplyMode(animate: false);
                UpdateView();
                UpdateConnectorStatus();
                RefreshCoordinationStatusAsync();
                RefreshAuthorizationLabel();
                RefreshUpdateButton();
                FitLayout();
                window.Dispatcher.BeginInvoke(DispatcherPriority.Loaded, new Action(delegate
                {
                    AnimateThumb(FullAccess, animate: false);
                }));
            }));
        }

        private void ApplyLanguage()
        {
            window.Title = I18n.T("app.window_title");
            Find<TextBlock>("HeaderSubtitle").Text = I18n.T("app.subtitle");
            Find<TextBlock>("FullAccessNoticeTitle").Text = I18n.T("mode.banner_title");
            Find<TextBlock>("FullAccessNoticeText").Text = I18n.T("mode.banner_body");
            Find<TextBlock>("AddressTitle").Text = I18n.T("address.title");
            AutomationProperties.SetName(address, I18n.T("address.box_name"));
            Find<TextBlock>("ConnectorTitle").Text = I18n.T("connector.title");
            coordinationTitle.Text = I18n.T("coord.title");
            Find<TextBlock>("ReleaseAllLocksLabel").Text = I18n.T("coord.release_locks");
            AutomationProperties.SetName(releaseAllLocksButton, I18n.T("coord.release_locks_name"));
            Find<TextBlock>("CancelAllDispatchesLabel").Text = I18n.T("coord.cancel_dispatches");
            AutomationProperties.SetName(cancelAllDispatchesButton, I18n.T("coord.cancel_dispatches_name"));
            Find<TextBlock>("ModeTitle").Text = I18n.T("mode.section_title");
            Find<TextBlock>("SafeModeLabel").Text = I18n.T("mode.safe");
            AutomationProperties.SetName(safeModeButton, I18n.T("mode.safe_name"));
            Find<TextBlock>("FullModeLabel").Text = I18n.T("mode.full");
            AutomationProperties.SetName(fullModeButton, I18n.T("mode.full_name"));
            Find<TextBlock>("ScopeTitle").Text = I18n.T("scope.title");
            Find<TextBlock>("SilentPromptLabel").Text = I18n.T("scope.silent_prompts");
            AutomationProperties.SetName(scopeOnly, I18n.T("scope.silent_prompts"));
            Find<TextBlock>("AuthorizationLabel").Text = I18n.T("auth.btn.label");
            AutomationProperties.SetName(authorization, I18n.T("auth.btn.name"));
            AutomationProperties.SetName(updateButton, I18n.T("update.name"));
            if (languageSelector != null)
            {
                languageSelector.ToolTip = I18n.T("app.lang_tooltip");
                AutomationProperties.SetName(languageSelector, I18n.T("app.lang_name"));
            }
            var minimize = Find<Button>("MinimizeButton");
            minimize.ToolTip = I18n.T("app.minimize");
            AutomationProperties.SetName(minimize, I18n.T("app.minimize"));
            var close = Find<Button>("CloseButton");
            close.ToolTip = I18n.T("app.close_window");
            AutomationProperties.SetName(close, I18n.T("app.close_window"));
            UpdateMaximizeIcon();

            Find<TextBlock>("RevealLabel").Text = revealed ? I18n.T("address.hide") : I18n.T("address.reveal");
            AutomationProperties.SetName(reveal, revealed ? I18n.T("address.hide_name") : I18n.T("address.reveal_name"));
            AutomationProperties.SetName(copy, I18n.T("address.copy_name"));
            if (!feedbackTimer.IsEnabled)
                Find<TextBlock>("CopyLabel").Text = I18n.T("address.copy");

            foreach (var scope in ApprovalScopeSettingsStore.Scopes)
            {
                ToggleButton chip;
                if (scopeOptions.TryGetValue(scope.Key, out chip))
                {
                    chip.Content = scope.Value;
                    AutomationProperties.SetName(chip, scope.Value);
                }
            }
            if (!FullAccess)
            {
                scopeStatus.Foreground = Muted;
                scopeStatus.Text = runtime.Root == null ? I18n.T("scope.no_env") : I18n.T("scope.save_hint");
            }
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
                Find<TextBlock>("ModeStatus").Text = I18n.T("mode.status_stop_first");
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
                    Find<TextBlock>("ModeStatus").Text = I18n.T("mode.status_save_failed");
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

            Find<TextBlock>("HeaderModeText").Text = full ? I18n.T("mode.full") : I18n.T("mode.safe");
            Find<TextBlock>("HeaderModeText").Foreground = Paint.Brush(full ? "#8A4A12" : "#28503F");
            Find<TextBlock>("HeroModeText").Text = full ? I18n.T("mode.full_dev") : I18n.T("mode.safe");
            Find<TextBlock>("HeroModeText").Foreground = Paint.Brush(full ? "#FFD9A0" : "#CFE3D4");
            Find<TextBlock>("HeroTitle").Text = full ? I18n.T("hero.title_full") : I18n.T("hero.title_safe");
            Find<Border>("FullAccessNotice").Visibility = full ? Visibility.Visible : Visibility.Collapsed;
            Find<TextBlock>("SafeModeLabel").Foreground = full ? Muted : Paint.Brush("#1E322B");
            Find<TextBlock>("FullModeLabel").Foreground = full ? Paint.Brush("#5A2E0C") : Muted;
            Find<TextBlock>("SafeModeLabel").FontWeight = full ? FontWeights.Normal : FontWeights.SemiBold;
            Find<TextBlock>("FullModeLabel").FontWeight = full ? FontWeights.SemiBold : FontWeights.Normal;
            Find<TextBlock>("ModeDescription").Text = full
                ? I18n.T("mode.desc_full")
                : I18n.T("mode.desc_safe");
            Find<TextBlock>("LocalLabel").Text = I18n.T("tile.local_label");
            Find<TextBlock>("LocalAddress").Text = fullAccess.LocalAddress;
            Find<TextBlock>("TunnelLabel").Text = I18n.T("tile.tunnel_label");
            Find<TextBlock>("TunnelAddress").Text = fullAccess.TunnelDisplay;
            Find<TextBlock>("AddressHint").Text = full
                ? I18n.T("address.hint_full")
                : I18n.T("address.hint_safe");
            Find<TextBlock>("AddressMask").Text = I18n.T("address.mask_hidden");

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
            var iconOnly = width < 520;
            authorization.Width = iconOnly ? 36 : double.NaN;
            Find<TextBlock>("AuthorizationLabel").Visibility = iconOnly ? Visibility.Collapsed : Visibility.Visible;
            Find<Border>("HeaderModeChip").Visibility = width < 760 ? Visibility.Collapsed : Visibility.Visible;

            var heroContent = Find<StackPanel>("HeroContent");
            heroContent.Margin = compact ? new Thickness(24, 22, 16, 22) : new Thickness(32, 26, 24, 24);
            heroContent.MaxWidth = tight ? Math.Max(220, width - 90) : compact ? 420 : 520;
            Find<TextBlock>("HeroTitle").FontSize = width < 420 ? 28 : compact ? 32 : 36;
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
            var stackSwitch = modeWidth < 460;
            Grid.SetRow(modeSwitchHost, stackSwitch ? 1 : 0);
            Grid.SetColumn(modeSwitchHost, stackSwitch ? 0 : 1);
            Grid.SetColumnSpan(modeSwitchHost, stackSwitch ? 2 : 1);
            modeSwitchHost.Margin = stackSwitch ? new Thickness(0, 10, 0, 0) : new Thickness(0);
            modeSwitchHost.Width = double.NaN;
            modeSwitchHost.UpdateLayout();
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
            var coordinationCard = Find<Border>("CoordinationCard");
            foreach (var element in new FrameworkElement[] { modeCard, scopeCard, addressCard, health, requestCard, coordinationCard })
            {
                var parent = element.Parent as Panel;
                if (parent != null)
                    parent.Children.Remove(element);
            }
            modeCard.Margin = new Thickness(0);
            scopeCard.Margin = new Thickness(0, 12, 0, 0);
            health.Margin = new Thickness(0, 12, 0, 0);
            requestCard.Margin = new Thickness(0, 12, 0, 0);
            coordinationCard.Margin = new Thickness(0, 12, 0, 0);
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
                right.Children.Add(coordinationCard);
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
                left.Children.Add(coordinationCard);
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
                scopeStatus.Text = I18n.T("scope.no_env");
        }

        private void ApprovalSelectionChanged(object sender, RoutedEventArgs e)
        {
            scopeChecks.IsEnabled = scopeOnly.IsChecked == true;
            if (loadingScopes)
                return;
            scopeStatus.Foreground = Muted;
            scopeStatus.Text = I18n.T("scope.save_hint");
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
                scopeStatus.Text = I18n.T("scope.save_hint");
                return true;
            }
            catch (Exception error)
            {
                if (!ApprovalScopeSettingsStore.IsSettingsError(error))
                    throw;
                scopeStatus.Foreground = ErrorInk;
                scopeStatus.Text = save ? I18n.T("scope.save_failed") : I18n.T("scope.load_failed");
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
                controlStatus.Text = I18n.T("control.send_failed");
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
                        throw new InvalidOperationException(I18n.T("address.no_full_entry"));
                    address.Text = fullAccessPublicAddress;
                }
                else
                {
                    address.Text = runtime.ReadPublicUrl();
                }
                revealed = true;
                address.Visibility = Visibility.Visible;
                Find<TextBlock>("AddressMask").Visibility = Visibility.Collapsed;
                Find<TextBlock>("RevealLabel").Text = I18n.T("address.hide");
                AutomationProperties.SetName(reveal, I18n.T("address.hide_name"));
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
                    ? I18n.T("auth.btn.tooltip_session")
                    : I18n.F("auth.btn.tooltip_minutes", preference.Minutes);
            }
            catch (Exception error)
            {
                if (!AuthorizationPreferencesStore.IsPreferenceError(error))
                    throw;
                authorization.ToolTip = I18n.T("auth.btn.tooltip");
            }
        }

        private void HideAddress()
        {
            var hadFocus = address.IsKeyboardFocusWithin;
            revealed = false;
            address.Clear();
            address.Visibility = Visibility.Collapsed;
            Find<TextBlock>("AddressMask").Visibility = Visibility.Visible;
            Find<TextBlock>("RevealLabel").Text = I18n.T("address.reveal");
            AutomationProperties.SetName(reveal, I18n.T("address.reveal_name"));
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
                        throw new InvalidOperationException(I18n.T("address.no_full_entry"));
                    CopyAddressText(fullAccessPublicAddress);
                }
                else
                {
                    runtime.CopyPublicUrl();
                }
                Find<TextBlock>("CopyLabel").Text = I18n.T("address.copied");
                Find<Path>("CopyIcon").Data = Geometry.Parse(CheckShape);
                addressFeedback.Text = FullAccess
                    ? I18n.T("address.copied_full")
                    : I18n.T("address.copied_safe");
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
            Find<TextBlock>("CopyLabel").Text = I18n.T("address.copy");
            Find<Path>("CopyIcon").Data = Geometry.Parse(CopyShape);
            addressFeedback.Text = FullAccess
                ? I18n.T("address.full_separate_entry")
                : runtime.HasUrl ? AddressNotice : I18n.T("address.need_public_config");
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
                    stateText = I18n.T("state.starting"); detail = I18n.T("detail.safe_starting"); tunnelText = I18n.T("state.disconnected");
                    badgeColor = "#445B41"; dotColor = "#E1CC84"; signal = 0.14; break;
                case LauncherMode.Connecting:
                    stateText = I18n.T("state.connecting"); detail = I18n.T("detail.safe_connecting"); tunnelText = I18n.T("state.connecting_short");
                    badgeColor = "#445B41"; dotColor = "#E1CC84"; signal = 0.55; break;
                case LauncherMode.Online:
                    stateText = I18n.T("state.connected"); detail = I18n.T("detail.safe_connected"); tunnelText = I18n.T("state.connected");
                    badgeColor = "#335B3E"; dotColor = "#DCFC92"; signal = 1; break;
                case LauncherMode.Reconnecting:
                    if (runtime.Reason == "gateway-check")
                    {
                        stateText = I18n.T("state.revalidating"); detail = I18n.T("detail.safe_revalidating"); tunnelText = I18n.T("state.revalidating_short");
                    }
                    else
                    {
                        stateText = I18n.T("state.reconnecting"); detail = I18n.T("detail.safe_reconnecting"); tunnelText = I18n.T("state.reconnecting_short");
                    }
                    badgeColor = "#445B41"; dotColor = "#E1CC84"; signal = 0.37; break;
                case LauncherMode.Stopping:
                    stateText = I18n.T("state.stopping"); detail = I18n.T("detail.safe_stopping"); tunnelText = I18n.T("state.disconnecting");
                    badgeColor = "#3C554B"; dotColor = "#B7C8B6"; signal = 0.11; break;
                case LauncherMode.Faulted:
                    stateText = I18n.T("state.failed"); detail = Explain(runtime.Reason); tunnelText = I18n.T("state.disconnected");
                    badgeColor = "#604D3D"; dotColor = "#F1BBAB"; signal = 0; break;
                default:
                    stateText = I18n.T("state.not_running");
                    detail = runtime.CanStart ? I18n.T("detail.safe_idle") : Explain("missing-config");
                    tunnelText = I18n.T("state.disconnected");
                    badgeColor = "#315648"; dotColor = "#B4C9B7"; signal = 0; break;
            }

            if (runtime.ObservingExternal)
            {
                if (state == LauncherMode.Online)
                    detail = I18n.T("detail.safe_external_ready");
                else if (state == LauncherMode.Stopping)
                    detail = I18n.T("detail.safe_external_stopping");
            }

            heroState.Text = stateText;
            description.Text = detail;
            badgeTone.To(badgeColor, animate: true);
            dotTone.To(dotColor, animate: true);

            var local = Find<TextBlock>("LocalState");
            local.Text = runtime.LocalReady ? I18n.T("state.running") : state == LauncherMode.Starting ? I18n.T("state.starting_short") : I18n.T("state.not_running");
            local.Foreground = runtime.LocalReady ? OnlineInk : state == LauncherMode.Starting ? PendingInk : Muted;
            var tunnel = Find<TextBlock>("TunnelState");
            tunnel.Text = tunnelText;
            tunnel.Foreground = state == LauncherMode.Online ? OnlineInk :
                state == LauncherMode.Connecting || state == LauncherMode.Reconnecting ? PendingInk : Muted;

            var idle = state == LauncherMode.Idle || state == LauncherMode.Faulted;
            var actionLabel = state == LauncherMode.Stopping ? I18n.T("action.stopping") :
                idle ? I18n.T("action.start_mcp") : runtime.ObservingExternal ? I18n.T("action.stop_monitor") : I18n.T("action.stop_mcp");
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
                    stateText = I18n.T("state.waiting_confirm"); detail = I18n.T("detail.full_confirm");
                    badgeColor = "#6E441A"; dotColor = "#FFC46B"; signal = 0.4; break;
                case FullAccessMode.Running:
                    stateText = I18n.T("state.full_running");
                    detail = fullAccessTunnelStatus == FullAccessTunnelState.Connected
                        ? I18n.F("detail.full_running_connected", fullAccess.LocalAddress)
                        : fullAccessTunnelStatus == FullAccessTunnelState.Checking
                            ? I18n.F("detail.full_running_checking", fullAccess.LocalAddress)
                            : fullAccessTunnelStatus == FullAccessTunnelState.Unconfigured
                                ? I18n.T("detail.full_running_unconfigured")
                                : I18n.T("detail.full_running_disconnected");
                    badgeColor = "#7A4A16"; dotColor = "#FFE1B0"; signal = 1; break;
                case FullAccessMode.Stopping:
                    stateText = I18n.T("state.ending"); detail = I18n.T("detail.full_stopping");
                    badgeColor = "#5A3A20"; dotColor = "#D9B48A"; signal = 0.15; break;
                case FullAccessMode.Faulted:
                    stateText = I18n.T("state.start_failed"); detail = ExplainFull(fullAccess.Reason);
                    badgeColor = "#6B2E1E"; dotColor = "#F1BBAB"; signal = 0; break;
                default:
                    if (externalListener)
                    {
                        stateText = I18n.T("state.port_occupied");
                        detail = I18n.F("detail.full_port_occupied", fullAccess.LocalAddress);
                        badgeColor = "#7A4A16"; dotColor = "#FFE1B0"; signal = 1;
                    }
                    else
                    {
                        stateText = I18n.T("state.not_running");
                        detail = fullAccess.CanStart
                            ? I18n.T("detail.full_idle")
                            : I18n.T("detail.full_no_env");
                        badgeColor = "#5E3717"; dotColor = "#D9B48A"; signal = 0;
                    }
                    break;
            }

            heroState.Text = stateText;
            description.Text = detail;
            badgeTone.To(badgeColor, animate: true);
            dotTone.To(dotColor, animate: true);

            var local = Find<TextBlock>("LocalState");
            local.Text = state == FullAccessMode.Running || externalListener ? I18n.T("state.running") :
                state == FullAccessMode.Launching ? I18n.T("state.starting_short") :
                state == FullAccessMode.Stopping ? I18n.T("state.stopping_short") :
                state == FullAccessMode.Faulted ? I18n.T("state.failed") : I18n.T("state.not_running");
            local.Foreground = state == FullAccessMode.Running || externalListener ? AmberInk :
                state == FullAccessMode.Launching ? PendingInk :
                state == FullAccessMode.Faulted ? ErrorInk : Muted;

            UpdateFullAccessTunnelView();

            var idle = (state == FullAccessMode.Idle || state == FullAccessMode.Faulted) && !externalListener;
            var actionLabel = state == FullAccessMode.Stopping ? I18n.T("action.stopping_full") :
                externalListener ? I18n.T("state.port_occupied") : idle ? I18n.T("action.start_full") : I18n.T("action.stop_full");
            Find<TextBlock>("ActionLabel").Text = actionLabel;
            AutomationProperties.SetName(action, actionLabel);
            Find<Path>("ActionIcon").Data = Geometry.Parse(idle ? PlayShape : StopShape);
            actionBackground.To(idle ? "#FFC46B" : "#F3E3CB", animate: true);
            action.IsEnabled = !closing && !externalListener && state != FullAccessMode.Stopping && (!idle || fullAccess.CanStart);

            control.Visibility = Visibility.Collapsed;
            controlStatus.Visibility = Visibility.Collapsed;
            connectorStatus.Text = I18n.T("connector.full_shared");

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
            var tip = locked ? I18n.T("mode.tip_locked") : I18n.T("mode.tip_ready");
            safeModeButton.ToolTip = tip;
            fullModeButton.ToolTip = tip;
            AutomationProperties.SetHelpText(safeModeButton, tip);
            AutomationProperties.SetHelpText(fullModeButton, tip);

            var status = Find<TextBlock>("ModeStatus");
            status.Foreground = Muted;
            if (running)
                status.Text = I18n.T("mode.status_locked");
            else if (FullAccess)
                status.Text = I18n.F("mode.status_full_shared", fullAccess.LocalAddress, fullAccess.TunnelDisplay);
            else
                status.Text = I18n.F("mode.status_safe_shared", fullAccess.LocalAddress);

            scopeOnly.IsEnabled = !FullAccess && !running && runtime.Root != null && !closing;
            scopeChecks.IsEnabled = scopeOnly.IsEnabled && scopeOnly.IsChecked == true;
            scopeOnly.Visibility = FullAccess ? Visibility.Collapsed : Visibility.Visible;
            scopeChecks.Visibility = FullAccess ? Visibility.Collapsed : Visibility.Visible;
            if (FullAccess)
            {
                scopeStatus.Foreground = Muted;
                scopeStatus.Text = I18n.T("scope.full_access_note");
                scopeStatusReplaced = true;
            }
            else if (scopeStatusReplaced)
            {
                scopeStatusReplaced = false;
                if (runtime.Root != null && scopeOptions.Count > 0)
                    UpdateApprovalSettings(save: false);
                else
                    scopeStatus.Text = I18n.T("scope.no_env");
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
                        ? I18n.T("address.full_feedback_connected")
                        : fullAccessTunnelStatus == FullAccessTunnelState.Checking
                            ? I18n.T("address.full_feedback_checking")
                            : fullAccessTunnelStatus == FullAccessTunnelState.Unconfigured
                                ? I18n.T("address.full_feedback_unconfigured")
                                : I18n.T("address.full_feedback_disconnected");
                }
                else
                {
                    addressFeedback.Text = runtime.HasUrl ? AddressNotice : I18n.T("address.need_public_config");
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
                    tunnel.Text = I18n.T("state.connected");
                    tunnel.Foreground = OnlineInk;
                    tunnelAddress.Text = I18n.T("tile.tunnel_shared_https");
                    mask.Text = I18n.T("address.mask_full_connected");
                    hint.Text = I18n.T("address.hint_full_connected");
                    break;
                case FullAccessTunnelState.Checking:
                    tunnel.Text = I18n.T("state.checking");
                    tunnel.Foreground = PendingInk;
                    tunnelAddress.Text = I18n.T("tile.tunnel_shared_https");
                    mask.Text = I18n.T("address.mask_full_checking");
                    hint.Text = I18n.T("address.hint_full_checking");
                    break;
                case FullAccessTunnelState.Unconfigured:
                    tunnel.Text = I18n.T("state.unconfigured");
                    tunnel.Foreground = Muted;
                    tunnelAddress.Text = I18n.T("state.unconfigured");
                    mask.Text = I18n.T("address.mask_full_unconfigured");
                    hint.Text = I18n.T("address.hint_full_unconfigured");
                    break;
                default:
                    tunnel.Text = I18n.T("state.disconnected");
                    tunnel.Foreground = Muted;
                    tunnelAddress.Text = I18n.T("tile.tunnel_shared_https");
                    mask.Text = I18n.T("address.mask_full_disconnected");
                    hint.Text = I18n.T("address.hint_full_disconnected");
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
                throw new InvalidOperationException(I18n.T("address.clipboard_error"), error);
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
            var label = I18n.T("control.pause");
            var text = I18n.T("control.connecting");
            switch (runtime.Activity)
            {
                case ControlActivity.Active:
                    text = I18n.T("control.active");
                    break;
                case ControlActivity.Idle:
                    text = I18n.T("control.idle");
                    break;
                case ControlActivity.Pausing:
                    label = I18n.T("control.pausing");
                    text = I18n.T("control.pausing_detail");
                    break;
                case ControlActivity.Paused:
                    label = I18n.T("control.resume");
                    text = I18n.T("control.paused_detail");
                    break;
                case ControlActivity.Emergency:
                    text = I18n.T("control.emergency_stop");
                    break;
            }
            if (!string.IsNullOrEmpty(runtime.ControlTarget))
                text += I18n.F("control.target_suffix", runtime.ControlTarget);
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
                case "missing-config": return I18n.T("explain.safe_missing_config");
                case "port-busy": return I18n.F("explain.safe_port_busy", fullAccess.LocalAddress);
                case "already-running": return I18n.T("explain.safe_already_running");
                case "backend-exited": return I18n.T("explain.safe_backend_exited");
                case "ssh-failed": return I18n.T("explain.safe_ssh_failed");
                case "gateway-check": return I18n.T("explain.safe_gateway_check");
                case "backend-timeout": return I18n.F("explain.safe_backend_timeout", fullAccess.LocalAddress);
                case "job-failed": return I18n.T("explain.safe_job_failed");
                case "shutdown-timeout": return I18n.T("explain.safe_shutdown_timeout");
                default: return I18n.T("explain.safe_default");
            }
        }

        private string ExplainFull(string reason)
        {
            switch (reason)
            {
                case "missing-config": return I18n.T("explain.full_missing_config");
                case "elevated": return I18n.T("explain.full_elevated");
                case "port-busy": return I18n.F("explain.full_port_busy", fullAccess.LocalAddress);
                case "start-failed": return I18n.T("explain.full_start_failed");
                case "gates": return I18n.T("explain.full_gates");
                case "exited": return I18n.T("explain.full_exited");
                default: return I18n.T("explain.full_default");
            }
        }

        private void RefreshUpdateButton()
        {
            var snap = updateManager.Snapshot;
            if (updateInProgress)
            {
                updateLabel.Text = I18n.T("update.updating");
                updateButton.IsEnabled = false;
                return;
            }
            updateButton.IsEnabled = !closing;
            if (snap.UpdateAvailable && !string.IsNullOrEmpty(snap.LatestVersion))
            {
                updateLabel.Text = I18n.F("update.available_label", snap.LatestVersion);
                updateButton.Background = Paint.Brush("#E0F2A3");
                updateButton.BorderBrush = Paint.Brush("#B6CF6C");
                updateButton.ToolTip = I18n.F("update.available_tooltip", snap.LatestVersion, snap.CurrentVersion);
            }
            else
            {
                updateLabel.Text = I18n.T("update.check");
                updateButton.Background = Paint.Brush("#EBEFE2");
                updateButton.BorderBrush = Paint.Brush("#DDE3D3");
                updateButton.ToolTip = I18n.F("update.current_tooltip", snap.CurrentVersion);
            }
        }

        private async void HandleUpdateClick(object sender, RoutedEventArgs e)
        {
            if (updateInProgress || closing)
                return;
            var snap = updateManager.Snapshot;
            if (!snap.UpdateAvailable)
            {
                updateLabel.Text = I18n.T("update.checking");
                updateButton.IsEnabled = false;
                snap = await updateManager.CheckSilentAsync();
                RefreshUpdateButton();
                if (!snap.UpdateAvailable)
                {
                    MessageBox.Show(window, I18n.F("update.already_latest", snap.CurrentVersion), I18n.T("update.title"),
                        MessageBoxButton.OK, MessageBoxImage.Information);
                    return;
                }
            }

            string blockReason;
            bool safeActive = runtime.Mode != LauncherMode.Idle && runtime.Mode != LauncherMode.Faulted;
            if (!UpdateManager.CanTriggerUpdate(runtime.Activity, safeActive, out blockReason))
            {
                MessageBox.Show(window, blockReason, I18n.T("update.wait_title"),
                    MessageBoxButton.OK, MessageBoxImage.Warning);
                return;
            }

            var confirmResult = MessageBox.Show(
                window,
                I18n.F("update.confirm_body", snap.LatestVersion, snap.CurrentVersion),
                I18n.T("update.confirm_title"),
                MessageBoxButton.YesNo,
                MessageBoxImage.Question);
            if (confirmResult != MessageBoxResult.Yes)
                return;

            updateInProgress = true;
            RefreshUpdateButton();
            string err = await updateManager.StageAndLaunchUpdateAsync(
                delegate
                {
                    string reason;
                    bool runningSafe = runtime.Mode != LauncherMode.Idle && runtime.Mode != LauncherMode.Faulted;
                    return UpdateManager.CanTriggerUpdate(runtime.Activity, runningSafe, out reason);
                },
                async delegate
                {
                    if (runtime.Mode != LauncherMode.Idle && runtime.Mode != LauncherMode.Faulted)
                        await runtime.StopAsync();
                    if (fullAccess.IsRunning)
                        await fullAccess.StopAsync();
                },
                delegate
                {
                    closeApproved = true;
                    window.Close();
                });

            if (!string.IsNullOrEmpty(err))
            {
                updateInProgress = false;
                RefreshUpdateButton();
                MessageBox.Show(window, err, I18n.T("update.error_title"), MessageBoxButton.OK, MessageBoxImage.Warning);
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

        private sealed class CoordinationSnapshot
        {
            public int OnlineCount;
            public int LockCount;
            public int ActiveTasks;
            public int RunningDispatches;
            public bool EmergencyStopped;
            public string AgentsSummary;
            public string LocksSummary;
        }

        private static string GetHubRuntimePath()
        {
            var overridePath = Environment.GetEnvironmentVariable("GEMINI_MCP_HUB_RUNTIME_PATH");
            if (!string.IsNullOrEmpty(overridePath) && !string.IsNullOrEmpty(overridePath.Trim()))
                return overridePath.Trim();
            var localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            if (string.IsNullOrEmpty(localAppData))
                localAppData = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
            return System.IO.Path.Combine(System.IO.Path.Combine(localAppData, "GeminiComputerUseMCP"), "hub-runtime.json");
        }

        private static bool TryReadHubEndpoint(out int port, out string token)
        {
            port = 0;
            token = null;
            var path = GetHubRuntimePath();
            if (!System.IO.File.Exists(path))
                return false;
            var raw = System.IO.File.ReadAllText(path, Encoding.UTF8);
            var serializer = new JavaScriptSerializer();
            var data = serializer.DeserializeObject(raw) as Dictionary<string, object>;
            if (data == null)
                return false;
            object portObj;
            object tokenObj;
            if (!data.TryGetValue("port", out portObj) || !data.TryGetValue("local_token", out tokenObj))
                return false;
            int parsedPort;
            if (portObj == null || !int.TryParse(Convert.ToString(portObj), out parsedPort) || parsedPort <= 0)
                return false;
            token = tokenObj as string;
            if (string.IsNullOrEmpty(token))
                return false;
            port = parsedPort;
            return true;
        }

        private static CoordinationSnapshot ParseCoordinationPayload(string jsonText)
        {
            var serializer = new JavaScriptSerializer();
            var root = serializer.DeserializeObject(jsonText) as Dictionary<string, object>;
            if (root == null)
                return null;
            object coordObj;
            if (!root.TryGetValue("coordination", out coordObj))
                return null;
            var coord = coordObj as Dictionary<string, object>;
            if (coord == null)
                return null;

            var snap = new CoordinationSnapshot();
            object val;
            if (coord.TryGetValue("online_count", out val) && val != null)
                snap.OnlineCount = Convert.ToInt32(val);
            if (coord.TryGetValue("lock_count", out val) && val != null)
                snap.LockCount = Convert.ToInt32(val);
            if (coord.TryGetValue("active_tasks", out val) && val != null)
                snap.ActiveTasks = Convert.ToInt32(val);
            if (coord.TryGetValue("running_dispatches", out val) && val != null)
                snap.RunningDispatches = Convert.ToInt32(val);
            if (coord.TryGetValue("emergency_stopped", out val) && val is bool)
                snap.EmergencyStopped = (bool)val;

            var agentNames = new List<string>();
            if (coord.TryGetValue("online_agents", out val))
            {
                var arr = val as object[];
                if (arr != null)
                {
                    foreach (var item in arr)
                    {
                        var agent = item as Dictionary<string, object>;
                        if (agent == null)
                            continue;
                        object aid;
                        object ctype;
                        agent.TryGetValue("agent_id", out aid);
                        agent.TryGetValue("client_type", out ctype);
                        var aidStr = aid as string;
                        if (string.IsNullOrEmpty(aidStr))
                            continue;
                        var ctypeStr = ctype as string;
                        agentNames.Add(string.IsNullOrEmpty(ctypeStr) ? aidStr : string.Format("{0} ({1})", aidStr, ctypeStr));
                    }
                }
            }
            snap.AgentsSummary = string.Join(", ", agentNames.ToArray());

            var lockLabels = new List<string>();
            if (coord.TryGetValue("active_locks", out val))
            {
                var arr = val as object[];
                if (arr != null)
                {
                    foreach (var item in arr)
                    {
                        var lockDict = item as Dictionary<string, object>;
                        if (lockDict == null)
                            continue;
                        object res;
                        object holder;
                        lockDict.TryGetValue("resource", out res);
                        lockDict.TryGetValue("holder_agent_id", out holder);
                        var resStr = res as string;
                        if (string.IsNullOrEmpty(resStr))
                            continue;
                        var holderStr = holder as string;
                        lockLabels.Add(string.IsNullOrEmpty(holderStr) ? resStr : string.Format("{0} -> {1}", resStr, holderStr));
                    }
                }
            }
            snap.LocksSummary = string.Join(", ", lockLabels.ToArray());
            return snap;
        }

        private static CoordinationSnapshot FetchCoordinationSnapshot()
        {
            int port;
            string token;
            if (!TryReadHubEndpoint(out port, out token))
                return null;
            var request = (HttpWebRequest)WebRequest.Create(string.Format("http://127.0.0.1:{0}/_hub/admin/status", port));
            request.Method = "GET";
            request.Timeout = 1500;
            request.ReadWriteTimeout = 1500;
            request.Headers["Authorization"] = "Bearer " + token;
            request.Accept = "application/json";
            using (var response = (HttpWebResponse)request.GetResponse())
            {
                if ((int)response.StatusCode != 200)
                    return null;
                using (var stream = response.GetResponseStream())
                {
                    if (stream == null)
                        return null;
                    using (var reader = new System.IO.StreamReader(stream, Encoding.UTF8))
                        return ParseCoordinationPayload(reader.ReadToEnd());
                }
            }
        }

        private void RefreshCoordinationStatusAsync()
        {
            if (Interlocked.CompareExchange(ref coordinationProbeInProgress, 1, 0) != 0)
                return;
            Task.Run(delegate
            {
                CoordinationSnapshot snapshot = null;
                try
                {
                    snapshot = FetchCoordinationSnapshot();
                }
                catch
                {
                    snapshot = null;
                }
                if (window.Dispatcher.HasShutdownStarted || window.Dispatcher.HasShutdownFinished)
                {
                    Interlocked.Exchange(ref coordinationProbeInProgress, 0);
                    return;
                }
                window.Dispatcher.BeginInvoke(DispatcherPriority.Background, new Action(delegate
                {
                    try
                    {
                        ApplyCoordinationSnapshot(snapshot);
                    }
                    finally
                    {
                        Interlocked.Exchange(ref coordinationProbeInProgress, 0);
                    }
                }));
            });
        }

        private void ApplyCoordinationSnapshot(CoordinationSnapshot snapshot)
        {
            if (snapshot == null)
            {
                coordinationSummary.Text = I18n.T("coord.summary_offline");
                coordinationSummary.Foreground = Muted;
                coordinationDetails.Text = I18n.T("coord.agents_none");
                releaseAllLocksButton.IsEnabled = false;
                cancelAllDispatchesButton.IsEnabled = false;
                return;
            }
            if (DateTime.UtcNow < coordinationFeedbackUntil && !string.IsNullOrEmpty(coordinationFeedbackOverride))
            {
                coordinationSummary.Text = coordinationFeedbackOverride;
                coordinationSummary.Foreground = Paint.Brush("#254A39");
            }
            else if (snapshot.EmergencyStopped)
            {
                coordinationSummary.Text = I18n.F("coord.summary_emergency", snapshot.OnlineCount, snapshot.ActiveTasks);
                coordinationSummary.Foreground = Paint.Brush("#A83A2A");
            }
            else
            {
                coordinationSummary.Text = I18n.F(
                    "coord.summary_active",
                    snapshot.OnlineCount,
                    snapshot.LockCount,
                    snapshot.ActiveTasks,
                    snapshot.RunningDispatches);
                coordinationSummary.Foreground = (snapshot.LockCount > 0 || snapshot.RunningDispatches > 0)
                    ? Paint.Brush("#254A39")
                    : Paint.Brush("#2F3D36");
            }
            var agentsPart = string.IsNullOrEmpty(snapshot.AgentsSummary)
                ? I18n.T("coord.agents_none")
                : I18n.F("coord.agents_list", snapshot.AgentsSummary);
            var locksPart = string.IsNullOrEmpty(snapshot.LocksSummary)
                ? I18n.T("coord.locks_none")
                : I18n.F("coord.locks_list", snapshot.LocksSummary);
            coordinationDetails.Text = agentsPart + " · " + locksPart;
            releaseAllLocksButton.IsEnabled = snapshot.LockCount > 0;
            cancelAllDispatchesButton.IsEnabled = snapshot.RunningDispatches > 0;
        }

        private static bool TryPostHubAdminCommand(
            string routePath, string countField, out int count, out CoordinationSnapshot updatedSnap)
        {
            count = 0;
            updatedSnap = null;
            int port;
            string token;
            if (!TryReadHubEndpoint(out port, out token))
                return false;
            var request = (HttpWebRequest)WebRequest.Create(string.Format("http://127.0.0.1:{0}{1}", port, routePath));
            request.Method = "POST";
            request.Timeout = 2000;
            request.ReadWriteTimeout = 2000;
            request.ContentLength = 0;
            request.Headers["Authorization"] = "Bearer " + token;
            request.Accept = "application/json";
            using (var response = (HttpWebResponse)request.GetResponse())
            {
                if ((int)response.StatusCode != 200)
                    return false;
                using (var stream = response.GetResponseStream())
                {
                    if (stream == null)
                        return false;
                    using (var reader = new System.IO.StreamReader(stream, Encoding.UTF8))
                    {
                        var body = reader.ReadToEnd();
                        var serializer = new JavaScriptSerializer();
                        var dict = serializer.DeserializeObject(body) as Dictionary<string, object>;
                        if (dict != null)
                        {
                            object countObj;
                            if (dict.TryGetValue(countField, out countObj) && countObj != null)
                                count = Convert.ToInt32(countObj);
                        }
                        updatedSnap = ParseCoordinationPayload(body);
                        return true;
                    }
                }
            }
        }

        private void TriggerHubAdminAction(
            Button button, string routePath, string countField, string okKey, string failKey)
        {
            button.IsEnabled = false;
            Task.Run(delegate
            {
                bool ok = false;
                int count = 0;
                CoordinationSnapshot updatedSnap = null;
                try
                {
                    ok = TryPostHubAdminCommand(routePath, countField, out count, out updatedSnap);
                }
                catch
                {
                    ok = false;
                }
                if (window.Dispatcher.HasShutdownStarted || window.Dispatcher.HasShutdownFinished)
                    return;
                window.Dispatcher.BeginInvoke(DispatcherPriority.Normal, new Action(delegate
                {
                    if (ok)
                    {
                        coordinationFeedbackOverride = I18n.F(okKey, count);
                        coordinationFeedbackUntil = DateTime.UtcNow.AddSeconds(3);
                        ApplyCoordinationSnapshot(updatedSnap);
                    }
                    else
                    {
                        coordinationSummary.Text = I18n.T(failKey);
                        coordinationSummary.Foreground = Paint.Brush("#A83A2A");
                        RefreshCoordinationStatusAsync();
                    }
                }));
            });
        }

        private void ReleaseAllHubLocks(object sender, RoutedEventArgs e)
        {
            TriggerHubAdminAction(
                releaseAllLocksButton,
                "/_hub/admin/release-all-locks",
                "released",
                "coord.released_ok",
                "coord.release_failed");
        }

        private void CancelAllHubDispatches(object sender, RoutedEventArgs e)
        {
            TriggerHubAdminAction(
                cancelAllDispatchesButton,
                "/_hub/admin/cancel-all-dispatches",
                "canceled",
                "coord.canceled_dispatches_ok",
                "coord.cancel_dispatches_failed");
        }

        private void UpdateMaximizeIcon()
        {
            var restore = window.WindowState == WindowState.Maximized;
            Find<Path>("MaximizeIcon").Data = Geometry.Parse(restore ? "M 2,3 H 9 V 10 H 2 Z M 4,2 V 1 H 11 V 8 H 10" : "M 1,1 H 11 V 10 H 1 Z");
            var button = Find<Button>("MaximizeButton");
            button.ToolTip = restore ? I18n.T("app.restore") : I18n.T("app.maximize");
            AutomationProperties.SetName(button, restore ? I18n.T("app.restore_name") : I18n.T("app.maximize"));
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
