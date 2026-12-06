using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Web.Script.Serialization;

namespace GeminiMcpDesktop
{
    internal sealed class TemplateMatchResult
    {
        public bool matched;
        public double score;
        public double scale;
        public int[] bbox;
        public int[] center_capture;
        public int[] capture_size;
        public double elapsed_ms;
        public string error;
    }

    internal static class TemplateMatcher
    {
        internal const string FindCommand = "--find-template";
        internal const string WorkerCommand = "--template-worker";

        private const int MaxPacketBytes = 24 * 1024 * 1024;
        private const int MaxImagePixels = 3840 * 2160;
        private const int MaxTemplatePixels = 512 * 512;
        private const int MaxScalesCount = 5;
        private const double MinScale = 0.5;
        private const double MaxScale = 2.0;
        private const int TopKCandidates = 16;
        private const int FineRadius = 4;

        private sealed class Candidate
        {
            public int X;
            public int Y;
            public double Score;
        }

        internal static int RunCli(string[] args)
        {
            try
            {
                string targetPath = null;
                string templatePath = null;
                double threshold = 0.80;
                double[] scales = new double[] { 1.0 };

                if (args.Length >= 2 && args[1] == "-")
                {
                    string jsonInput = Console.In.ReadToEnd();
                    var serializer = new JavaScriptSerializer();
                    serializer.MaxJsonLength = MaxPacketBytes;
                    var req = serializer.Deserialize<Dictionary<string, object>>(jsonInput);
                    var res = HandleRequest(req);
                    Console.Out.Write(serializer.Serialize(res));
                    Console.Out.Flush();
                    return string.IsNullOrEmpty(res.error) ? 0 : 1;
                }

                for (int i = 1; i < args.Length; i++)
                {
                    if (args[i] == "--target" && i + 1 < args.Length) targetPath = args[++i];
                    else if (args[i] == "--template" && i + 1 < args.Length) templatePath = args[++i];
                    else if (args[i] == "--threshold" && i + 1 < args.Length) threshold = double.Parse(args[++i], System.Globalization.CultureInfo.InvariantCulture);
                    else if (args[i] == "--scales" && i + 1 < args.Length)
                    {
                        var parts = args[++i].Split(',');
                        var list = new List<double>();
                        foreach (var p in parts)
                        {
                            var trimmed = p.Trim();
                            if (trimmed.Length > 0)
                                list.Add(double.Parse(trimmed, System.Globalization.CultureInfo.InvariantCulture));
                        }
                        if (list.Count > 0) scales = list.ToArray();
                    }
                }

                if (string.IsNullOrEmpty(targetPath) || string.IsNullOrEmpty(templatePath))
                {
                    Console.Out.Write("{\"matched\":false,\"score\":0.0,\"error\":\"Missing --target or --template\"}");
                    return 2;
                }

                byte[] targetBytes = File.ReadAllBytes(targetPath);
                byte[] templateBytes = File.ReadAllBytes(templatePath);
                var result = MatchBytes(targetBytes, templateBytes, threshold, scales);
                Console.Out.Write(new JavaScriptSerializer().Serialize(result));
                Console.Out.Flush();
                return string.IsNullOrEmpty(result.error) ? 0 : 1;
            }
            catch (Exception ex)
            {
                var err = new TemplateMatchResult { matched = false, score = 0.0, error = ex.Message };
                Console.Out.Write(new JavaScriptSerializer().Serialize(err));
                Console.Out.Flush();
                return 1;
            }
        }

        internal static int RunWorker()
        {
            var stdin = Console.OpenStandardInput();
            var stdout = Console.OpenStandardOutput();
            var serializer = new JavaScriptSerializer();
            serializer.MaxJsonLength = 1024 * 1024;

            while (true)
            {
                byte[] packet = ReadPacket(stdin);
                if (packet == null)
                    break;

                TemplateMatchResult result;
                try
                {
                    if (packet.Length >= 4 && packet[0] == (byte)'{')
                    {
                        var textSerializer = new JavaScriptSerializer();
                        textSerializer.MaxJsonLength = MaxPacketBytes;
                        var req = textSerializer.Deserialize<Dictionary<string, object>>(Encoding.UTF8.GetString(packet));
                        result = HandleRequest(req);
                    }
                    else
                    {
                        result = HandleBinaryPacket(packet, serializer);
                    }
                }
                catch (Exception ex)
                {
                    result = new TemplateMatchResult { matched = false, score = 0.0, error = ex.Message };
                }

                byte[] reply = Encoding.UTF8.GetBytes(serializer.Serialize(result));
                WritePacket(stdout, reply);
            }
            return 0;
        }

