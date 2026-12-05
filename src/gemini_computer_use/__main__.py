"""Local service lifecycle."""

import argparse
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import socket
import sys
import threading

import uvicorn

from . import SERVER_NAME
from .approval import FULL_ACCESS_STOP_HOTKEY_LABEL, STOP_HOTKEY_LABEL, StopHotkey, confirm
from .core import Controls
from .full_access import FullAccess, load_settings, make_state_directory
from .local_policy import initialize_policy, service_policy_path
from .server import create_app
from .state import CLIENT_CREDENTIALS, LocalState
from .windows import WindowsObserver, enable_per_monitor_dpi
from .window_security import unelevated_operator


ENDPOINT = ("127.0.0.1", 8001)


def default_state_dir() -> Path:
    return Path(__file__).resolve().parents[2] / ".state"


def listen(endpoint: tuple[str, int] = ENDPOINT) -> socket.socket:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind(endpoint)
        listener.listen()
        return listener
    except OSError:
        listener.close()
        raise


def watch_launcher_input(server: uvicorn.Server, controls: Controls) -> None:
    """Read fixed commands from the local launcher's private input pipe."""
    try:
        for line in sys.stdin:
            command = line.rstrip("\r\n")
            if command == "STOP":
                break
            if command in {"PAUSE", "RESUME"}:
                controls.set_paused(command == "PAUSE")
    except (OSError, ValueError):
        pass
    finally:
        controls.stop()
        server.should_exit = True


def report_control_activity(controls: Controls) -> None:
    display = None
    try:
        while True:
            display = controls.wait_for_control_display(display)
            activity, target = display
            print(f"MCP_CONTROL\t{activity}\t{target}", flush=True)
    except (OSError, ValueError):
        pass


def show_full_access_credential(activation: FullAccess) -> bool:
    """Give the local operator the ephemeral credential without writing it to stdout."""
    message = ctypes.WinDLL("user32", use_last_error=True).MessageBoxW
    message.argtypes = (wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT)
    message.restype = ctypes.c_int
    text = "仅用于本次独立实例。请保存凭据后选择确定，取消则不启动。\n\n" + activation.local_credential()
    ok_cancel_default_cancel = 0x0001 | 0x0100
    topmost_information = 0x40000 | 0x0040
    return message(None, text, "Gemini-computeruse 本机凭据", ok_cancel_default_cancel | topmost_information) == 1


def serve_full_access(port: int, settings_path: Path | None) -> int:
    if not 1024 <= port <= 65535 or port == ENDPOINT[1]:
        raise ValueError("Full access requires a separate private loopback port.")
    if not sys.stdin.isatty() or not sys.stdout.isatty() or not unelevated_operator():
        raise ValueError("Full access requires a local interactive, unelevated Windows operator.")
    observer = WindowsObserver()
    if not observer.is_interactive():
        raise ValueError("Full access requires the interactive input desktop.")
    console_hwnd = observer.local_control_console()
    if not console_hwnd:
        raise ValueError("Full access requires a visible Windows Console Host control console.")
    settings_path = settings_path.resolve(strict=True) if settings_path is not None else None
    settings = load_settings(settings_path, default_state_dir())
    if not confirm("启动完全访问实例", "Gemini-computeruse",
                   f"独立回环端口 {port} · 窗口控制 · 非提权 Shell · {len(settings['data_roots'])} 个文件数据根", "L3"):
        raise ValueError("Full access was not confirmed locally.")
    activation = FullAccess.issue(console_hwnd=console_hwnd, settings_path=settings_path)
    folder = make_state_directory(Path(os.environ["LOCALAPPDATA"]) / "GeminiComputerUse-FullAccess",
                                  activation, default_state_dir())
    state = LocalState(folder, startup_config=settings)
    controls = Controls(state, full_access=activation)
    hotkey = StopHotkey(
        lambda: (controls.stop(), state.audit("local_hotkey_stop", "L0", "success", 0)),
        modifiers=0x4000, virtual_key=0x1B, label=FULL_ACCESS_STOP_HOTKEY_LABEL,
    )
    endpoint = ("127.0.0.1", port)
    try:
        controls.hotkey_registered = hotkey.start()
        if not controls.hotkey_registered:
            raise ValueError(f"Full access requires {hotkey.label}. The hotkey could not be registered.")
        app = create_app(state, controls, port=port)
        if not show_full_access_credential(activation) or controls.stopped.is_set():
            raise ValueError("Full access was cancelled before listening.")
        with listen(endpoint) as listener:
            controls.warm_capture()
            controls.warm_ocr()
            print(f"{SERVER_NAME} · http://{endpoint[0]}:{port}/mcp · {hotkey.label}", flush=True)
            server = uvicorn.Server(uvicorn.Config(
                app, host=endpoint[0], port=port, proxy_headers=False, access_log=False,
                server_header=False, timeout_keep_alive=5, timeout_graceful_shutdown=8,
            ))
            server.run(sockets=[listener])
    finally:
        hotkey.close()
        controls.shutdown()
    return 0


