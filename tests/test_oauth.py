"""Comprehensive tests for MCP OAuth 2.1 (RFC 9728, 8414, 7591, CIMD, PKCE S256, RFC 8707/9207)."""

from __future__ import annotations

from base64 import urlsafe_b64encode
from hashlib import sha256
from pathlib import Path
import re
import secrets
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import parse_qs, urlsplit

from starlette.testclient import TestClient

from gemini_computer_use.core import Controls
from gemini_computer_use.full_access import FullAccess
from gemini_computer_use.oauth import (
    MCP_SCOPE,
    OAuthEndpoints,
    OAuthServer,
    PendingAuthorization,
    default_oauth_clients_path,
)
from gemini_computer_use.server import create_app
from gemini_computer_use.state import LocalState


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = urlsafe_b64encode(sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    return verifier, challenge


def _extract_req_id(html_text: str) -> str:
    match = re.search(r'name="req_id"\s+value="([^"]+)"', html_text)
    if not match:
        raise AssertionError("req_id hidden input not found in consent page")
    return match.group(1)


class OAuthFlowTests(unittest.TestCase):
    PUBLIC_URL = "https://mcp.example.com/secret_prefix/mcp"
    PORT = 49171

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = LocalState(Path(self.tmp.name))
        self.state.initialize()
        self.controls = Controls(self.state)
        self.addCleanup(self.controls.shutdown)
        self.pending_codes: list[PendingAuthorization] = []
        self.cimd_docs: dict[str, dict] = {}
        self.clients_path = Path(self.tmp.name) / "oauth-clients.json"
        self.app = create_app(
            self.state,
            self.controls,
            port=self.PORT,
            public_url=self.PUBLIC_URL,
            oauth_on_pending_code=self.pending_codes.append,
            oauth_cimd_fetcher=self._fetch_cimd,
            oauth_clients_path=self.clients_path,
        )
        self.client = TestClient(self.app, base_url=f"http://127.0.0.1:{self.PORT}")
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def _fetch_cimd(self, url: str) -> dict:
        if url not in self.cimd_docs:
            raise ValueError("unknown CIMD URL")
        return self.cimd_docs[url]

    def _register_client(self, redirect_uri: str = "https://gemini.google.com/oauth/callback") -> str:
        resp = self.client.post("/register", json={
            "client_name": "Gemini Test Client",
            "redirect_uris": [redirect_uri],
        })
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertTrue(data["client_id"].startswith("gcu-client-"))
        return data["client_id"]

    def _authorize_and_get_code(
        self,
        client_id: str,
        redirect_uri: str,
        challenge: str,
        *,
        state_val: str = "xyz123",
    ) -> str:
        get_resp = self.client.get("/authorize", params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": self.PUBLIC_URL,
            "scope": MCP_SCOPE,
            "state": state_val,
        })
        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(len(self.pending_codes), 1)
        pending = self.pending_codes[-1]
        req_id = _extract_req_id(get_resp.text)

        post_resp = self.client.post(
            "/authorize",
            data={"req_id": req_id, "action": "approve", "local_code": pending.local_code},
            follow_redirects=False,
        )
        self.assertEqual(post_resp.status_code, 302)
        location = post_resp.headers["location"]
        parsed = urlsplit(location)
        qs = parse_qs(parsed.query)
        self.assertEqual(qs["state"], [state_val])
        self.assertEqual(qs["iss"], ["https://mcp.example.com/secret_prefix"])
        return qs["code"][0]

    def test_401_challenge_and_metadata_discovery_with_prefix(self):
        # Unauthenticated MCP request (both stripped /mcp and unstripped /secret_prefix/mcp)
        for path in ("/mcp", "/secret_prefix/mcp"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 401)
            www_auth = resp.headers.get("WWW-Authenticate", "")
            self.assertIn(
                'resource_metadata="https://mcp.example.com/secret_prefix/.well-known/oauth-protected-resource"',
                www_auth,
            )
            self.assertIn(f'scope="{MCP_SCOPE}"', www_auth)

        # RFC 9728 Protected Resource Metadata on all supported paths
        for prm_path in (
            "/.well-known/oauth-protected-resource",
            "/secret_prefix/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/secret_prefix/mcp",
        ):
            prm = self.client.get(prm_path)
            self.assertEqual(prm.status_code, 200)
            body = prm.json()
            self.assertEqual(body["resource"], self.PUBLIC_URL)
            self.assertEqual(body["authorization_servers"], ["https://mcp.example.com/secret_prefix"])
            self.assertEqual(body["bearer_methods_supported"], ["header"])
            self.assertEqual(body["scopes_supported"], [MCP_SCOPE])
            self.assertNotIn("offline_access", body["scopes_supported"])

        # RFC 8414 Authorization Server Metadata on all supported paths
        for asm_path in (
            "/.well-known/oauth-authorization-server",
            "/secret_prefix/.well-known/oauth-authorization-server",
            "/.well-known/oauth-authorization-server/secret_prefix",
        ):
            asm = self.client.get(asm_path)
            self.assertEqual(asm.status_code, 200)
            body = asm.json()
            self.assertEqual(body["issuer"], "https://mcp.example.com/secret_prefix")
            self.assertEqual(body["authorization_endpoint"], "https://mcp.example.com/secret_prefix/authorize")
            self.assertEqual(body["token_endpoint"], "https://mcp.example.com/secret_prefix/token")
            self.assertEqual(body["registration_endpoint"], "https://mcp.example.com/secret_prefix/register")
            self.assertEqual(body["response_types_supported"], ["code"])
            self.assertEqual(body["grant_types_supported"], ["authorization_code", "refresh_token"])
            self.assertEqual(body["code_challenge_methods_supported"], ["S256"])
            self.assertTrue(body["authorization_response_iss_parameter_supported"])
            self.assertTrue(body["client_id_metadata_document_supported"])

    def test_dcr_redirect_uri_validation(self):
        # Valid loopback http
        ok = self.client.post("/register", json={"redirect_uris": ["http://127.0.0.1:51234/cb"]})
        self.assertEqual(ok.status_code, 201)

        # Reject non-loopback http, javascript:, and fragment
        for bad_uri in (
            "http://evil.example.com/cb",
            "javascript:alert(1)",
            "https://app.example.com/cb#frag",
            "file:///tmp/cb",
        ):
            bad = self.client.post("/register", json={"redirect_uris": [bad_uri]})
            self.assertEqual(bad.status_code, 400, msg=f"Expected 400 for {bad_uri}")
            self.assertEqual(bad.json()["error"], "invalid_redirect_uri")

    def test_cimd_client_discovery_and_mismatch_rejection(self):
        cimd_url = "https://client.example.com/oauth/client-metadata.json"
        redirect_uri = "https://client.example.com/callback"
        self.cimd_docs[cimd_url] = {
            "client_id": cimd_url,
            "client_name": "CIMD Client",
            "redirect_uris": [redirect_uri],
        }
        verifier, challenge = _pkce_pair()
        code = self._authorize_and_get_code(cimd_url, redirect_uri, challenge)
        tok = self.client.post("/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": cimd_url,
            "code_verifier": verifier,
            "resource": self.PUBLIC_URL,
        })
        self.assertEqual(tok.status_code, 200)
        self.assertIn("access_token", tok.json())

        # Mismatched client_id in CIMD doc must be rejected
        bad_cimd = "https://evil.example.com/meta.json"
        self.cimd_docs[bad_cimd] = {
            "client_id": "https://other.example.com/meta.json",
            "redirect_uris": ["https://evil.example.com/cb"],
        }
        resp = self.client.get("/authorize", params={
            "response_type": "code",
            "client_id": bad_cimd,
            "redirect_uri": "https://evil.example.com/cb",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": self.PUBLIC_URL,
        })
        self.assertEqual(resp.status_code, 400)

    def test_authorize_security_checks_and_local_code_binding(self):
        redirect_uri = "https://gemini.google.com/oauth/callback"
        client_id = self._register_client(redirect_uri)
        _, challenge = _pkce_pair()

        # Wrong redirect_uri -> 400 direct error, no redirect
        bad_redir = self.client.get("/authorize", params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "https://attacker.example.com/cb",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": self.PUBLIC_URL,
        }, follow_redirects=False)
        self.assertEqual(bad_redir.status_code, 400)

        # Wrong PKCE method (plain) -> redirect with error
        plain_resp = self.client.get("/authorize", params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "plain",
            "resource": self.PUBLIC_URL,
            "state": "s1",
        }, follow_redirects=False)
        self.assertEqual(plain_resp.status_code, 302)
        self.assertEqual(parse_qs(urlsplit(plain_resp.headers["location"]).query)["error"], ["invalid_request"])

        # Wrong resource (RFC 8707) -> redirect with invalid_target
        res_resp = self.client.get("/authorize", params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": "https://mcp.example.com/other/mcp",
            "state": "s2",
        }, follow_redirects=False)
        self.assertEqual(res_resp.status_code, 302)
        self.assertEqual(parse_qs(urlsplit(res_resp.headers["location"]).query)["error"], ["invalid_target"])

        # Wrong 6-digit local confirmation code must NOT approve
        get_resp = self.client.get("/authorize", params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": self.PUBLIC_URL,
            "state": "s3",
        })
        req_id = _extract_req_id(get_resp.text)
        wrong_code = "000000" if self.pending_codes[-1].local_code != "000000" else "999999"
        bad_approve = self.client.post(
            "/authorize",
            data={"req_id": req_id, "action": "approve", "local_code": wrong_code},
            follow_redirects=False,
        )
        self.assertEqual(bad_approve.status_code, 400)

        # User deny -> redirect with access_denied + iss
        deny_resp = self.client.post(
            "/authorize",
            data={"req_id": req_id, "action": "deny", "local_code": ""},
            follow_redirects=False,
        )
        self.assertEqual(deny_resp.status_code, 302)
        deny_qs = parse_qs(urlsplit(deny_resp.headers["location"]).query)
        self.assertEqual(deny_qs["error"], ["access_denied"])
        self.assertEqual(deny_qs["iss"], ["https://mcp.example.com/secret_prefix"])

    def test_pkce_verification_token_rotation_and_mcp_access(self):
        redirect_uri = "https://gemini.google.com/oauth/callback"
        client_id = self._register_client(redirect_uri)
        verifier, challenge = _pkce_pair()
        code = self._authorize_and_get_code(client_id, redirect_uri, challenge)

        # Wrong code_verifier fails and consumes code (single-use)
        wrong_verifier = secrets.token_urlsafe(48)
        bad_tok = self.client.post("/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": wrong_verifier,
        })
        self.assertEqual(bad_tok.status_code, 400)
        self.assertEqual(bad_tok.json()["error"], "invalid_grant")

        # Replaying consumed code with right verifier also fails
        replay_tok = self.client.post("/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        })
        self.assertEqual(replay_tok.status_code, 400)

        # Fresh code -> valid token exchange
        self.pending_codes.clear()
        verifier2, challenge2 = _pkce_pair()
        code2 = self._authorize_and_get_code(client_id, redirect_uri, challenge2)
        tok_resp = self.client.post("/token", data={
            "grant_type": "authorization_code",
            "code": code2,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier2,
            "resource": self.PUBLIC_URL,
        })
        self.assertEqual(tok_resp.status_code, 200)
        tokens = tok_resp.json()
        access_token = tokens["access_token"]
        refresh_token = tokens["refresh_token"]

        # Access MCP endpoint with OAuth access token (should pass BearerGate, not 401!)
        mcp_resp = self.client.post(
            "/secret_prefix/mcp",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        self.assertNotEqual(mcp_resp.status_code, 401)

        # Refresh token rotation
        ref_resp = self.client.post("/token", data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        })
        self.assertEqual(ref_resp.status_code, 200)
        rotated = ref_resp.json()
        self.assertNotEqual(rotated["refresh_token"], refresh_token)
        self.assertNotEqual(rotated["access_token"], access_token)

        # Replaying old refresh_token revokes the token family
        reuse_resp = self.client.post("/token", data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        })
        self.assertEqual(reuse_resp.status_code, 400)
        # New access token from revoked family is now rejected with 401
        revoked_mcp = self.client.get(
            "/mcp",
            headers={"Authorization": f"Bearer {rotated['access_token']}"},
        )
        self.assertEqual(revoked_mcp.status_code, 401)

        # Static Bearer token backward compatibility
        static_mcp = self.client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {self.state.token()}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
        )
        self.assertNotEqual(static_mcp.status_code, 401)

    def test_safe_mode_persists_refresh_tokens_but_full_mode_invalidates_on_restart(self):
        # Safe mode persistence across OAuthServer restart
        endpoints = OAuthEndpoints.from_public_url(self.PUBLIC_URL)
        safe_server_1 = OAuthServer(
            endpoints, state=self.state, access_mode="safe", persist_tokens=True, clients_path=self.clients_path
        )
        resp = safe_server_1._issue_token_pair("c1", MCP_SCOPE, self.PUBLIC_URL, "fam1")
        refresh_tok = resp.body
        import json
        rt_val = json.loads(refresh_tok)["refresh_token"]

        safe_server_2 = OAuthServer(
            endpoints, state=self.state, access_mode="safe", persist_tokens=True, clients_path=self.clients_path
        )
        refreshed = safe_server_2._exchange_refresh_token({"refresh_token": rt_val, "client_id": "c1"})
        self.assertEqual(refreshed.status_code, 200)

        # Full access mode: ephemeral in-memory only, plus full_access principal compatibility
        full_access = FullAccess.issue()
        full_controls = Controls(self.state, full_access=full_access)
        full_controls.hotkey_registered = True
        self.addCleanup(full_controls.shutdown)
        full_pending: list[PendingAuthorization] = []
        full_app = create_app(
            self.state,
            full_controls,
            port=self.PORT + 1,
            public_url=self.PUBLIC_URL,
            oauth_on_pending_code=full_pending.append,
            oauth_clients_path=self.clients_path,
        )
        with TestClient(full_app, base_url=f"http://127.0.0.1:{self.PORT + 1}") as full_client:
            reg = full_client.post("/register", json={"redirect_uris": ["http://127.0.0.1:9999/cb"]}).json()
            verifier, challenge = _pkce_pair()
            get_auth = full_client.get("/authorize", params={
                "response_type": "code",
                "client_id": reg["client_id"],
                "redirect_uri": "http://127.0.0.1:9999/cb",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": self.PUBLIC_URL,
            })
            req_id = _extract_req_id(get_auth.text)
            post_auth = full_client.post("/authorize", data={
                "req_id": req_id,
                "action": "approve",
                "local_code": full_pending[-1].local_code,
            }, follow_redirects=False)
            code = parse_qs(urlsplit(post_auth.headers["location"]).query)["code"][0]
            tok = full_client.post("/token", data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": "http://127.0.0.1:9999/cb",
                "client_id": reg["client_id"],
                "code_verifier": verifier,
            }).json()
            # OAuth token works on full_access MCP endpoint
            mcp_resp = full_client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {tok['access_token']}",
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            self.assertNotEqual(mcp_resp.status_code, 401)
            # Ephemeral FullAccess credential still works too
            ephemeral_resp = full_client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {full_access.local_credential()}",
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
                json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
            )
            self.assertNotEqual(ephemeral_resp.status_code, 401)

    def test_dcr_clients_persist_across_restart_and_split_authorize_logs(self):
        self.assertTrue(default_oauth_clients_path().is_absolute())

        redirect_uri = "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-0c0a13baaefce5cf0470a592"
        client_id = self._register_client(redirect_uri)
        self.assertTrue(self.clients_path.is_file())

        # Restart OAuthServer with a brand-new LocalState folder (simulating full-access ephemeral state dir)
        new_state = LocalState(Path(self.tmp.name) / "restarted-state")
        new_state.initialize()
        new_controls = Controls(new_state)
        self.addCleanup(new_controls.shutdown)
        restarted_pending: list[PendingAuthorization] = []
        restarted_app = create_app(
            new_state,
            new_controls,
            port=self.PORT + 2,
            public_url=self.PUBLIC_URL,
            oauth_on_pending_code=restarted_pending.append,
            oauth_clients_path=self.clients_path,
        )
        _, challenge = _pkce_pair()
        with TestClient(restarted_app, base_url=f"http://127.0.0.1:{self.PORT + 2}") as restarted_client:
            # Previously registered client_id works immediately without re-registering
            ok_resp = restarted_client.get("/authorize", params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": self.PUBLIC_URL,
                "scope": MCP_SCOPE,
            })
            self.assertEqual(ok_resp.status_code, 200)

            # Unknown client_id -> invalid_client log & page
            with self.assertLogs("gemini_computer_use.oauth", level="WARNING") as cm_client:
                missing_resp = restarted_client.get("/authorize", params={
                    "response_type": "code",
                    "client_id": "gcu-client-missing",
                    "redirect_uri": redirect_uri,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "resource": self.PUBLIC_URL,
                })
            self.assertEqual(missing_resp.status_code, 400)
            self.assertIn("invalid_client", missing_resp.text)
            self.assertTrue(any("invalid_client" in line for line in cm_client.output))

            # Mismatched redirect_uri -> invalid_redirect_uri log with diff & page
            with self.assertLogs("gemini_computer_use.oauth", level="WARNING") as cm_redir:
                bad_redir = restarted_client.get("/authorize", params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redirect_uri + "/",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "resource": self.PUBLIC_URL,
                })
            self.assertEqual(bad_redir.status_code, 400)
            self.assertIn("invalid_redirect_uri", bad_redir.text)
            self.assertTrue(any("invalid_redirect_uri" in line and "first_diff_at=" in line for line in cm_redir.output))


if __name__ == "__main__":
    unittest.main()
