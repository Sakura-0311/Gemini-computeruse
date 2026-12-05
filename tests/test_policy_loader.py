"""Unit tests for the standalone P0-a policy loader and path boundary guards."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import policy_loader  # noqa: E402


class PolicyFixture(unittest.TestCase):
    """Build a policy file whose filesystem roots point at temporary folders."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.workspace = base / "workspace"
        self.writable = base / "rw-root"
        self.readonly = base / "ro-root"
        self.outside = base / "outside"
        for folder in (self.workspace, self.writable, self.readonly, self.outside):
            folder.mkdir()

        policy = copy.deepcopy(policy_loader.load_policy())
        policy["filesystem_scope"]["workspace_root"] = str(self.workspace)
        policy["filesystem_scope"]["mounted_read_write_roots"] = [str(self.writable)]
        policy["filesystem_scope"]["mounted_read_only_roots"] = [str(self.readonly)]
        self.policy_path = base / "policy-under-test.json"
        self.policy_path.write_text(json.dumps(policy), encoding="utf-8")
        self.policy = policy_loader.load_policy(self.policy_path)


class TestPolicyLoading(PolicyFixture):
    def test_valid_policy_loads(self):
        loaded = policy_loader.load_policy()
        self.assertEqual(loaded["schema_version"], "1.1.1")
        self.assertEqual(loaded["policy_precedence"], "most_restrictive_wins")
        for section in (
            "global_guardrails", "clients_and_sessions", "audit_and_redaction",
            "filesystem_scope", "clipboard_and_env_policy", "powershell_policy",
            "browser_policy", "tool_profiles",
        ):
            self.assertIn(section, loaded)

    def test_missing_required_fields_fail_closed(self):
        base = copy.deepcopy(self.policy)
        for section in policy_loader._REQUIRED_SECTIONS:
            with self.subTest(section=section):
                broken = copy.deepcopy(base)
                del broken[section]
                path = self.policy_path.parent / f"missing-{section}.json"
                path.write_text(json.dumps(broken), encoding="utf-8")
                with self.assertRaises(policy_loader.PolicyError):
                    policy_loader.load_policy(path)

    def test_schema_version_and_precedence_are_enforced(self):
        for field, value in (
            ("schema_version", "1.0.0"),
            ("policy_precedence", "last_wins"),
        ):
            with self.subTest(field=field):
                broken = copy.deepcopy(self.policy)
                broken[field] = value
                path = self.policy_path.parent / f"bad-{field}.json"
                path.write_text(json.dumps(broken), encoding="utf-8")
                with self.assertRaises(policy_loader.PolicyError):
                    policy_loader.load_policy(path)

    def test_missing_filesystem_field_fails_closed(self):
        for field in policy_loader._REQUIRED_FILESYSTEM_FIELDS:
            with self.subTest(field=field):
                broken = copy.deepcopy(self.policy)
                del broken["filesystem_scope"][field]
                path = self.policy_path.parent / f"missing-fs-{field}.json"
                path.write_text(json.dumps(broken), encoding="utf-8")
                with self.assertRaises(policy_loader.PolicyError):
                    policy_loader.load_policy(path)

    def test_nonobject_section_fails_closed(self):
        for section in policy_loader._REQUIRED_SECTIONS[2:]:
            with self.subTest(section=section):
                broken = {**self.policy, section: ["invalid"]}
                self.policy_path.write_text(json.dumps(broken), encoding="utf-8")
                with self.assertRaises(policy_loader.PolicyError):
                    policy_loader.load_policy(self.policy_path)


class TestPathBoundaries(PolicyFixture):
    def test_workspace_read_write_allowed(self):
        target = self.workspace / "docs" / "note.txt"
        for mode in ("read", "write"):
            with self.subTest(mode=mode):
                resolved = policy_loader.validate_path(target, mode, self.policy)
                self.assertEqual(resolved, target.resolve())

    def test_mounted_roots_respect_mode(self):
        rw = self.writable / "out.bin"
        ro = self.readonly / "reference.txt"
        self.assertEqual(policy_loader.validate_path(rw, "write", self.policy), rw.resolve())
        self.assertEqual(policy_loader.validate_path(ro, "read", self.policy), ro.resolve())
        with self.assertRaises(policy_loader.PolicyError):
            policy_loader.validate_path(ro, "write", self.policy)

    def test_out_of_workspace_path_rejected(self):
        with self.assertRaises(policy_loader.PolicyError):
            policy_loader.validate_path(self.outside / "secret.txt", "read", self.policy)

    def test_relative_traversal_rejected(self):
        traversal = self.workspace / ".." / "outside" / "secret.txt"
        with self.assertRaises(policy_loader.PolicyError):
            policy_loader.validate_path(traversal, "read", self.policy)
        with self.assertRaises(policy_loader.PolicyError):
            policy_loader.validate_path("..\\Windows\\win.ini", "read", self.policy)

    def test_symlink_to_windows_is_rejected(self):
        target = Path(os.environ.get("WINDIR", r"C:\Windows"))
        if not target.is_dir():
            self.skipTest("Windows directory is unavailable")
        link = self.workspace / "link-to-windows"
        made = self._make_link(link, target)
        if not made:
            self.skipTest("creating a symlink/junction requires elevated privileges")
        with self.assertRaises(policy_loader.PolicyError):
            policy_loader.validate_path(link / "win.ini", "read", self.policy)

    def test_hard_denied_paths_are_rejected(self):
        home = Path(os.environ.get("USERPROFILE", r"C:\Users\default"))
        for candidate in (
            home / "Desktop" / "photo.png",
            home / ".ssh" / "id_rsa",
            Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "config",
        ):
            with self.subTest(path=str(candidate)):
                with self.assertRaises(policy_loader.PolicyError):
                    policy_loader.validate_path(candidate, "read", self.policy)

    def test_invalid_mode_rejected(self):
        with self.assertRaises(policy_loader.PolicyError):
            policy_loader.validate_path(self.workspace / "note.txt", "execute", self.policy)

    @staticmethod
    def _make_link(link: Path, target: Path) -> bool:
        try:
            os.symlink(target, link, target_is_directory=True)
            return link.exists()
        except (OSError, NotImplementedError):
            result = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True, text=True, check=False,
            )
            return result.returncode == 0


class TestRedaction(PolicyFixture):
    def test_api_key_bearer_token_and_private_key_are_redacted(self):
        api_key = "AbCdEf" + "1234567890" + "ZyXwVuTs"
        bearer = "eyJhbGciOi" + "1234567890" + "abcdef"
        pem_body = "MIIEvQIBADAN" + "BgkqhkiG9w0BAQEFAASC"
        private_key_begin = "-----BEGIN " + "PRIVATE KEY-----"
        private_key_end = "-----END " + "PRIVATE KEY-----"
        text = (
            f"api_key: {api_key}\n"
            f"Authorization: Bearer {bearer}\n"
            f"{private_key_begin}\n"
            f"{pem_body}\n"
            f"{private_key_end}\n"
        )
        redacted = policy_loader.redact_text(text, self.policy)
        for secret in (api_key, bearer, pem_body):
            self.assertNotIn(secret, redacted)
        for marker in ("<REDACTED:API_KEY>", "<REDACTED:TOKEN>", "<REDACTED:PRIVATE_KEY>"):
            self.assertIn(marker, redacted)


if __name__ == "__main__":
    unittest.main()
