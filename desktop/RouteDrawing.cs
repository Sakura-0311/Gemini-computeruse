using System;
using System.Diagnostics;
using System.Windows;
using System.Windows.Media;
using System.Windows.Threading;

namespace GeminiMcpDesktop
{
    /// <summary>
    /// The console's signature radar/link drawing. In the safe daily mode it shows this
    /// machine reaching the public gateway through the tunnel. In full-access mode the
    /// gateway is replaced by an isolated local instance with a closed egress boundary,
    /// because that instance is deliberately not published.
    /// </summary>
    internal sealed class RouteDrawing : FrameworkElement, IDisposable
    {
        private readonly DispatcherTimer transition;
        private readonly Stopwatch clock = new Stopwatch();
        private double current;
        private double start;
        private double target;
        private double modeMix;
        private double modeStart;
        private double modeTarget;
        private bool animatingSignal;
        private bool animatingMode;

        internal RouteDrawing()
        {
            IsHitTestVisible = false;
            Focusable = false;
            transition = new DispatcherTimer(DispatcherPriority.Render) { Interval = TimeSpan.FromMilliseconds(16) };
            transition.Tick += Advance;
        }

        internal void ShowSignal(double value)
        {
            if (target == value)
                return;
            target = value;
            if (!SystemParameters.ClientAreaAnimation)
            {
                current = value;
                InvalidateVisual();
                return;
            }
            start = current;
            clock.Restart();
            animatingSignal = true;
            EnsureRunning();
        }

        internal void ShowMode(bool fullAccess)
        {
            var value = fullAccess ? 1.0 : 0.0;
            if (modeTarget == value)
                return;
            modeTarget = value;
            if (!SystemParameters.ClientAreaAnimation)
            {
                modeMix = value;
                InvalidateVisual();
                return;
            }
            modeStart = modeMix;
            clock.Restart();
            animatingMode = true;
            EnsureRunning();
        }

        private void EnsureRunning()
        {
            if (!transition.IsEnabled)
                transition.Start();
        }

        private void Advance(object sender, EventArgs e)
        {
            var elapsed = Math.Min(1, clock.ElapsedMilliseconds / 380.0);
            var eased = 1 - Math.Pow(1 - elapsed, 3);
            if (animatingSignal)
                current = start + (target - start) * eased;
            if (animatingMode)
                modeMix = modeStart + (modeTarget - modeStart) * eased;
            if (elapsed == 1)
            {
                animatingSignal = false;
                animatingMode = false;
                transition.Stop();
            }
            InvalidateVisual();
        }

        protected override void OnRender(DrawingContext dc)
        {
            var w = RenderSize.Width;
            var h = RenderSize.Height;
            if (w < 1 || h < 1)
                return;

            var scale = Math.Max(0.72, Math.Min(1.18, w / 410.0));
            if (modeMix < 0.999)
            {
                dc.PushOpacity(1 - modeMix);
                DrawSafeDaily(dc, w, h, scale);
                dc.Pop();
            }
            if (modeMix > 0.001)
            {
                dc.PushOpacity(modeMix);
                DrawFullAccess(dc, w, h, scale);
                dc.Pop();
            }
        }

