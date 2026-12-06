using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Reflection;
using System.Text;
using System.Web.Script.Serialization;

namespace GeminiMcpDesktop
{
    internal sealed class LocaleOption
    {
        internal LocaleOption(string code, string nativeName)
        {
            Code = code;
            NativeName = nativeName;
        }

        public string Code { get; private set; }
        public string NativeName { get; private set; }

        public override string ToString()
        {
            return NativeName;
        }
    }

    /// <summary>
    /// Centralized runtime localization engine backed by embedded UTF-8 JSON dictionaries.
    /// Resolution priority:
    /// 1) User preference in %LOCALAPPDATA%\GeminiComputerUseMCP\ui-preferences.json
    /// 2) Package marker package-locale.json in the installation directory
    /// 3) CultureInfo.CurrentUICulture (exact tag, Chinese script/region, or primary language subtag)
    /// 4) Fallback to en-US
    /// </summary>
    internal static class I18n
    {
        internal const string FallbackLocale = "en-US";
        private static readonly UTF8Encoding Utf8Strict = new UTF8Encoding(false, true);
        private static readonly object SyncRoot = new object();

        internal static readonly LocaleOption[] SupportedLocales = new LocaleOption[]
        {
            new LocaleOption("zh-CN", "\u7b80\u4f53\u4e2d\u6587"),
            new LocaleOption("zh-TW", "\u7e41\u9ad4\u4e2d\u6587"),
            new LocaleOption("en-US", "English"),
            new LocaleOption("ja-JP", "\u65e5\u672c\u8a9e"),
            new LocaleOption("ko-KR", "\ud55c\uad6d\uc5b4"),
            new LocaleOption("fr-FR", "Fran\u00e7ais"),
            new LocaleOption("de-DE", "Deutsch"),
            new LocaleOption("it-IT", "Italiano"),
            new LocaleOption("ru-RU", "\u0420\u0443\u0441\u0441\u043a\u0438\u0439")
        };

        private static readonly Dictionary<string, string> BaseFallback = LoadDictionary(FallbackLocale);
        private static readonly Dictionary<string, string> SecondaryFallback = LoadDictionary("zh-CN");

        private static string currentLocale;
        private static Dictionary<string, string> activeStrings;

        static I18n()
        {
            var initial = ResolveDefaultLocale();
            currentLocale = initial;
            activeStrings = LoadDictionary(initial);
        }

        internal static event EventHandler Changed;

        internal static string CurrentLocale
        {
            get
            {
                lock (SyncRoot)
                {
                    return currentLocale;
                }
            }
        }

        internal static string T(string key)
        {
            if (string.IsNullOrEmpty(key))
                return "";

            Dictionary<string, string> current;
            lock (SyncRoot)
            {
                current = activeStrings;
            }

            string value;
            if (current != null && current.TryGetValue(key, out value) && !string.IsNullOrEmpty(value))
                return value;
            if (BaseFallback != null && BaseFallback.TryGetValue(key, out value) && !string.IsNullOrEmpty(value))
                return value;
            if (SecondaryFallback != null && SecondaryFallback.TryGetValue(key, out value) && !string.IsNullOrEmpty(value))
                return value;
            return key;
        }

        internal static string F(string key, params object[] args)
        {
            var template = T(key);
            if (args == null || args.Length == 0)
                return template;
            try
            {
                return string.Format(CultureInfo.InvariantCulture, template, args);
            }
            catch (FormatException)
            {
                return template;
            }
        }

        internal static void SetLocale(string locale, bool persist)
        {
            var normalized = NormalizeSupportedLocale(locale);
            if (normalized == null)
                normalized = FallbackLocale;

            if (persist)
                SaveUserPreference(normalized);

            bool changed = false;
            lock (SyncRoot)
            {
                if (!string.Equals(currentLocale, normalized, StringComparison.OrdinalIgnoreCase))
                {
                    currentLocale = normalized;
                    activeStrings = LoadDictionary(normalized);
                    changed = true;
                }
            }

            if (changed)
            {
                var handler = Changed;
                if (handler != null)
                    handler(null, EventArgs.Empty);
            }
        }

        internal static string GetUserPreferencesPath()
        {
            var localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            if (string.IsNullOrEmpty(localAppData))
            {
                var home = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
                localAppData = Path.Combine(home, "AppData", "Local");
            }
            return Path.Combine(Path.Combine(localAppData, "GeminiComputerUseMCP"), "ui-preferences.json");
        }

        internal static string GetInstallDirectory()
        {
            try
            {
                var entry = Assembly.GetEntryAssembly();
                if (entry != null && !string.IsNullOrEmpty(entry.Location))
                    return Path.GetDirectoryName(Path.GetFullPath(entry.Location));
            }
            catch (Exception) { }
            return AppDomain.CurrentDomain.BaseDirectory;
        }

        internal static string ResolveDefaultLocale()
        {
            var preferred = ReadLocaleField(GetUserPreferencesPath());
            if (preferred != null)
                return preferred;

            var installDir = GetInstallDirectory();
            if (!string.IsNullOrEmpty(installDir))
            {
                var packaged = ReadLocaleField(Path.Combine(installDir, "package-locale.json"));
                if (packaged != null)
                    return packaged;
            }

            var fromCulture = ResolveFromCulture(CultureInfo.CurrentUICulture);
            if (fromCulture != null)
                return fromCulture;

            return FallbackLocale;
        }