        private static TemplateMatchResult HandleBinaryPacket(byte[] packet, JavaScriptSerializer serializer)
        {
            if (packet.Length < 4)
                return new TemplateMatchResult { matched = false, score = 0.0, error = "Invalid binary packet." };
            int headerLen = (packet[0] << 24) | (packet[1] << 16) | (packet[2] << 8) | packet[3];
            if (headerLen <= 0 || 4 + headerLen > packet.Length)
                return new TemplateMatchResult { matched = false, score = 0.0, error = "Invalid binary header length." };
            string headerJson = Encoding.UTF8.GetString(packet, 4, headerLen);
            var meta = serializer.Deserialize<Dictionary<string, object>>(headerJson);
            if (meta == null)
                return new TemplateMatchResult { matched = false, score = 0.0, error = "Empty header metadata." };

            int imageLen = Convert.ToInt32(meta["image_len"]);
            int templateLen = Convert.ToInt32(meta["template_len"]);
            int offset = 4 + headerLen;
            if (imageLen <= 0 || templateLen <= 0 || offset + imageLen + templateLen != packet.Length)
                return new TemplateMatchResult { matched = false, score = 0.0, error = "Invalid binary payload lengths." };

            var targetBytes = new byte[imageLen];
            Buffer.BlockCopy(packet, offset, targetBytes, 0, imageLen);
            var templateBytes = new byte[templateLen];
            Buffer.BlockCopy(packet, offset + imageLen, templateBytes, 0, templateLen);

            double threshold = 0.80;
            object val;
            if (meta.TryGetValue("threshold", out val) && val != null)
                threshold = Convert.ToDouble(val, System.Globalization.CultureInfo.InvariantCulture);

            var scaleList = new List<double>();
            if (meta.TryGetValue("scales", out val) && val != null)
            {
                var enumerable = val as System.Collections.IEnumerable;
                if (enumerable != null && !(val is string))
                {
                    foreach (object item in enumerable)
                        scaleList.Add(Convert.ToDouble(item, System.Globalization.CultureInfo.InvariantCulture));
                }
            }
            if (scaleList.Count == 0)
                scaleList.Add(1.0);

            return MatchBytes(targetBytes, templateBytes, threshold, scaleList.ToArray());
        }

        private static byte[] ReadPacket(Stream stream)
        {
            var header = new byte[4];
            int read = ReadExact(stream, header, 0, 4);
            if (read == 0)
                return null;
            if (read != 4)
                throw new EndOfStreamException("Truncated template frame header.");
            int size = (header[0] << 24) | (header[1] << 16) | (header[2] << 8) | header[3];
            if (size <= 0 || size > MaxPacketBytes)
                throw new InvalidDataException("Invalid template frame size.");
            var payload = new byte[size];
            if (ReadExact(stream, payload, 0, size) != size)
                throw new EndOfStreamException("Truncated template frame payload.");
            return payload;
        }

        private static int ReadExact(Stream stream, byte[] buffer, int offset, int count)
        {
            int total = 0;
            while (total < count)
            {
                int n = stream.Read(buffer, offset + total, count - total);
                if (n == 0)
                    return total;
                total += n;
            }
            return total;
        }

        private static void WritePacket(Stream stream, byte[] payload)
        {
            int size = payload.Length;
            var header = new byte[4];
            header[0] = (byte)((size >> 24) & 0xFF);
            header[1] = (byte)((size >> 16) & 0xFF);
            header[2] = (byte)((size >> 8) & 0xFF);
            header[3] = (byte)(size & 0xFF);
            stream.Write(header, 0, 4);
            stream.Write(payload, 0, size);
            stream.Flush();
        }