        private void DrawSafeDaily(DrawingContext dc, double w, double h, double scale)
        {
            var end = new Point(w * 0.73, h * 0.39);
            var begin = new Point(w * 0.18, h * 0.73);
            var small = new Point(w * 0.46, h * 0.57);

            var haze = new RadialGradientBrush(Color.FromArgb(44, 167, 211, 138), Color.FromArgb(0, 150, 205, 129));
            dc.DrawEllipse(haze, null, new Point(end.X - 14, end.Y + 10), 178 * scale, 144);

            DrawField(dc, w, h, "#366453");
            DrawCross(dc, new Point(w * 0.22, h * 0.24), "#53866B", 4);
            DrawCross(dc, new Point(w * 0.88, h * 0.75), "#5B866C", 4);
            DrawCross(dc, new Point(w * 0.52, h * 0.79), "#4B775F", 3);

            dc.DrawLine(Pen("#325D4C", 1), new Point(w * 0.31, end.Y), new Point(w - 11, end.Y));
            dc.DrawLine(Pen("#325D4C", 1), new Point(end.X, 13), new Point(end.X, h - 13));
            dc.DrawEllipse(null, Pen("#386451", 1), end, 117 * scale, 117 * scale);
            dc.DrawEllipse(null, Pen("#44705A", 1), end, 88 * scale, 88 * scale);
            dc.DrawEllipse(null, Pen("#527A61", 1), end, 66 * scale, 66 * scale);
            var dashed = Pen("#4A7C63", 1);
            dashed.DashStyle = new DashStyle(new double[] { 1, 5 }, 0);
            dc.DrawEllipse(null, dashed, end, 102 * scale, 102 * scale);
            DrawCross(dc, new Point(end.X + 66 * scale, end.Y), "#83A687", 4);
            DrawCross(dc, new Point(end.X, end.Y + 88 * scale), "#6A9277", 3);

            Point[] turns = {
                begin, new Point(w * 0.33, begin.Y), new Point(w * 0.43, small.Y), small,
                new Point(w * 0.58, small.Y), new Point(w * 0.65, end.Y), end
            };
            DrawTrack(dc, turns, Pen("#619477", 1), 1);
            if (current > 0.001)
            {
                DrawTrack(dc, turns, Pen("#386148", 6), current);
                DrawTrack(dc, turns, Pen("#C3E991", 1.8), current);
            }

            dc.DrawEllipse(Paint.Brush("#1A4638"), Pen("#789B81", 1), small, 5.1, 5.1);
            if (current >= 0.56)
                dc.DrawEllipse(Paint.Brush("#D8F6A1"), null, small, 2.5, 2.5);
            DrawMachine(dc, begin, scale, "#527A61", "#234F3E", current > 0 ? "#ABD187" : "#749C7F",
                current > 0 ? "#E2F7A9" : "#A6C1A6");
            DrawGateway(dc, end, scale, current > 0.96);
        }

        private void DrawFullAccess(DrawingContext dc, double w, double h, double scale)
        {
            var begin = new Point(w * 0.16, h * 0.66);
            var vault = new Point(w * 0.62, h * 0.42);

            var haze = new RadialGradientBrush(Color.FromArgb(52, 255, 176, 92), Color.FromArgb(0, 226, 138, 58));
            dc.DrawEllipse(haze, null, new Point(vault.X - 10, vault.Y + 8), 176 * scale, 142);

            DrawField(dc, w, h, "#5A3418");
            DrawCross(dc, new Point(w * 0.2, h * 0.22), "#8A5528", 4);
            DrawCross(dc, new Point(w * 0.86, h * 0.78), "#93592B", 4);
            DrawCross(dc, new Point(w * 0.48, h * 0.82), "#7A4A22", 3);

            // Closed egress boundary: this instance is deliberately not published.
            var barrier = Pen("#8A5528", 1);
            barrier.DashStyle = new DashStyle(new double[] { 5, 5 }, 0);
            dc.DrawLine(barrier, new Point(w * 0.84, 16), new Point(w * 0.84, h - 16));
            dc.DrawLine(Pen("#6B3F1C", 1), new Point(w * 0.86, 16), new Point(w * 0.86, h - 16));

            dc.DrawEllipse(null, Pen("#7A4A22", 1), vault, 104 * scale, 104 * scale);
            dc.DrawEllipse(null, Pen("#8A5528", 1), vault, 78 * scale, 78 * scale);
            var orbit = Pen("#85532A", 1);
            orbit.DashStyle = new DashStyle(new double[] { 1, 5 }, 0);
            dc.DrawEllipse(null, orbit, vault, 91 * scale, 91 * scale);

            Point[] turns = {
                begin, new Point(w * 0.31, begin.Y), new Point(w * 0.4, vault.Y), vault
            };
            DrawTrack(dc, turns, Pen("#A8693A", 1), 1);
            if (current > 0.001)
            {
                DrawTrack(dc, turns, Pen("#5E3717", 6), current);
                DrawTrack(dc, turns, Pen("#FFC46B", 1.8), current);
            }

            DrawMachine(dc, begin, scale, "#8A5528", "#4A2A12", current > 0 ? "#E9A257" : "#9A6130",
                current > 0 ? "#FFD9A0" : "#C99A6B");
            DrawVault(dc, vault, scale, current > 0.5);
        }

        private static void DrawField(DrawingContext dc, double w, double h, string color)
        {
            var dot = Paint.Brush(color);
            for (var x = 15.5; x < w; x += 16)
                for (var y = 13.5; y < h; y += 16)
                {
                    if (x > w * 0.26 || (int)((x + y) / 16) % 2 == 0)
                        dc.DrawEllipse(dot, null, new Point(x, y), 0.64, 0.64);
                }
        }