        internal static string NormalizeSupportedLocale(string candidate)
        {
            if (string.IsNullOrEmpty(candidate))
                return null;
            var trimmed = candidate.Trim().Replace('_', '-');
            for (var i = 0; i < SupportedLocales.Length; i++)
            {
                if (string.Equals(SupportedLocales[i].Code, trimmed, StringComparison.OrdinalIgnoreCase))
                    return SupportedLocales[i].Code;
            }
            return null;
        }

        internal static string ResolveFromCulture(CultureInfo culture)
        {
            if (culture == null)
                return null;

            var exact = NormalizeSupportedLocale(culture.Name);
            if (exact != null)
                return exact;

            var nameLower = (culture.Name ?? "").Trim().Replace('_', '-').ToLowerInvariant();
            if (nameLower.StartsWith("zh-", StringComparison.Ordinal))
            {
                if (nameLower.IndexOf("hant", StringComparison.Ordinal) >= 0 ||
                    nameLower.IndexOf("-tw", StringComparison.Ordinal) >= 0 ||
                    nameLower.IndexOf("-hk", StringComparison.Ordinal) >= 0 ||
                    nameLower.IndexOf("-mo", StringComparison.Ordinal) >= 0)
                    return "zh-TW";
                return "zh-CN";
            }

            var primary = (culture.TwoLetterISOLanguageName ?? "").ToLowerInvariant();
            switch (primary)
            {
                case "zh": return "zh-CN";
                case "en": return "en-US";
                case "ja": return "ja-JP";
                case "ko": return "ko-KR";
                case "fr": return "fr-FR";
                case "de": return "de-DE";
                case "it": return "it-IT";
                case "ru": return "ru-RU";
                default: return null;
            }
        }

        private static string ReadLocaleField(string path)
        {
            try
            {
                if (string.IsNullOrEmpty(path) || !File.Exists(path))
                    return null;
                var info = new FileInfo(path);
                if (info.Length <= 0 || info.Length > 16384)
                    return null;
                var raw = File.ReadAllText(path, Utf8Strict).TrimStart('\uFEFF');
                var parsed = new JavaScriptSerializer().DeserializeObject(raw) as Dictionary<string, object>;
                object val;
                if (parsed != null && parsed.TryGetValue("locale", out val) && val != null)
                    return NormalizeSupportedLocale(val.ToString());
            }
            catch (Exception) { }
            return null;
        }

        private static void SaveUserPreference(string locale)
        {
            try
            {
                var path = GetUserPreferencesPath();
                var dir = Path.GetDirectoryName(path);
                if (string.IsNullOrEmpty(dir))
                    return;
                Directory.CreateDirectory(dir);
                var payload = new Dictionary<string, object>(StringComparer.Ordinal);
                payload["schema_version"] = 1;
                payload["locale"] = locale;
                var json = new JavaScriptSerializer().Serialize(payload);
                var tmp = Path.Combine(dir, ".ui-preferences-" + Guid.NewGuid().ToString("N") + ".tmp");
                File.WriteAllText(tmp, json, new UTF8Encoding(false));
                if (File.Exists(path))
                    File.Replace(tmp, path, null, true);
                else
                    File.Move(tmp, path);
            }
            catch (Exception) { }
        }

        private static Dictionary<string, string> LoadDictionary(string locale)
        {
            var result = new Dictionary<string, string>(StringComparer.Ordinal);
            var json = ReadLocaleJson(locale);
            if (string.IsNullOrEmpty(json))
                return result;

            try
            {
                var parsed = new JavaScriptSerializer { MaxJsonLength = 1048576, RecursionLimit = 8 }
                    .DeserializeObject(json.TrimStart('\uFEFF')) as Dictionary<string, object>;
                if (parsed == null)
                    return result;
                foreach (var pair in parsed)
                {
                    if (pair.Value != null)
                        result[pair.Key] = pair.Value.ToString();
                }
            }
            catch (Exception) { }
            return result;
        }

        private static string ReadLocaleJson(string locale)
        {
            try
            {
                var installDir = GetInstallDirectory();
                if (!string.IsNullOrEmpty(installDir))
                {
                    var externalPath = Path.Combine(Path.Combine(installDir, "locales"), locale + ".json");
                    if (File.Exists(externalPath))
                        return File.ReadAllText(externalPath, Utf8Strict);
                }
            }
            catch (Exception) { }

            try
            {
                var assembly = Assembly.GetExecutingAssembly();
                var resourceName = "GeminiMcpDesktop.locales." + locale + ".json";
                using (var stream = assembly.GetManifestResourceStream(resourceName))
                {
                    if (stream != null)
                    {
                        using (var reader = new StreamReader(stream, Utf8Strict, true))
                            return reader.ReadToEnd();
                    }
                }
            }
            catch (Exception) { }
            return null;
        }
    }
}
