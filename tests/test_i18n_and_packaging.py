"""Tests for 9-language UI localization, documentation, workflow YAML, and per-locale packaging."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest
import zipfile

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCALES = ("zh-CN", "zh-TW", "en-US", "ja-JP", "ko-KR", "fr-FR", "de-DE", "it-IT", "ru-RU")
PLACEHOLDER_RE = re.compile(r"\{\d+\}")


class I18nAndPackagingTests(unittest.TestCase):
    def test_locale_json_dictionaries_parity_and_placeholders(self):
        locales_dir = REPO_ROOT / "desktop" / "locales"
        loaded: dict[str, dict[str, str]] = {}
        for loc in LOCALES:
            path = locales_dir / f"{loc}.json"
            self.assertTrue(path.is_file(), f"Missing locale file: {path}")
            raw = path.read_text(encoding="utf-8")
            self.assertFalse(raw.startswith("\ufeff"), f"Unexpected BOM in {path}")
            data = json.loads(raw)
            self.assertIsInstance(data, dict)
            loaded[loc] = data

        ref_keys = set(loaded["zh-CN"].keys())
        self.assertGreaterEqual(len(ref_keys), 250)
        for loc, data in loaded.items():
            self.assertEqual(set(data.keys()), ref_keys, f"Key mismatch for {loc}")
            for key, value in data.items():
                self.assertIsInstance(value, str)
                self.assertTrue(value.strip(), f"Empty string in {loc}:{key}")
                self.assertEqual(
                    sorted(PLACEHOLDER_RE.findall(value)),
                    sorted(PLACEHOLDER_RE.findall(loaded["zh-CN"][key])),
                    f"Placeholder mismatch in {loc}:{key}",
                )

    def test_locale_onboarding_docs_present_and_utf8(self):
        docs_dir = REPO_ROOT / "docs" / "locales"
        for loc in LOCALES:
            doc_path = docs_dir / f"README.{loc}.md"
            self.assertTrue(doc_path.is_file(), f"Missing doc for {loc}: {doc_path}")
            text = doc_path.read_text(encoding="utf-8")
            self.assertIn(loc, text)
            self.assertIn("--stdio", text)
            self.assertIn("GeminiComputerUseMCP", text)

    def test_release_workflow_yaml_and_readme_registry_marker(self):
        workflow_path = REPO_ROOT / ".github" / "workflows" / "release.yml"
        workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        jobs = workflow["jobs"]
        self.assertIn("publish-pypi", jobs)
        self.assertIn("publish-mcp-registry", jobs)
        self.assertEqual(jobs["publish-pypi"]["environment"], "pypi")
        self.assertEqual(jobs["publish-pypi"]["permissions"]["id-token"], "write")
        pypi_step_with = jobs["publish-pypi"]["steps"][-1].get("with", {})
        self.assertNotIn("password", pypi_step_with)
        self.assertEqual(
            jobs["publish-mcp-registry"]["needs"],
            ["publish-github-release", "publish-pypi"],
        )

        release_body = jobs["publish-github-release"]["steps"][-1]["with"]["body"]
        for loc in LOCALES:
            self.assertIn(f"-win64-{loc}.zip", release_body)

        readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("<!-- mcp-name: io.github.Sakura-0311/gemini-computer-use-mcp -->", readme_text)
        for loc in LOCALES:
            self.assertIn(loc, readme_text)
            self.assertIn(f"docs/locales/README.{loc}.md", readme_text)

    def test_compiled_exe_embeds_all_locales_and_loads_xaml(self):
        exe_path = REPO_ROOT / "Gemini MCP.exe"
        self.assertTrue(exe_path.is_file(), "Gemini MCP.exe must be built before running smoke check.")
        ps_script = f"""