        private static void DrawMachine(DrawingContext dc, Point at, double s, string ring, string fill,
            string stroke, string line)
        {
            dc.DrawEllipse(null, Pen(ring, 1), at, 19 * s, 19 * s);
            dc.DrawEllipse(Paint.Brush(fill), Pen(stroke, 1), at, 13 * s, 13 * s);
            var pen = Pen(line, 1.05);
            dc.DrawRoundedRectangle(null, pen, new Rect(at.X - 5.5 * s, at.Y - 4 * s, 11 * s, 7.2 * s), 1, 1);
            dc.DrawLine(pen, new Point(at.X, at.Y + 3 * s), new Point(at.X, at.Y + 5.6 * s));
            dc.DrawLine(pen, new Point(at.X - 3 * s, at.Y + 5.6 * s), new Point(at.X + 3 * s, at.Y + 5.6 * s));
        }

        private static void DrawGateway(DrawingContext dc, Point at, double s, bool online)
        {
            dc.DrawEllipse(null, Pen(online ? "#87A961" : "#59876B", 1), at, 49 * s, 49 * s);
            dc.DrawEllipse(Paint.Brush(online ? "#39563B" : "#254F3F"), Pen(online ? "#C2E589" : "#729C7D", 1.15),
                at, 35 * s, 35 * s);
            dc.DrawEllipse(null, Pen(online ? "#85A765" : "#5A876B", 1), at, 29 * s, 29 * s);
            var ink = online ? "#ECFAA9" : "#B0C9A7";
            var dark = online ? "#39563B" : "#254F3F";
            var left = new Point(at.X - 11 * s, at.Y + 6 * s);
            var right = new Point(at.X + 11 * s, at.Y - 6 * s);
            var path = new[] { left, new Point(at.X - 3.5 * s, left.Y), new Point(at.X + 4 * s, right.Y), right };
            DrawTrack(dc, path, Pen(ink, 1.65), 1);
            dc.DrawEllipse(Paint.Brush(dark), Pen(ink, 1.45), left, 3.2 * s, 3.2 * s);
            dc.DrawEllipse(Paint.Brush(ink), null, right, 3.2 * s, 3.2 * s);
        }

        private static void DrawVault(DrawingContext dc, Point at, double s, bool active)
        {
            dc.DrawEllipse(null, Pen(active ? "#C98A4B" : "#8A5528", 1), at, 46 * s, 46 * s);
            var body = new Rect(at.X - 22 * s, at.Y - 20 * s, 44 * s, 40 * s);
            dc.DrawRoundedRectangle(Paint.Brush(active ? "#5A3418" : "#422510"),
                Pen(active ? "#FFC46B" : "#9A6130", 1.15), body, 7 * s, 7 * s);
            var ink = active ? "#FFE1B0" : "#C99A6B";
            dc.DrawEllipse(null, Pen(ink, 1.3), at, 9 * s, 9 * s);
            dc.DrawLine(Pen(ink, 1.3), new Point(at.X, at.Y - 9 * s), new Point(at.X, at.Y - 15 * s));
            dc.DrawLine(Pen(ink, 1.3), new Point(at.X - 6 * s, at.Y + 14 * s), new Point(at.X + 6 * s, at.Y + 14 * s));
        }

        private static void DrawTrack(DrawingContext dc, Point[] vertices, Pen pen, double progress)
        {
            var distance = 0.0;
            for (var i = 1; i < vertices.Length; i++)
                distance += (vertices[i] - vertices[i - 1]).Length;
            var remaining = distance * progress;
            var path = new StreamGeometry();
            using (var context = path.Open())
            {
                context.BeginFigure(vertices[0], false, false);
                for (var i = 1; i < vertices.Length && remaining > 0; i++)
                {
                    var segment = vertices[i] - vertices[i - 1];
                    var length = segment.Length;
                    if (length <= 0)
                        continue;
                    context.LineTo(vertices[i - 1] + segment * Math.Min(1, remaining / length), true, false);
                    remaining -= length;
                }
            }
            path.Freeze();
            dc.DrawGeometry(null, pen, path);
        }

        private static void DrawCross(DrawingContext dc, Point at, string color, double size)
        {
            var pen = Pen(color, 1);
            dc.DrawLine(pen, new Point(at.X - size, at.Y), new Point(at.X + size, at.Y));
            dc.DrawLine(pen, new Point(at.X, at.Y - size), new Point(at.X, at.Y + size));
        }

        private static Pen Pen(string color, double width)
        {
            return new Pen(Paint.Brush(color), width)
            {
                StartLineCap = PenLineCap.Round, EndLineCap = PenLineCap.Round, LineJoin = PenLineJoin.Round
            };
        }

        public void Dispose()
        {
            transition.Stop();
            transition.Tick -= Advance;
        }
    }
}
