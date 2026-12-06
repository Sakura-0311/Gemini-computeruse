using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Net;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;

namespace GeminiMcpDesktop
{
    internal sealed class UpdateStatusSnapshot
    {
        public string CurrentVersion;
        public string LatestVersion;
        public bool UpdateAvailable;
        public string ReleaseUrl;
        public string ZipUrl;
        public string ZipName;
        public string Sha256Url;
        public string ETag;
        public string Locale;
        public long LastCheckedAt;
        public bool NotModified;
    }

    internal sealed class UpdateManager
    {
        private const string DefaultRepo = "Sakura-0311/Gemini-computeruse";
        private const string UserAgent = "Gemini-ComputerUse-MCP-Updater/1.0";
        private const int CheckTimeoutMs = 4000;
        private const int DownloadTimeoutMs = 120000;

        private readonly string rootDir;
        private readonly string userDataDir;
        private readonly string stateFilePath;
        private readonly string logFilePath;
        private readonly object sync = new object();
        private UpdateStatusSnapshot current;

        internal UpdateManager(string rootDir)
        {
            this.rootDir = rootDir;
            string localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            if (string.IsNullOrEmpty(localAppData))
                localAppData = Path.GetTempPath();
            userDataDir = Path.Combine(localAppData, "GeminiComputerUseMCP");
            stateFilePath = Path.Combine(userDataDir, "update-state.json");
            logFilePath = Path.Combine(userDataDir, "update.log");
            current = LoadCachedSnapshot();
        }

        internal event EventHandler Updated;

        internal string UserDataDir { get { return userDataDir; } }

        internal UpdateStatusSnapshot Snapshot
        {
            get { lock (sync) { return Clone(current); } }
        }

        internal bool IsCheckDisabled()
        {
            string envFlag = Environment.GetEnvironmentVariable("GEMINI_MCP_DISABLE_UPDATE_CHECK");
            if (!string.IsNullOrEmpty(envFlag))
            {
                string trimmed = envFlag.Trim().ToLowerInvariant();
                if (trimmed == "1" || trimmed == "true" || trimmed == "yes" || trimmed == "on")
                    return true;
            }
            if (ConfigDisablesUpdateCheck(Path.Combine(userDataDir, "config.toml")))
                return true;
            if (!string.IsNullOrEmpty(rootDir) && ConfigDisablesUpdateCheck(Path.Combine(rootDir, ".state", "config.toml")))
                return true;
            return false;
        }

        internal static bool CanTriggerUpdate(ControlActivity activity, bool backendRunning, out string reason)
        {
            if (backendRunning && activity != ControlActivity.Idle)
            {
                reason = I18n.F("update.busy_activity", activity.ToString().ToLowerInvariant());
                return false;
            }
            reason = null;
            return true;
        }

        internal Task<UpdateStatusSnapshot> CheckSilentAsync()
        {
            return Task.Run(delegate
            {
                if (IsCheckDisabled())
                    return Snapshot;
                try
                {
                    var latest = CheckWithETag();
                    var handler = Updated;
                    if (handler != null)
                        handler(this, EventArgs.Empty);
                    return latest;
                }
                catch (Exception)
                {
                    return Snapshot;
                }
            });
        }

