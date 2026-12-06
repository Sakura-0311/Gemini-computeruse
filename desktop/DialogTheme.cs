using System;
using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Interop;
using System.Windows.Markup;
using System.Windows.Media;
using System.Windows.Shell;

namespace GeminiMcpDesktop
{
    /// <summary>
    /// Secondary windows share the console's chrome and control language so the dialogs read as
    /// the same product: the same brand mark, the same close affordance, the same pill-shaped
    /// check and radio marks, and the same thin scrollbar.
    /// </summary>
    internal static class DialogTheme
    {
        private const string Palette = @"<ResourceDictionary
    xmlns='http://schemas.microsoft.com/winfx/2006/xaml/presentation'
    xmlns:x='http://schemas.microsoft.com/winfx/2006/xaml'>
  <Style x:Key='DialogTrackButton' TargetType='RepeatButton'>
    <Setter Property='Focusable' Value='False'/>
    <Setter Property='Template'>
      <Setter.Value>
        <ControlTemplate TargetType='RepeatButton'>
          <Border Background='Transparent'/>
        </ControlTemplate>
      </Setter.Value>
    </Setter>
  </Style>
  <Style TargetType='ScrollBar'>
    <Setter Property='Width' Value='9'/>
    <Setter Property='Margin' Value='0,4,4,4'/>
    <Setter Property='Template'>
      <Setter.Value>
        <ControlTemplate TargetType='ScrollBar'>
          <Grid Background='Transparent'>
            <Track x:Name='PART_Track' Orientation='{TemplateBinding Orientation}' IsDirectionReversed='True'>
              <Track.DecreaseRepeatButton>
                <RepeatButton Style='{StaticResource DialogTrackButton}' Command='{x:Static ScrollBar.PageUpCommand}'/>
              </Track.DecreaseRepeatButton>
              <Track.Thumb>
                <Thumb>
                  <Thumb.Template>
                    <ControlTemplate TargetType='Thumb'>
                      <Border x:Name='ThumbFace' Background='#A5B2A0' CornerRadius='3'
                              Width='5' HorizontalAlignment='Right' Margin='0,0,3,0'/>
                      <ControlTemplate.Triggers>
                        <Trigger Property='IsMouseOver' Value='True'>
                          <Setter TargetName='ThumbFace' Property='Background' Value='#768B77'/>
                        </Trigger>
                        <Trigger Property='IsDragging' Value='True'>
                          <Setter TargetName='ThumbFace' Property='Background' Value='#607B68'/>
                        </Trigger>
                      </ControlTemplate.Triggers>
                    </ControlTemplate>
                  </Thumb.Template>
                </Thumb>
              </Track.Thumb>
              <Track.IncreaseRepeatButton>
                <RepeatButton Style='{StaticResource DialogTrackButton}' Command='{x:Static ScrollBar.PageDownCommand}'/>
              </Track.IncreaseRepeatButton>
            </Track>
          </Grid>
        </ControlTemplate>
      </Setter.Value>
    </Setter>
  </Style>
  <Style TargetType='CheckBox'>
    <Setter Property='Foreground' Value='#1E322B'/>
    <Setter Property='FontSize' Value='13'/>
    <Setter Property='Cursor' Value='Hand'/>
    <Setter Property='VerticalContentAlignment' Value='Center'/>
    <Setter Property='FocusVisualStyle' Value='{x:Null}'/>
    <Setter Property='Template'>
      <Setter.Value>
        <ControlTemplate TargetType='CheckBox'>
          <Grid Background='Transparent'>
            <Grid.ColumnDefinitions>
              <ColumnDefinition Width='24'/>
              <ColumnDefinition Width='*'/>
            </Grid.ColumnDefinitions>
            <Border x:Name='Box' Width='18' Height='18' CornerRadius='6' Background='#FCFCF6'
                    BorderBrush='#CBD2C2' BorderThickness='1' VerticalAlignment='Center'/>
            <Path x:Name='Tick' Grid.Column='0' Data='M 4.5,9.5 L 8,13 L 13.5,6' Stroke='#E4F2A8'
                  StrokeThickness='1.8' StrokeStartLineCap='Round' StrokeEndLineCap='Round' StrokeLineJoin='Round'
                  Visibility='Collapsed' VerticalAlignment='Center' HorizontalAlignment='Center'/>
            <Border x:Name='Ring' Grid.Column='0' Width='24' Height='24' CornerRadius='9' BorderThickness='2'
                    BorderBrush='#526C47' Visibility='Collapsed' VerticalAlignment='Center' HorizontalAlignment='Center'/>
            <ContentPresenter Grid.Column='1' Margin='9,0,0,0' VerticalAlignment='Center' RecognizesAccessKey='True'/>
          </Grid>
          <ControlTemplate.Triggers>
            <Trigger Property='IsMouseOver' Value='True'>
              <Setter TargetName='Box' Property='BorderBrush' Value='#768B77'/>
            </Trigger>
            <Trigger Property='IsChecked' Value='True'>
              <Setter TargetName='Box' Property='Background' Value='#1F4A3B'/>
              <Setter TargetName='Box' Property='BorderBrush' Value='#1F4A3B'/>
              <Setter TargetName='Tick' Property='Visibility' Value='Visible'/>
            </Trigger>
            <Trigger Property='IsKeyboardFocused' Value='True'>
              <Setter TargetName='Ring' Property='Visibility' Value='Visible'/>
            </Trigger>
            <Trigger Property='IsEnabled' Value='False'>
              <Setter Property='Opacity' Value='0.5'/>
            </Trigger>
          </ControlTemplate.Triggers>
        </ControlTemplate>
      </Setter.Value>
    </Setter>
  </Style>
  <Style TargetType='RadioButton'>
    <Setter Property='Foreground' Value='#1E322B'/>
    <Setter Property='FontSize' Value='13'/>
    <Setter Property='FontWeight' Value='SemiBold'/>
    <Setter Property='Cursor' Value='Hand'/>
    <Setter Property='VerticalContentAlignment' Value='Center'/>
    <Setter Property='FocusVisualStyle' Value='{x:Null}'/>
    <Setter Property='Template'>
      <Setter.Value>
        <ControlTemplate TargetType='RadioButton'>
          <Grid Background='Transparent'>
            <Grid.ColumnDefinitions>
              <ColumnDefinition Width='24'/>
              <ColumnDefinition Width='*'/>
            </Grid.ColumnDefinitions>
            <Border x:Name='Box' Width='18' Height='18' CornerRadius='9' Background='#FCFCF6'
                    BorderBrush='#CBD2C2' BorderThickness='1' VerticalAlignment='Center'/>
            <Ellipse x:Name='Dot' Width='8' Height='8' Fill='#1F4A3B' Visibility='Collapsed'
                     VerticalAlignment='Center' HorizontalAlignment='Center'/>
            <Border x:Name='Ring' Width='24' Height='24' CornerRadius='12' BorderThickness='2'
                    BorderBrush='#526C47' Visibility='Collapsed' VerticalAlignment='Center' HorizontalAlignment='Center'/>
            <ContentPresenter Grid.Column='1' Margin='9,0,0,0' VerticalAlignment='Center' RecognizesAccessKey='True'/>
          </Grid>
          <ControlTemplate.Triggers>
            <Trigger Property='IsMouseOver' Value='True'>
              <Setter TargetName='Box' Property='BorderBrush' Value='#768B77'/>
            </Trigger>
            <Trigger Property='IsChecked' Value='True'>
              <Setter TargetName='Box' Property='BorderBrush' Value='#1F4A3B'/>
              <Setter TargetName='Dot' Property='Visibility' Value='Visible'/>
            </Trigger>
            <Trigger Property='IsKeyboardFocused' Value='True'>
              <Setter TargetName='Ring' Property='Visibility' Value='Visible'/>
            </Trigger>
            <Trigger Property='IsEnabled' Value='False'>
              <Setter Property='Opacity' Value='0.5'/>
            </Trigger>
          </ControlTemplate.Triggers>
        </ControlTemplate>
      </Setter.Value>
    </Setter>
  </Style>
  <Style TargetType='TextBox'>
    <Setter Property='FontSize' Value='13'/>
    <Setter Property='Foreground' Value='#1E322B'/>
    <Setter Property='Background' Value='#FCFCF6'/>
    <Setter Property='BorderBrush' Value='#CBD2C2'/>
    <Setter Property='BorderThickness' Value='1'/>
    <Setter Property='Padding' Value='6,3,6,3'/>
    <Setter Property='Template'>
      <Setter.Value>
        <ControlTemplate TargetType='TextBox'>
          <Border Background='{TemplateBinding Background}' BorderBrush='{TemplateBinding BorderBrush}'
                  BorderThickness='{TemplateBinding BorderThickness}' CornerRadius='7'>
            <ScrollViewer x:Name='PART_ContentHost' Margin='{TemplateBinding Padding}' VerticalAlignment='Center'/>
          </Border>
          <ControlTemplate.Triggers>
            <Trigger Property='IsKeyboardFocusWithin' Value='True'>
              <Setter Property='BorderBrush' Value='#526C47'/>
            </Trigger>
            <Trigger Property='IsEnabled' Value='False'>
              <Setter Property='Opacity' Value='0.55'/>
            </Trigger>
          </ControlTemplate.Triggers>
        </ControlTemplate>
      </Setter.Value>
    </Setter>
  </Style>
</ResourceDictionary>";