        private static TemplateMatchResult HandleRequest(Dictionary<string, object> req)
        {
            if (req == null)
                return new TemplateMatchResult { matched = false, score = 0.0, error = "Empty request." };

            byte[] targetBytes = null;
            byte[] templateBytes = null;
            object val;
            if (req.TryGetValue("image_b64", out val) && val is string)
                targetBytes = Convert.FromBase64String((string)val);
            if (req.TryGetValue("template_b64", out val) && val is string)
                templateBytes = Convert.FromBase64String((string)val);

            if (targetBytes == null || templateBytes == null)
                return new TemplateMatchResult { matched = false, score = 0.0, error = "Missing image_b64 or template_b64." };

            double threshold = 0.80;
            if (req.TryGetValue("threshold", out val) && val != null)
                threshold = Convert.ToDouble(val, System.Globalization.CultureInfo.InvariantCulture);

            var scaleList = new List<double>();
            if (req.TryGetValue("scales", out val) && val != null)
            {
                var enumerable = val as System.Collections.IEnumerable;
                if (enumerable != null && !(val is string))
                {
                    foreach (object item in enumerable)
                        scaleList.Add(Convert.ToDouble(item, System.Globalization.CultureInfo.InvariantCulture));
                }
            }
            if (scaleList.Count == 0)
                scaleList.Add(1.0);

            return MatchBytes(targetBytes, templateBytes, threshold, scaleList.ToArray());
        }