        internal UpdateStatusSnapshot CheckWithETag()
        {
            EnsureTls12();
            var cached = LoadCachedSnapshot();
            string repo = Environment.GetEnvironmentVariable("GEMINI_MCP_GITHUB_REPO");
            if (string.IsNullOrEmpty(repo))
                repo = DefaultRepo;
            string apiUrl = "https://api.github.com/repos/" + repo.Trim() + "/releases/latest";

            var req = (HttpWebRequest)WebRequest.Create(apiUrl);
            req.Method = "GET";
            req.Accept = "application/vnd.github+json";
            req.UserAgent = UserAgent;
            req.Timeout = CheckTimeoutMs;
            req.ReadWriteTimeout = CheckTimeoutMs;
            string activeLocale = I18n.CurrentLocale;
            if (!string.IsNullOrEmpty(cached.ETag) &&
                string.Equals(cached.Locale ?? "", activeLocale, StringComparison.OrdinalIgnoreCase))
                req.Headers[HttpRequestHeader.IfNoneMatch] = cached.ETag;

            long nowEpoch = DateTimeOffset.UtcNow.ToUnixTimeSeconds();
            try
            {
                using (var resp = (HttpWebResponse)req.GetResponse())
                using (var stream = resp.GetResponseStream())
                using (var reader = new StreamReader(stream, Encoding.UTF8))
                {
                    string body = reader.ReadToEnd();
                    string newEtag = resp.Headers["ETag"];
                    var parsed = ParseReleaseResponse(body, string.IsNullOrEmpty(newEtag) ? cached.ETag : newEtag, nowEpoch, activeLocale);
                    SaveCachedSnapshot(parsed);
                    lock (sync) { current = parsed; }
                    return Clone(parsed);
                }
            }
            catch (WebException ex)
            {
                var httpResp = ex.Response as HttpWebResponse;
                if (httpResp != null && httpResp.StatusCode == HttpStatusCode.NotModified)
                {
                    cached.LastCheckedAt = nowEpoch;
                    cached.NotModified = true;
                    cached.CurrentVersion = GetLocalVersion();
                    cached.UpdateAvailable = !string.IsNullOrEmpty(cached.LatestVersion) &&
                        IsNewerVersion(cached.LatestVersion, cached.CurrentVersion);
                    SaveCachedSnapshot(cached);
                    lock (sync) { current = cached; }
                    return Clone(cached);
                }
                throw;
            }
        }

        internal async Task<string> StageAndLaunchUpdateAsync(
            Func<bool> canProceedIdle,
            Func<Task> stopServicesAsync,
            Action exitForRestart)
        {
            string reason;
            if (!canProceedIdle())
                return I18n.T("update.busy_idle");

            var snapshot = await Task.Run(delegate { return CheckWithETag(); });
            if (!snapshot.UpdateAvailable || string.IsNullOrEmpty(snapshot.ZipUrl) || string.IsNullOrEmpty(snapshot.Sha256Url))
                return I18n.F("update.already_latest_short", GetLocalVersion());

            if (string.IsNullOrEmpty(rootDir) || !Directory.Exists(rootDir))
                return I18n.T("update.no_install_dir");

            string stagingDir = Path.Combine(Path.GetTempPath(), "gcu-update-" + snapshot.LatestVersion + "-" + Guid.NewGuid().ToString("N").Substring(0, 8));
            Directory.CreateDirectory(stagingDir);
            string payloadDir = null;

            try
            {
                await Task.Run(delegate
                {
                    EnsureTls12();
                    string shaText = DownloadString(snapshot.Sha256Url, DownloadTimeoutMs);
                    string expectedHash = ParseSha256(shaText, snapshot.ZipName);
                    string zipPath = Path.Combine(stagingDir, snapshot.ZipName);
                    DownloadFile(snapshot.ZipUrl, zipPath, DownloadTimeoutMs);

                    if (!VerifySha256(zipPath, expectedHash))
                        throw new InvalidOperationException(I18n.T("update.sha_mismatch"));

                    string extractRoot = Path.Combine(stagingDir, "extracted");
                    Directory.CreateDirectory(extractRoot);
                    ZipFile.ExtractToDirectory(zipPath, extractRoot);
                    string[] subDirs = Directory.GetDirectories(extractRoot);
                    string[] subFiles = Directory.GetFiles(extractRoot);
                    payloadDir = (subDirs.Length == 1 && subFiles.Length == 0) ? subDirs[0] : extractRoot;
                });
            }
            catch (Exception ex)
            {
                try { Directory.Delete(stagingDir, true); } catch (Exception) { }
                return I18n.F("update.prepare_failed", ex.Message);
            }

            if (!canProceedIdle())
            {
                try { Directory.Delete(stagingDir, true); } catch (Exception) { }
                return I18n.T("update.task_started_cancel");
            }

            try
            {
                await stopServicesAsync();
            }
            catch (Exception ex)
            {
                try { Directory.Delete(stagingDir, true); } catch (Exception) { }
                return I18n.F("update.stop_failed", ex.Message);
            }

            string exeLocation = Assembly.GetEntryAssembly() != null
                ? Assembly.GetEntryAssembly().Location
                : Path.Combine(rootDir, "Gemini MCP.exe");
            string workerScript = BuildWorkerScript(
                Process.GetCurrentProcess().Id,
                rootDir,
                payloadDir,
                stagingDir,
                Path.Combine(stagingDir, "backup"),
                logFilePath,
                exeLocation);

            string workerPath = Path.Combine(stagingDir, "update-worker.ps1");
            File.WriteAllText(workerPath, workerScript, new UTF8Encoding(true));

            var psi = new ProcessStartInfo
            {
                FileName = "powershell.exe",
                Arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File \"" + workerPath + "\"",
                WorkingDirectory = userDataDir,
                UseShellExecute = false,
                CreateNoWindow = true
            };
            Directory.CreateDirectory(userDataDir);
            Process.Start(psi);

            if (exitForRestart != null)
                exitForRestart();

            reason = null;
            return reason;
        }