        private static readonly ResourceDictionary Shared = (ResourceDictionary)XamlReader.Parse(Palette);

        internal static void Apply(Window window, Window owner, string title)
        {
            window.Resources.MergedDictionaries.Add(Shared);
            WindowChrome.SetWindowChrome(window, new WindowChrome
            {
                CaptionHeight = 0,
                GlassFrameThickness = new Thickness(0),
                ResizeBorderThickness = new Thickness(0),
                CornerRadius = new CornerRadius(0),
            });
            window.WindowStyle = WindowStyle.None;
            window.BorderBrush = Paint.Brush("#CBD2C2");
            window.BorderThickness = new Thickness(1);

            var close = new Button
            {
                Content = "✕",
                Style = (Style)owner.FindResource("PlainButton"),
                Width = 38,
                Height = 34,
                FontSize = 13,
                Foreground = Paint.Brush("#52665D"),
                Cursor = System.Windows.Input.Cursors.Arrow,
            };
            WindowChrome.SetIsHitTestVisibleInChrome(close, true);
            AutomationProperties.SetName(close, I18n.T("app.close"));
            close.Click += delegate { window.Close(); };

            var header = new Grid { Height = 46 };
            header.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            header.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });

            var brand = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
            brand.Children.Add(BrandMark());
            var caption = new TextBlock
            {
                Text = title,
                FontSize = 14,
                FontWeight = FontWeights.SemiBold,
                Foreground = Paint.Brush("#1E322B"),
                Margin = new Thickness(10, 0, 0, 0),
                VerticalAlignment = VerticalAlignment.Center,
            };
            brand.Children.Add(caption);
            header.Children.Add(brand);