        internal static TemplateMatchResult MatchBytes(byte[] targetBytes, byte[] templateBytes, double threshold, double[] scales)
        {
            var sw = Stopwatch.StartNew();
            if (threshold < 0.0 || threshold > 1.0 || double.IsNaN(threshold))
                return new TemplateMatchResult { matched = false, score = 0.0, error = "Threshold must be in [0, 1]." };

            if (scales == null || scales.Length == 0)
                scales = new double[] { 1.0 };
            if (scales.Length > MaxScalesCount)
                return new TemplateMatchResult { matched = false, score = 0.0, error = "Too many scales requested." };

            foreach (double s in scales)
            {
                if (double.IsNaN(s) || double.IsInfinity(s) || s < MinScale || s > MaxScale)
                    return new TemplateMatchResult { matched = false, score = 0.0, error = "Scale out of allowed range [0.5, 2.0]." };
            }

            using (var targetStream = new MemoryStream(targetBytes, false))
            using (var templateStream = new MemoryStream(templateBytes, false))
            using (var targetBmp = new Bitmap(targetStream))
            using (var templateBmp = new Bitmap(templateStream))
            {
                int imgW = targetBmp.Width;
                int imgH = targetBmp.Height;
                if (imgW <= 0 || imgH <= 0 || (long)imgW * imgH > MaxImagePixels)
                    return new TemplateMatchResult { matched = false, score = 0.0, error = "Target image dimensions exceed limit." };

                if (templateBmp.Width <= 0 || templateBmp.Height <= 0 || (long)templateBmp.Width * templateBmp.Height > MaxTemplatePixels)
                    return new TemplateMatchResult { matched = false, score = 0.0, error = "Template image dimensions exceed limit." };

                float[] imgGray = BitmapToGrayscale(targetBmp);
                double[] imgSum;
                double[] imgSumSq;
                BuildIntegralImages(imgGray, imgW, imgH, out imgSum, out imgSumSq);

                // Downsample target once (2x box filter) for coarse scanning across all scales
                int ds = 2;
                int cW = imgW / ds;
                int cH = imgH / ds;
                float[] cImgGray = null;
                double[] cImgSum = null;
                double[] cImgSumSq = null;
                if (cW >= 8 && cH >= 8)
                {
                    cImgGray = Downsample2x(imgGray, imgW, imgH, cW, cH);
                    BuildIntegralImages(cImgGray, cW, cH, out cImgSum, out cImgSumSq);
                }

                double bestScore = -1.0;
                double bestScale = 1.0;
                int bestX = 0;
                int bestY = 0;
                int bestTw = 0;
                int bestTh = 0;

                foreach (double scale in scales)
                {
                    int tw = Math.Max(1, (int)Math.Round(templateBmp.Width * scale));
                    int th = Math.Max(1, (int)Math.Round(templateBmp.Height * scale));
                    if (tw < 4 || th < 4 || tw > imgW || th > imgH || (long)tw * th > MaxTemplatePixels)
                        continue;

                    float[] tplGray;
                    if (tw == templateBmp.Width && th == templateBmp.Height)
                    {
                        tplGray = BitmapToGrayscale(templateBmp);
                    }
                    else
                    {
                        using (var resized = ResizeBitmap(templateBmp, tw, th))
                            tplGray = BitmapToGrayscale(resized);
                    }

                    double tplNorm;
                    float[] tplZero = CenterTemplate(tplGray, out tplNorm);
                    if (tplNorm < 1e-6)
                        continue;

                    List<Candidate> candidates = null;
                    if (cImgGray != null && tw >= 12 && th >= 12)
                    {
                        int ctw = tw / ds;
                        int cth = th / ds;
                        if (ctw >= 4 && cth >= 4 && ctw <= cW && cth <= cH)
                        {
                            float[] cTplGray = Downsample2x(tplGray, tw, th, ctw, cth);
                            double cTplNorm;
                            float[] cTplZero = CenterTemplate(cTplGray, out cTplNorm);
                            if (cTplNorm >= 1e-6)
                            {
                                double coarseFloor = Math.Min(0.70, Math.Max(0.40, threshold - 0.15));
                                candidates = CoarseScan(cImgGray, cImgSum, cImgSumSq, cW, cH, cTplZero, cTplNorm, ctw, cth, coarseFloor);
                            }
                        }
                    }

                    if (candidates == null)
                    {
                        // Very small template (<12px) or small target: direct full-res coarse scan with step 2 then refine
                        double coarseFloor = Math.Min(0.70, Math.Max(0.40, threshold - 0.15));
                        candidates = ScanWithStep(imgGray, imgSum, imgSumSq, imgW, imgH, tplZero, tplNorm, tw, th, 2, coarseFloor);
                        ds = 1;
                    }

                    int scaleFactor = (cImgGray != null && tw >= 12 && th >= 12 && (tw / 2) >= 4 && (th / 2) >= 4) ? 2 : 1;
                    int maxX = imgW - tw;
                    int maxY = imgH - th;

                    for (int idx = 0; idx < candidates.Count; idx++)
                    {
                        int baseX = candidates[idx].X * scaleFactor;
                        int baseY = candidates[idx].Y * scaleFactor;
                        int xStart = Math.Max(0, baseX - FineRadius);
                        int xEnd = Math.Min(maxX, baseX + FineRadius);
                        int yStart = Math.Max(0, baseY - FineRadius);
                        int yEnd = Math.Min(maxY, baseY + FineRadius);

                        for (int y = yStart; y <= yEnd; y++)
                        {
                            for (int x = xStart; x <= xEnd; x++)
                            {
                                double score = EvaluateNcc(imgGray, imgSum, imgSumSq, imgW, tplZero, tplNorm, tw, th, x, y);
                                if (score > bestScore)
                                {
                                    bestScore = score;
                                    bestScale = scale;
                                    bestX = x;
                                    bestY = y;
                                    bestTw = tw;
                                    bestTh = th;
                                }
                            }
                        }
                    }
                }

                sw.Stop();
                if (bestScore < 0.0) bestScore = 0.0;
                bool isMatched = bestTw > 0 && bestTh > 0 && bestScore >= threshold;

                var result = new TemplateMatchResult
                {
                    matched = isMatched,
                    score = Math.Round(bestScore, 4),
                    scale = bestScale,
                    capture_size = new int[] { imgW, imgH },
                    elapsed_ms = Math.Round(sw.Elapsed.TotalMilliseconds, 2),
                };
                if (isMatched)
                {
                    result.bbox = new int[] { bestX, bestY, bestX + bestTw, bestY + bestTh };
                    result.center_capture = new int[] { bestX + (bestTw / 2), bestY + (bestTh / 2) };
                }
                return result;
            }
        }