        private UpdateStatusSnapshot ParseReleaseResponse(string jsonBody, string etag, long nowEpoch, string preferredLocale)
        {
            var serializer = new JavaScriptSerializer();
            var root = serializer.Deserialize<Dictionary<string, object>>(jsonBody);
            if (root == null)
                throw new InvalidDataException("Empty release JSON.");

            string tag = root.ContainsKey("tag_name") && root["tag_name"] != null ? root["tag_name"].ToString().Trim() : "";
            string latestVersion = tag.TrimStart('v', 'V');
            string htmlUrl = root.ContainsKey("html_url") && root["html_url"] != null ? root["html_url"].ToString() : "";

            string activeLocale = I18n.NormalizeSupportedLocale(preferredLocale) ?? I18n.CurrentLocale;
            var zipAssets = new List<KeyValuePair<string, string>>();
            string shaUrl = null;
            bool hasShaSumsTxt = false;

            if (root.ContainsKey("assets") && root["assets"] is IEnumerable)
            {
                foreach (object item in (IEnumerable)root["assets"])
                {
                    var asset = item as Dictionary<string, object>;
                    if (asset == null) continue;
                    string name = asset.ContainsKey("name") && asset["name"] != null ? asset["name"].ToString() : "";
                    string dl = asset.ContainsKey("browser_download_url") && asset["browser_download_url"] != null
                        ? asset["browser_download_url"].ToString() : "";
                    string lower = name.ToLowerInvariant();
                    if (lower.EndsWith(".zip") && !string.IsNullOrEmpty(dl))
                    {
                        zipAssets.Add(new KeyValuePair<string, string>(name, dl));
                    }
                    else if (lower == "sha256sums.txt")
                    {
                        shaUrl = dl;
                        hasShaSumsTxt = true;
                    }
                    else if ((lower == "sha256sums" || lower.EndsWith(".sha256")) && !hasShaSumsTxt)
                    {
                        shaUrl = dl;
                    }
                }
            }

            string zipUrl = null;
            string zipName = null;
            SelectBestZipAsset(zipAssets, activeLocale, out zipName, out zipUrl);

            string localVer = GetLocalVersion();
            return new UpdateStatusSnapshot
            {
                CurrentVersion = localVer,
                LatestVersion = latestVersion,
                UpdateAvailable = !string.IsNullOrEmpty(latestVersion) && IsNewerVersion(latestVersion, localVer),
                ReleaseUrl = htmlUrl,
                ZipUrl = zipUrl,
                ZipName = zipName,
                Sha256Url = shaUrl,
                ETag = etag,
                Locale = activeLocale,
                LastCheckedAt = nowEpoch,
                NotModified = false
            };
        }

        private static void SelectBestZipAsset(
            List<KeyValuePair<string, string>> zipAssets,
            string activeLocale,
            out string zipName,
            out string zipUrl)
        {
            zipName = null;
            zipUrl = null;
            if (zipAssets == null || zipAssets.Count == 0)
                return;

            var suffixes = new List<string>();
            if (!string.IsNullOrEmpty(activeLocale))
                suffixes.Add("-win64-" + activeLocale.ToLowerInvariant() + ".zip");
            suffixes.Add("-win64-en-us.zip");
            suffixes.Add("-win64-zh-cn.zip");
            suffixes.Add("-win64.zip");

            for (int s = 0; s < suffixes.Count; s++)
            {
                string suffix = suffixes[s];
                for (int i = 0; i < zipAssets.Count; i++)
                {
                    if (zipAssets[i].Key.ToLowerInvariant().EndsWith(suffix, StringComparison.Ordinal))
                    {
                        zipName = zipAssets[i].Key;
                        zipUrl = zipAssets[i].Value;
                        return;
                    }
                }
            }

            zipName = zipAssets[0].Key;
            zipUrl = zipAssets[0].Value;
        }