            var closeHost = new Border { Padding = new Thickness(0, 6, 8, 0), VerticalAlignment = VerticalAlignment.Center };
            closeHost.Child = close;
            Grid.SetColumn(closeHost, 1);
            header.Children.Add(closeHost);

            var root = new Grid();
            root.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            root.RowDefinitions.Add(new RowDefinition { Height = new GridLength(1, GridUnitType.Star) });
            root.Children.Add(header);
            var body = new ContentControl { Content = window.Content, Margin = new Thickness(0, 0, 0, 0) };
            Grid.SetRow(body, 1);
            root.Children.Add(body);
            window.Content = root;
            window.SourceInitialized += delegate { UseSystemCorners(window); };
        }

        private static void UseSystemCorners(Window window)
        {
            const int windowCornerPreference = 33;
            var rounded = 2;
            try { DwmSetWindowAttribute(new WindowInteropHelper(window).Handle, windowCornerPreference, ref rounded, sizeof(int)); }
            catch (DllNotFoundException) { }
            catch (EntryPointNotFoundException) { }
        }

        [DllImport("dwmapi.dll")]
        private static extern int DwmSetWindowAttribute(IntPtr handle, int attribute, ref int value, int size);

        private static UIElement BrandMark()
        {
            var mark = new Border
            {
                Width = 26,
                Height = 26,
                CornerRadius = new CornerRadius(8),
                Background = Paint.Brush("#183E33"),
            };
            var glyph = new Grid { Width = 16, Height = 16 };
            var line = new System.Windows.Shapes.Path
            {
                Data = Geometry.Parse("M 3,10 L 6,10 L 10,6 L 13,6"),
                Stroke = Paint.Brush("#DDF39E"),
                StrokeThickness = 1.3,
                StrokeStartLineCap = System.Windows.Media.PenLineCap.Round,
                StrokeEndLineCap = System.Windows.Media.PenLineCap.Round,
                StrokeLineJoin = System.Windows.Media.PenLineJoin.Round,
            };
            glyph.Children.Add(line);
            var start = new System.Windows.Shapes.Ellipse
            {
                Width = 4,
                Height = 4,
                Fill = Paint.Brush("#183E33"),
                Stroke = Paint.Brush("#DDF39E"),
                StrokeThickness = 1.2,
                Margin = new Thickness(1, 9, 0, 0),
                HorizontalAlignment = HorizontalAlignment.Left,
                VerticalAlignment = VerticalAlignment.Top,
            };
            glyph.Children.Add(start);
            var end = new System.Windows.Shapes.Ellipse
            {
                Width = 4,
                Height = 4,
                Fill = Paint.Brush("#DDF39E"),
                Margin = new Thickness(0, 4, 1, 0),
                HorizontalAlignment = HorizontalAlignment.Right,
                VerticalAlignment = VerticalAlignment.Top,
            };
            glyph.Children.Add(end);
            mark.Child = glyph;
            return mark;
        }
    }
}