        private static Bitmap ResizeBitmap(Bitmap source, int width, int height)
        {
            var dest = new Bitmap(width, height, PixelFormat.Format32bppArgb);
            using (var g = Graphics.FromImage(dest))
            {
                g.InterpolationMode = InterpolationMode.HighQualityBilinear;
                g.PixelOffsetMode = PixelOffsetMode.HighQuality;
                g.CompositingMode = CompositingMode.SourceCopy;
                g.DrawImage(source, 0, 0, width, height);
            }
            return dest;
        }

        private static float[] BitmapToGrayscale(Bitmap source)
        {
            int w = source.Width;
            int h = source.Height;
            Bitmap argb = source;
            bool ownsCopy = false;
            if (source.PixelFormat != PixelFormat.Format32bppArgb &&
                source.PixelFormat != PixelFormat.Format32bppRgb &&
                source.PixelFormat != PixelFormat.Format32bppPArgb)
            {
                argb = new Bitmap(w, h, PixelFormat.Format32bppArgb);
                using (var g = Graphics.FromImage(argb))
                {
                    g.CompositingMode = CompositingMode.SourceCopy;
                    g.DrawImageUnscaled(source, 0, 0);
                }
                ownsCopy = true;
            }

            try
            {
                var rect = new Rectangle(0, 0, w, h);
                BitmapData data = argb.LockBits(rect, ImageLockMode.ReadOnly, PixelFormat.Format32bppArgb);
                try
                {
                    int stride = data.Stride;
                    int byteCount = stride * h;
                    var raw = new byte[byteCount];
                    Marshal.Copy(data.Scan0, raw, 0, byteCount);

                    var gray = new float[w * h];
                    for (int y = 0; y < h; y++)
                    {
                        int rowOff = y * stride;
                        int outOff = y * w;
                        for (int x = 0; x < w; x++)
                        {
                            int p = rowOff + (x * 4);
                            int b = raw[p];
                            int g = raw[p + 1];
                            int r = raw[p + 2];
                            gray[outOff + x] = (float)((77 * r + 150 * g + 29 * b) >> 8);
                        }
                    }
                    return gray;
                }
                finally
                {
                    argb.UnlockBits(data);
                }
            }
            finally
            {
                if (ownsCopy)
                    argb.Dispose();
            }
        }

        private static float[] Downsample2x(float[] src, int w, int h, int dw, int dh)
        {
            var dst = new float[dw * dh];
            for (int y = 0; y < dh; y++)
            {
                int sy = y * 2;
                int row0 = sy * w;
                int row1 = row0 + w;
                int outRow = y * dw;
                for (int x = 0; x < dw; x++)
                {
                    int sx = x * 2;
                    dst[outRow + x] = 0.25f * (src[row0 + sx] + src[row0 + sx + 1] + src[row1 + sx] + src[row1 + sx + 1]);
                }
            }
            return dst;
        }

        private static void BuildIntegralImages(float[] gray, int w, int h, out double[] sum, out double[] sumSq)
        {
            int iw = w + 1;
            sum = new double[iw * (h + 1)];
            sumSq = new double[iw * (h + 1)];

            for (int y = 1; y <= h; y++)
            {
                double rowSum = 0.0;
                double rowSumSq = 0.0;
                int srcRow = (y - 1) * w;
                int dstRow = y * iw;
                int prevRow = (y - 1) * iw;
                for (int x = 1; x <= w; x++)
                {
                    double v = gray[srcRow + x - 1];
                    rowSum += v;
                    rowSumSq += v * v;
                    sum[dstRow + x] = sum[prevRow + x] + rowSum;
                    sumSq[dstRow + x] = sumSq[prevRow + x] + rowSumSq;
                }
            }
        }

        private static float[] CenterTemplate(float[] tpl, out double norm)
        {
            int n = tpl.Length;
            double total = 0.0;
            for (int i = 0; i < n; i++)
                total += tpl[i];
            double mean = total / n;

            var centered = new float[n];
            double sq = 0.0;
            for (int i = 0; i < n; i++)
            {
                double d = tpl[i] - mean;
                centered[i] = (float)d;
                sq += d * d;
            }
            norm = Math.Sqrt(sq);
            return centered;
        }