        private string GetLocalVersion()
        {
            if (!string.IsNullOrEmpty(rootDir))
            {
                string initPath = Path.Combine(rootDir, "src", "gemini_computer_use", "__init__.py");
                if (File.Exists(initPath))
                {
                    try
                    {
                        string content = File.ReadAllText(initPath, Encoding.UTF8);
                        var m = Regex.Match(content, "VERSION\\s*=\\s*\"([^\"]+)\"");
                        if (m.Success)
                            return m.Groups[1].Value.Trim();
                    }
                    catch (Exception) { }
                }
            }
            var asmVer = Assembly.GetExecutingAssembly().GetName().Version;
            if (asmVer != null)
                return asmVer.Major + "." + asmVer.Minor + "." + asmVer.Build;
            return "1.7.5";
        }

        private static bool IsNewerVersion(string remote, string local)
        {
            int[] r = ParseVerParts(remote);
            int[] l = ParseVerParts(local);
            if (r == null || l == null) return false;
            int len = Math.Max(r.Length, l.Length);
            for (int i = 0; i < len; i++)
            {
                int rv = i < r.Length ? r[i] : 0;
                int lv = i < l.Length ? l[i] : 0;
                if (rv != lv) return rv > lv;
            }
            return false;
        }

        private static int[] ParseVerParts(string ver)
        {
            if (string.IsNullOrEmpty(ver)) return null;
            var m = Regex.Match(ver.Trim(), @"^v?(\d+(?:\.\d+)*)");
            if (!m.Success) return null;
            string[] parts = m.Groups[1].Value.Split('.');
            var nums = new int[parts.Length];
            for (int i = 0; i < parts.Length; i++)
                nums[i] = int.Parse(parts[i], System.Globalization.CultureInfo.InvariantCulture);
            return nums;
        }

        private static bool ConfigDisablesUpdateCheck(string path)
        {
            if (!File.Exists(path)) return false;
            try
            {
                string text = File.ReadAllText(path, Encoding.UTF8);
                return Regex.IsMatch(text, @"(?m)^\s*disable_update_check\s*=\s*true\b");
            }
            catch (Exception)
            {
                return false;
            }
        }

        private UpdateStatusSnapshot LoadCachedSnapshot()
        {
            string localVer = GetLocalVersion();
            var empty = new UpdateStatusSnapshot { CurrentVersion = localVer };
            if (!File.Exists(stateFilePath))
                return empty;
            try
            {
                var serializer = new JavaScriptSerializer();
                var dict = serializer.Deserialize<Dictionary<string, object>>(File.ReadAllText(stateFilePath, Encoding.UTF8));
                if (dict == null) return empty;
                string latest = dict.ContainsKey("latest_version") && dict["latest_version"] != null ? dict["latest_version"].ToString() : null;
                return new UpdateStatusSnapshot
                {
                    CurrentVersion = localVer,
                    LatestVersion = latest,
                    UpdateAvailable = !string.IsNullOrEmpty(latest) && IsNewerVersion(latest, localVer),
                    ReleaseUrl = dict.ContainsKey("release_url") && dict["release_url"] != null ? dict["release_url"].ToString() : null,
                    ZipUrl = dict.ContainsKey("zip_url") && dict["zip_url"] != null ? dict["zip_url"].ToString() : null,
                    ZipName = dict.ContainsKey("zip_name") && dict["zip_name"] != null ? dict["zip_name"].ToString() : null,
                    Sha256Url = dict.ContainsKey("sha256_url") && dict["sha256_url"] != null ? dict["sha256_url"].ToString() : null,
                    ETag = dict.ContainsKey("etag") && dict["etag"] != null ? dict["etag"].ToString() : null,
                    Locale = dict.ContainsKey("locale") && dict["locale"] != null ? dict["locale"].ToString() : null,
                    LastCheckedAt = dict.ContainsKey("last_checked_at") && dict["last_checked_at"] != null ? Convert.ToInt64(dict["last_checked_at"]) : 0
                };
            }
            catch (Exception)
            {
                return empty;
            }
        }

