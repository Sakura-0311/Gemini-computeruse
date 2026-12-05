"""Local operator harness for an unpacked extension in a disposable browser profile."""

import argparse
import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import secrets
import socket
import subprocess
from tempfile import TemporaryDirectory
import threading
import time

import uvicorn

from desktop_smoke import Client
from gemini_computer_use.core import Controls
from gemini_computer_use.server import create_app
from gemini_computer_use.state import LocalState
from gemini_computer_use.tab_bridge import PrivateTabBridge, write_instance_file
from gemini_computer_use.tab_leases import BROWSER_IMAGES
from gemini_computer_use.windows import enable_per_monitor_dpi


class Fixture(ThreadingHTTPServer):
    hits = 0


class Page(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        target = self.headers.get("X-Fixture-Target")
        if (self.path != "/hit" or self.headers.get("Origin") != self.server.bridge.origin
                or target not in {"target", "decoy"}):
            self.send_error(403)
            return
        self.server.hits += 1
        self.server.last_target = target
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        if self.path != "/":
            self.send_error(404)
            return
        title = self.server.bridge.title
        data = f"""<!doctype html><meta charset=utf-8><title>{title}</title>
        <button id=target type=button data-gemini-fixture-action>Fixture target</button>
        <button id=decoy type=button>Decoy</button><output id=result></output>
        <script>
        for (const button of document.querySelectorAll('button')) {{
            button.onclick = () => {{
                document.querySelector('output').textContent = button.id;
                fetch('/hit', {{method:'POST', headers:{{'X-Fixture-Target':button.id}}}});
            }};
        }}
        </script>""".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def operator(port, token, controls, fixture, loop):
    bridge = fixture.bridge
    snapshot = None
    client = None

    def call(name, method, *args):
        if client is None:
            raise RuntimeError("Run offer first.")
        return asyncio.run_coroutine_threadsafe(
            controls.run(name, "L0" if name.endswith("snapshot") else "L2",
                         method, *args, transport=client.headers["Mcp-Session-Id"]), loop,
        ).result(timeout=20)

    for line in iter(input, ""):
        command = line.strip()
        try:
            if command == "quit":
                return
            if command == "offer":
                candidates = [window for window in controls.observer.list_windows()
                              if BROWSER_IMAGES.get(window["process"].casefold()) == bridge.fixture_browser
                              and bridge.title in window["title"]]
                if len(candidates) != 1:
                    raise ValueError("Open the unique fixture in the disposable browser profile.")
                if client is not None:
                    client.request("DELETE")
                client = Client(port, token)
                snapshot = None
                ref = call("fixture_snapshot", controls.desktop._reference, candidates[0])
                grant = client.tool("select_window", window=ref, focus=False)
                code = call("fixture_offer", controls.offer_fixture_tab, grant["desktop_session"], grant["lease"])
                print("Pairing code:", code, flush=True)
            elif command == "snapshot":
                snapshot = call("fixture_snapshot", controls.fixture_tab_action, "snapshot")
                print(snapshot, flush=True)
            elif command.startswith("click ") and snapshot is not None:
                # The operator submits this command from a terminal, then brings
                # the already paired fixture tab to the foreground during the delay.
                time.sleep(2)
                result = call("fixture_click", controls.fixture_tab_action, "click",
                              snapshot["snapshot_id"], command.split()[1])
                print(result, flush=True)
            elif command == "revoke":
                print(call("fixture_revoke", controls.fixture_tab_action, "revoke"), flush=True)
            elif command == "hits":
                print(fixture.hits, fixture.last_target, flush=True)
            elif command == "stop":
                if client is None:
                    client = Client(port, token)
                print(client.tool("emergency_stop"), flush=True)
            else:
                print("Commands: offer, snapshot, click e1, hits, revoke, stop, quit", flush=True)
        except Exception as error:
            print(str(error), flush=True)


@contextmanager
def disposable_edge(folder, origin, *, launch):
    if not launch:
        yield
        return
    executable = next((candidate for root in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"),
                                               os.environ.get("LOCALAPPDATA")) if root
                       if (candidate := Path(root) / "Microsoft/Edge/Application/msedge.exe").is_file()), None)
    if executable is None:
        raise FileNotFoundError("Microsoft Edge was not found in the standard installation directories.")
    profile = folder / "edge-profile"
    extension = Path(__file__).resolve().parent / "extension"
    process = subprocess.Popen([
        str(executable), f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
        "--disable-sync", "--disable-features=msEdgeAccountConsistency,msEdgeSyncPromo,EdgeSidebarAuth",
        "--force-renderer-accessibility", f"--load-extension={extension}",
        f"--disable-extensions-except={extension}", "--new-window", origin + "/",
    ])
    try:
        print(f"EDGE_PID={process.pid}\nEDGE_PROFILE={profile}", flush=True)
        yield
    finally:
        if process.poll() is None:
            import win32con
            import win32gui
            import win32process

            def close_window(hwnd, _):
                if win32process.GetWindowThreadProcessId(hwnd)[1] == process.pid and win32gui.IsWindowVisible(hwnd):
                    win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
                return True

            win32gui.EnumWindows(close_window, None)
            try:
                process.wait(8)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=("chrome", "edge"), default="chrome")
    parser.add_argument("--no-launch", action="store_true", help="Open the fixture in the test profile manually.")
    args = parser.parse_args()
    enable_per_monitor_dpi()
    with (TemporaryDirectory(prefix="gemini-tab-fixture-") as temporary,
          Fixture(("127.0.0.1", 0), Page) as fixture, socket.socket() as listener):
        folder = Path(temporary)
        fixture.last_target = None
        bridge = PrivateTabBridge(f"http://127.0.0.1:{fixture.server_port}",
                                  "Gemini Tab Fixture " + secrets.token_hex(12), browser=args.browser)
        fixture.bridge = bridge
        threading.Thread(target=fixture.serve_forever, daemon=True).start()
        try:
            (folder / "config.toml").write_text(
                'trace_mcp_transport = false\napproval_mode = "scope_only"\n'
                'tool_profile = "gemini_v1_full"\nenable_clipboard_tools = true\n'
                'browser_allowed_hosts = ["example.org"]\n'
                '[approval_scopes]\nwindow_grants = true\nbrowser = true\n', encoding="utf-8",
            )
            write_instance_file(folder, {"pipe": bridge.name, "secret": bridge.secret,
                                         "pid": os.getpid(), "epoch": bridge.epoch})
            state = LocalState(folder)
            state.initialize()
            controls = Controls(state)
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            if port == 8001:
                raise RuntimeError("The fixture requires a private ephemeral listener.")
            app = create_app(state, controls, port=port, private_tab_bridge=bridge)
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
            entered = threading.Event()
            owner = {}

            def run():
                async def serve():
                    owner["loop"] = asyncio.get_running_loop()
                    entered.set()
                    await server.serve(sockets=[listener])
                asyncio.run(serve())

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            try:
                entered.wait(2)
                deadline = time.monotonic() + 8
                while not server.started:
                    if not thread.is_alive() or time.monotonic() >= deadline:
                        raise RuntimeError("Private MCP startup failed.")
                    time.sleep(.02)
                print(f"PRIVATE_MCP_PORT={port}\nFIXTURE_URL={bridge.origin}/\nINSTANCE_DIRECTORY={folder}",
                      flush=True)
                try:
                    with disposable_edge(folder, bridge.origin, launch=args.browser == "edge" and not args.no_launch):
                        operator(port, state.token(), controls, fixture, owner["loop"])
                except EOFError:
                    pass
            finally:
                server.should_exit = True
                thread.join(8)
                controls.shutdown()
        finally:
            fixture.shutdown()


if __name__ == "__main__":
    main()