        private static double EvaluateNcc(
            float[] img, double[] sum, double[] sumSq, int imgW,
            float[] tplZero, double tplNorm, int tw, int th, int x, int y)
        {
            int iw = imgW + 1;
            int x2 = x + tw;
            int y2 = y + th;
            int r1 = y * iw;
            int r2 = y2 * iw;

            double winSum = sum[r2 + x2] - sum[r1 + x2] - sum[r2 + x] + sum[r1 + x];
            double winSumSq = sumSq[r2 + x2] - sumSq[r1 + x2] - sumSq[r2 + x] + sumSq[r1 + x];
            double n = (double)(tw * th);
            double var = winSumSq - (winSum * winSum) / n;
            if (var <= 1e-3 * n)
                return 0.0;

            float num0 = 0.0f;
            float num1 = 0.0f;
            float num2 = 0.0f;
            float num3 = 0.0f;
            int tIdx = 0;
            for (int ty = 0; ty < th; ty++)
            {
                int rowOff = (y + ty) * imgW + x;
                int tx = 0;
                for (; tx <= tw - 4; tx += 4)
                {
                    num0 += img[rowOff + tx] * tplZero[tIdx];
                    num1 += img[rowOff + tx + 1] * tplZero[tIdx + 1];
                    num2 += img[rowOff + tx + 2] * tplZero[tIdx + 2];
                    num3 += img[rowOff + tx + 3] * tplZero[tIdx + 3];
                    tIdx += 4;
                }
                for (; tx < tw; tx++)
                {
                    num0 += img[rowOff + tx] * tplZero[tIdx++];
                }
            }

            double denom = tplNorm * Math.Sqrt(var);
            if (denom <= 1e-9)
                return 0.0;
            return (double)(num0 + num1 + num2 + num3) / denom;
        }

        private static List<Candidate> CoarseScan(
            float[] img, double[] sum, double[] sumSq, int imgW, int imgH,
            float[] tplZero, double tplNorm, int tw, int th, double floorScore)
        {
            return ScanWithStep(img, sum, sumSq, imgW, imgH, tplZero, tplNorm, tw, th, 2, floorScore);
        }

        private static List<Candidate> ScanWithStep(
            float[] img, double[] sum, double[] sumSq, int imgW, int imgH,
            float[] tplZero, double tplNorm, int tw, int th, int step, double floorScore)
        {
            int maxX = imgW - tw;
            int maxY = imgH - th;
            var rawHits = new List<Candidate>();
            Candidate bestOverall = null;

            for (int y = 0; y <= maxY; y += step)
            {
                for (int x = 0; x <= maxX; x += step)
                {
                    double score = EvaluateNcc(img, sum, sumSq, imgW, tplZero, tplNorm, tw, th, x, y);
                    if (bestOverall == null || score > bestOverall.Score)
                        bestOverall = new Candidate { X = x, Y = y, Score = score };
                    if (score >= floorScore)
                        rawHits.Add(new Candidate { X = x, Y = y, Score = score });
                }
            }

            if (rawHits.Count == 0)
            {
                var fallback = new List<Candidate>();
                if (bestOverall != null && bestOverall.Score >= 0.35)
                    fallback.Add(bestOverall);
                return fallback;
            }

            rawHits.Sort(delegate(Candidate a, Candidate b) { return b.Score.CompareTo(a.Score); });

            int nmsRadius = Math.Max(4, Math.Min(tw, th) / 2);
            var selected = new List<Candidate>();
            for (int i = 0; i < rawHits.Count && selected.Count < TopKCandidates; i++)
            {
                var cand = rawHits[i];
                bool near = false;
                for (int j = 0; j < selected.Count; j++)
                {
                    if (Math.Abs(cand.X - selected[j].X) <= nmsRadius && Math.Abs(cand.Y - selected[j].Y) <= nmsRadius)
                    {
                        near = true;
                        break;
                    }
                }
                if (!near)
                    selected.Add(cand);
            }
            return selected;
        }
    }
}