        private void SaveCachedSnapshot(UpdateStatusSnapshot snap)
        {
            try
            {
                Directory.CreateDirectory(userDataDir);
                var payload = new Dictionary<string, object>
                {
                    { "etag", snap.ETag ?? "" },
                    { "locale", snap.Locale ?? "" },
                    { "last_checked_at", snap.LastCheckedAt },
                    { "latest_version", snap.LatestVersion },
                    { "update_available", snap.UpdateAvailable },
                    { "release_url", snap.ReleaseUrl },
                    { "zip_url", snap.ZipUrl },
                    { "zip_name", snap.ZipName },
                    { "sha256_url", snap.Sha256Url }
                };
                string json = new JavaScriptSerializer().Serialize(payload);
                string tmp = Path.Combine(userDataDir, ".update-state-" + Guid.NewGuid().ToString("N") + ".tmp");
                File.WriteAllText(tmp, json, new UTF8Encoding(false));
                if (File.Exists(stateFilePath))
                    File.Replace(tmp, stateFilePath, null);
                else
                    File.Move(tmp, stateFilePath);
            }
            catch (Exception) { }
        }

        private static string DownloadString(string url, int timeoutMs)
        {
            var req = (HttpWebRequest)WebRequest.Create(url);
            req.Method = "GET";
            req.UserAgent = UserAgent;
            req.Timeout = timeoutMs;
            req.ReadWriteTimeout = timeoutMs;
            using (var resp = (HttpWebResponse)req.GetResponse())
            using (var stream = resp.GetResponseStream())
            using (var reader = new StreamReader(stream, Encoding.UTF8))
                return reader.ReadToEnd();
        }

        private static void DownloadFile(string url, string destPath, int timeoutMs)
        {
            var req = (HttpWebRequest)WebRequest.Create(url);
            req.Method = "GET";
            req.UserAgent = UserAgent;
            req.Timeout = timeoutMs;
            req.ReadWriteTimeout = timeoutMs;
            using (var resp = (HttpWebResponse)req.GetResponse())
            using (var src = resp.GetResponseStream())
            using (var dst = File.Create(destPath))
                src.CopyTo(dst);
        }

        private static string ParseSha256(string text, string targetFileName)
        {
            string fallback = null;
            string[] lines = text.Split(new[] { '\r', '\n' }, StringSplitOptions.RemoveEmptyEntries);
            foreach (string rawLine in lines)
            {
                string[] parts = rawLine.Trim().Split(new[] { ' ', '\t' }, StringSplitOptions.RemoveEmptyEntries);
                if (parts.Length == 0) continue;
                string digest = parts[0].ToLowerInvariant();
                if (!Regex.IsMatch(digest, "^[0-9a-f]{64}$")) continue;
                if (fallback == null) fallback = digest;
                if (parts.Length == 1 || string.IsNullOrEmpty(targetFileName))
                    return digest;
                string listed = parts[parts.Length - 1].TrimStart('*');
                int slash = Math.Max(listed.LastIndexOf('/'), listed.LastIndexOf('\\'));
                if (slash >= 0) listed = listed.Substring(slash + 1);
                if (string.Equals(listed, targetFileName, StringComparison.OrdinalIgnoreCase))
                    return digest;
            }
            if (fallback != null) return fallback;
            throw new InvalidDataException(I18n.T("update.sha_missing"));
        }

        private static bool VerifySha256(string filePath, string expectedHex)
        {
            using (var sha = SHA256.Create())
            using (var stream = File.OpenRead(filePath))
            {
                byte[] hash = sha.ComputeHash(stream);
                var sb = new StringBuilder(64);
                foreach (byte b in hash)
                    sb.Append(b.ToString("x2"));
                return string.Equals(sb.ToString(), expectedHex.Trim(), StringComparison.OrdinalIgnoreCase);
            }
        }