def main() -> int:
    enable_per_monitor_dpi()
    parser = argparse.ArgumentParser(prog=SERVER_NAME)
    parser.add_argument("command", choices=("serve", "doctor", "token", "client-token", "revoke-client"))
    parser.add_argument("--client", choices=CLIENT_CREDENTIALS)
    parser.add_argument("--stop-on-stdin", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--full-access", action="store_true")
    parser.add_argument("--full-access-port", type=int)
    parser.add_argument("--full-access-settings", type=Path)
    args = parser.parse_args()
    if args.full_access:
        if args.command != "serve" or args.full_access_port is None or args.client or args.stop_on_stdin:
            parser.error("Full access requires local serve, a private port and no legacy launcher options.")
        try:
            return serve_full_access(args.full_access_port, args.full_access_settings)
        except (OSError, ValueError) as error:
            # OS/TOML errors can include local paths and raw user configuration.
            if type(error) is ValueError:
                parser.error(str(error))
            parser.error("The independent full-access instance could not start.")
    if args.full_access_port is not None or args.full_access_settings is not None:
        parser.error("Full-access settings require explicit local --full-access.")
    if (args.command in {"client-token", "revoke-client"}) != (args.client is not None):
        parser.error("Use --client with client-token or revoke-client only.")
    state = LocalState(default_state_dir())
    if args.command == "client-token":
        if not sys.stdout.isatty():
            parser.error("Print an individual credential only in a local interactive terminal.")
        print(state.provision_client_token(args.client))
        return 0
    if args.command == "revoke-client":
        state.client_token_path(args.client).unlink(missing_ok=True)
        return 0
    if args.command == "doctor":
        try:
            with listen():
                available = True
        except OSError:
            available = False
        result = {
            "endpoint": "http://127.0.0.1:8001/mcp",
            "port_available": available,
            "interactive_desktop": WindowsObserver().is_interactive(),
            "token_initialized": state.token_path.is_file(),
            "browser_hosts_configured": bool(state.list_setting("browser_allowed_hosts")),
        }
        print(json.dumps(result, indent=2))
        return 0
    if args.command == "token":
        if not sys.stdout.isatty():
            parser.error("Print the token only in a local interactive terminal.")
        state.initialize()
        print(state.token())
        return 0

    state.initialize()
    with listen() as listener:
        policy_path = service_policy_path(state.folder)
        initialize_policy(policy_path)
        controls = Controls(state)
        controls.desktop.local_policy_path = policy_path
        controls.warm_capture()
        controls.warm_ocr()
        hotkey = StopHotkey(lambda: (controls.stop(), state.audit("local_hotkey_stop", "L0", "success", 0)))
        try:
            controls.hotkey_registered = hotkey.start()
            status = STOP_HOTKEY_LABEL if controls.hotkey_registered else "unavailable (use Ctrl+C)"
            print(f"{SERVER_NAME} · http://127.0.0.1:8001/mcp · emergency stop {status}", flush=True)
            server = uvicorn.Server(uvicorn.Config(
                create_app(state, controls, port=ENDPOINT[1]),
                host=ENDPOINT[0], port=ENDPOINT[1], proxy_headers=False, access_log=False,
                server_header=False, timeout_keep_alive=5, timeout_graceful_shutdown=8,
            ))
            if args.stop_on_stdin:
                threading.Thread(target=report_control_activity, args=(controls,), daemon=True).start()
                threading.Thread(target=watch_launcher_input, args=(server, controls), daemon=True).start()
            server.run(sockets=[listener])
        finally:
            hotkey.close()
            controls.shutdown()
    return 0


if __name__ == "__main__":
    if os.name != "nt":
        sys.exit(f"{SERVER_NAME} requires Windows.")
    sys.exit(main())