$ErrorActionPreference = 'Stop'
$asm = [Reflection.Assembly]::LoadFile('{str(exe_path).replace("'", "''")}')
$resources = $asm.GetManifestResourceNames()
foreach ($loc in @({", ".join("'" + l + "'" for l in LOCALES)})) {{
    $expected = "GeminiMcpDesktop.locales.$loc.json"
    if ($resources -notcontains $expected) {{
        throw "Missing embedded resource: $expected"
    }}
}}
Add-Type -AssemblyName PresentationFramework
Add-Type -AssemblyName PresentationCore
Add-Type -AssemblyName WindowsBase
$stream = $asm.GetManifestResourceStream('GeminiMcpDesktop.View.xaml')
$win = [System.Windows.Markup.XamlReader]::Load($stream)
$stream.Dispose()
if ($null -eq $win.FindName('LanguageSelector')) {{
    throw 'Missing LanguageSelector control in View.xaml'
}}
$win.Close()

$i18n = $asm.GetType('GeminiMcpDesktop.I18n')
$resolveCulture = $i18n.GetMethod('ResolveFromCulture', [Reflection.BindingFlags]'Static,NonPublic')
if ($resolveCulture.Invoke($null, @([System.Globalization.CultureInfo]::GetCultureInfo('de-AT'))) -ne 'de-DE') {{
    throw 'de-AT should fall back to de-DE'
}}
if ($resolveCulture.Invoke($null, @([System.Globalization.CultureInfo]::GetCultureInfo('zh-HK'))) -ne 'zh-TW') {{
    throw 'zh-HK should map to zh-TW'
}}
if ($resolveCulture.Invoke($null, @([System.Globalization.CultureInfo]::GetCultureInfo('fr-CA'))) -ne 'fr-FR') {{
    throw 'fr-CA should fall back to fr-FR'
}}
$payloadJson = @'
{{
  "tag_name": "v1.9.0",
  "html_url": "https://github.com/Sakura-0311/Gemini-computeruse/releases/tag/v1.9.0",
  "assets": [
    {{"name": "Gemini-Computer-Use-MCP-v1.9.0-win64-en-US.zip", "browser_download_url": "https://example.invalid/en-US.zip"}},
    {{"name": "Gemini-Computer-Use-MCP-v1.9.0-win64-de-DE.zip", "browser_download_url": "https://example.invalid/de-DE.zip"}},
    {{"name": "Gemini-Computer-Use-MCP-v1.9.0-win64-zh-CN.zip", "browser_download_url": "https://example.invalid/zh-CN.zip"}},
    {{"name": "SHA256SUMS.txt", "browser_download_url": "https://example.invalid/SHA256SUMS.txt"}}
  ]
}}
'@
$umType = $asm.GetType('GeminiMcpDesktop.UpdateManager')
$umCtor = $umType.GetConstructor([Reflection.BindingFlags]'Instance,NonPublic', $null, @([string]), $null)
$um = $umCtor.Invoke(@([string]'{str(REPO_ROOT).replace("'", "''")}'))
$parseMethod = $umType.GetMethod('ParseReleaseResponse', [Reflection.BindingFlags]'Instance,NonPublic')
$snapDe = $parseMethod.Invoke($um, @($payloadJson, '"e1"', [int64]100, 'de-DE'))
if ($snapDe.ZipName -ne 'Gemini-Computer-Use-MCP-v1.9.0-win64-de-DE.zip') {{
    throw "C# UpdateManager picked wrong asset for de-DE: $($snapDe.ZipName)"
}}
$snapFallback = $parseMethod.Invoke($um, @($payloadJson, '"e2"', [int64]100, 'ru-RU'))
if ($snapFallback.ZipName -ne 'Gemini-Computer-Use-MCP-v1.9.0-win64-en-US.zip') {{
    throw "C# UpdateManager fallback failed for missing ru-RU: $($snapFallback.ZipName)"
}}
Write-Output 'OK'
"""
        with TemporaryDirectory() as tmp:
            ps_file = Path(tmp) / "smoke.ps1"
            ps_file.write_text(ps_script, encoding="utf-8-sig")
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-File", str(ps_file)],
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("OK", proc.stdout)

    def test_build_release_zip_per_locale_isolated_output(self):
        script_path = REPO_ROOT / "scripts" / "build_release_zip.ps1"
        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "dist"
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(script_path),
                    "-Version",
                    "9.9.9",
                    "-OutputDir",
                    str(out_dir),
                    "-Locales",
                    "en-US,ru-RU",
                ],
                text=True,
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stdout={proc.stdout}\nstderr={proc.stderr}")

            sums_path = out_dir / "SHA256SUMS.txt"
            self.assertTrue(sums_path.is_file())
            sums_text = sums_path.read_text(encoding="utf-8")

            for loc, expected_marker in (("en-US", "English Quick Start"), ("ru-RU", "Краткое руководство")):
                zip_name = f"Gemini-Computer-Use-MCP-v9.9.9-win64-{loc}.zip"
                zip_path = out_dir / zip_name
                self.assertTrue(zip_path.is_file())
                digest = sha256(zip_path.read_bytes()).hexdigest().lower()
                self.assertIn(f"{digest}  {zip_name}", sums_text)

                prefix = f"Gemini-Computer-Use-MCP-v9.9.9-win64-{loc}/"
                with zipfile.ZipFile(zip_path, "r") as zf:
                    names = set(zf.namelist())
                    self.assertIn(f"{prefix}Gemini MCP.exe", names)
                    self.assertIn(f"{prefix}package-locale.json", names)
                    self.assertIn(f"{prefix}README.md", names)
                    self.assertIn(f"{prefix}QuickStart.txt", names)
                    self.assertFalse(any(n.endswith("/.env") or "/.state/" in n or "oauth-clients.json" in n for n in names))

                    pkg_loc = json.loads(zf.read(f"{prefix}package-locale.json").decode("utf-8"))
                    self.assertEqual(pkg_loc["locale"], loc)
                    self.assertIn(expected_marker, zf.read(f"{prefix}README.md").decode("utf-8"))
                    self.assertIn(expected_marker, zf.read(f"{prefix}QuickStart.txt").decode("utf-8-sig"))


if __name__ == "__main__":
    unittest.main()