        private static string BuildWorkerScript(
            int targetPid, string installDir, string payloadDir,
            string stagingDir, string backupDir, string logPath, string restartExe)
        {
            var sb = new StringBuilder();
            sb.AppendLine("$ErrorActionPreference = 'Stop'");
            sb.AppendLine("$TargetPid = " + targetPid);
            sb.AppendLine("$InstallDir = '" + installDir.Replace("'", "''") + "'");
            sb.AppendLine("$PayloadDir = '" + payloadDir.Replace("'", "''") + "'");
            sb.AppendLine("$StagingDir = '" + stagingDir.Replace("'", "''") + "'");
            sb.AppendLine("$BackupDir = '" + backupDir.Replace("'", "''") + "'");
            sb.AppendLine("$LogPath = '" + logPath.Replace("'", "''") + "'");
            sb.AppendLine("$RestartExe = '" + restartExe.Replace("'", "''") + "'");
            sb.AppendLine("$PreservedDirs = @('.state', '.venv', '.venv-external-attempt', 'dist', 'work')");
            sb.AppendLine("$PreservedFiles = @('policy.json', 'mcp-endpoint.json', 'oauth-clients.json', '.env')");
            sb.AppendLine("$PreservedSuffixes = @('.dpapi', '.log', '.key', '.pem', '.sqlite', '.sqlite3', '.db')");
            sb.AppendLine("New-Item -ItemType Directory -Force -Path (Split-Path -Parent $LogPath) | Out-Null");
            sb.AppendLine("function Write-Log([string]$Msg) { Add-Content -LiteralPath $LogPath -Value \"[$((Get-Date).ToString('yyyy-MM-ddTHH:mm:ssK'))] $Msg\" -Encoding UTF8 }");
            sb.AppendLine("function Test-Preserved([string]$Rel) {");
            sb.AppendLine("  $n = $Rel.Replace('/', '\\').TrimStart('\\'); $parts = $n.Split('\\')");
            sb.AppendLine("  if ($parts.Count -gt 0 -and ($PreservedDirs -contains $parts[0])) { return $true }");
            sb.AppendLine("  $leaf = $parts[$parts.Count - 1]");
            sb.AppendLine("  if ($PreservedFiles -contains $leaf) { return $true }");
            sb.AppendLine("  foreach ($s in $PreservedSuffixes) { if ($leaf.EndsWith($s, [StringComparison]::OrdinalIgnoreCase)) { return $true } }");
            sb.AppendLine("  return $false");
            sb.AppendLine("}");
            sb.AppendLine("Write-Log \"Desktop updater started (TargetPid=$TargetPid, InstallDir=$InstallDir)\"");
            sb.AppendLine("$TargetExe = [IO.Path]::GetFullPath((Join-Path $InstallDir 'Gemini MCP.exe'))");
            sb.AppendLine("function Get-InstallExeProcs() {");
            sb.AppendLine("  try {");
            sb.AppendLine("    return @(Get-CimInstance Win32_Process -Filter \"Name = 'Gemini MCP.exe'\" -ErrorAction SilentlyContinue | Where-Object {");
            sb.AppendLine("      $_.ExecutablePath -and [string]::Equals([IO.Path]::GetFullPath($_.ExecutablePath), $TargetExe, [StringComparison]::OrdinalIgnoreCase)");
            sb.AppendLine("    })");
            sb.AppendLine("  } catch { return @() }");
            sb.AppendLine("}");
            sb.AppendLine("function Copy-WithRetry([string]$Src, [string]$Dst, [int]$MaxAttempts = 5, [int]$DelayMs = 200) {");
            sb.AppendLine("  for ($attempt = 1; $attempt -le $MaxAttempts; $attempt++) {");
            sb.AppendLine("    try { Copy-Item -LiteralPath $Src -Destination $Dst -Force; return }");
            sb.AppendLine("    catch {");
            sb.AppendLine("      if ($attempt -ge $MaxAttempts) { throw }");
            sb.AppendLine("      Write-Log \"WARN: Copy retry $attempt/$MaxAttempts for $Dst ($($_.Exception.Message))\"");
            sb.AppendLine("      Start-Sleep -Milliseconds $DelayMs");
            sb.AppendLine("    }");
            sb.AppendLine("  }");
            sb.AppendLine("}");
            sb.AppendLine("$deadline = (Get-Date).AddSeconds(30)");
            sb.AppendLine("while ($true) {");
            sb.AppendLine("  $mainAlive = Get-Process -Id $TargetPid -ErrorAction SilentlyContinue");
            sb.AppendLine("  $sameExeProcs = @(Get-InstallExeProcs)");
            sb.AppendLine("  if (-not $mainAlive -and $sameExeProcs.Count -eq 0) { break }");
            sb.AppendLine("  if ((Get-Date) -gt $deadline) { Write-Log \"ERROR: Timeout waiting for PID $TargetPid or Gemini MCP.exe ($($sameExeProcs.Count) running)\"; exit 2 }");
            sb.AppendLine("  Start-Sleep -Milliseconds 250");
            sb.AppendLine("}");
            sb.AppendLine("Start-Sleep -Milliseconds 300");
            sb.AppendLine("New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null");
            sb.AppendLine("$copied = New-Object System.Collections.Generic.List[string]");
            sb.AppendLine("try {");
            sb.AppendLine("  foreach ($src in (Get-ChildItem -LiteralPath $PayloadDir -Recurse -File)) {");
            sb.AppendLine("    $rel = $src.FullName.Substring($PayloadDir.Length).TrimStart('\\', '/')");
            sb.AppendLine("    if (Test-Preserved $rel) { Write-Log \"Skipped preserved: $rel\"; continue }");
            sb.AppendLine("    $dst = Join-Path $InstallDir $rel");
            sb.AppendLine("    if (Test-Path -LiteralPath $dst) {");
            sb.AppendLine("      $bak = Join-Path $BackupDir $rel");
            sb.AppendLine("      New-Item -ItemType Directory -Force -Path (Split-Path -Parent $bak) | Out-Null");
            sb.AppendLine("      Copy-Item -LiteralPath $dst -Destination $bak -Force");
            sb.AppendLine("    }");
            sb.AppendLine("    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dst) | Out-Null");
            sb.AppendLine("    Copy-WithRetry $src.FullName $dst");
            sb.AppendLine("    $copied.Add($rel)");
            sb.AppendLine("  }");
            sb.AppendLine("  Write-Log \"Applied $($copied.Count) files.\"");
            sb.AppendLine("  if ($RestartExe -and (Test-Path -LiteralPath $RestartExe)) { Start-Process -FilePath $RestartExe -WorkingDirectory $InstallDir | Out-Null }");
            sb.AppendLine("  Write-Log \"Desktop update finished.\"");
            sb.AppendLine("} catch {");
            sb.AppendLine("  Write-Log \"ERROR: $($_.Exception.Message). Rolling back...\"");
            sb.AppendLine("  foreach ($rel in $copied) {");
            sb.AppendLine("    $dst = Join-Path $InstallDir $rel; $bak = Join-Path $BackupDir $rel");
            sb.AppendLine("    try {");
            sb.AppendLine("      if (Test-Path -LiteralPath $bak) { Copy-WithRetry $bak $dst }");
            sb.AppendLine("      elseif (Test-Path -LiteralPath $dst) { Remove-Item -LiteralPath $dst -Force -ErrorAction SilentlyContinue }");
            sb.AppendLine("    } catch { Write-Log \"WARN: Rollback error for ${rel}: $($_.Exception.Message)\" }");
            sb.AppendLine("  }");
            sb.AppendLine("  exit 1");
            sb.AppendLine("} finally { Remove-Item -LiteralPath $StagingDir -Recurse -Force -ErrorAction SilentlyContinue }");
            return sb.ToString();
        }

        private static void EnsureTls12()
        {
            try { ServicePointManager.SecurityProtocol |= (SecurityProtocolType)3072; }
            catch (Exception) { }
        }

        private static UpdateStatusSnapshot Clone(UpdateStatusSnapshot s)
        {
            return new UpdateStatusSnapshot
            {
                CurrentVersion = s.CurrentVersion,
                LatestVersion = s.LatestVersion,
                UpdateAvailable = s.UpdateAvailable,
                ReleaseUrl = s.ReleaseUrl,
                ZipUrl = s.ZipUrl,
                ZipName = s.ZipName,
                Sha256Url = s.Sha256Url,
                ETag = s.ETag,
                Locale = s.Locale,
                LastCheckedAt = s.LastCheckedAt,
                NotModified = s.NotModified
            };
        }
    }
}
