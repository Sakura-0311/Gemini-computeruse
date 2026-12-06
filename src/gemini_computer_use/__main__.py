"""Local service lifecycle."""

import argparse
import ctypes
from ctypes import wintypes
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import sys
import threading

import uvicorn

from . import SERVER_NAME, VERSION
from .approval import FULL_ACCESS_STOP_HOTKEY_LABEL, STOP_HOTKEY_LABEL, StopHotkey, confirm
from .core import Controls
from .endpoint import ENDPOINT
from .full_access import FullAccess, load_settings, make_state_directory
from .hub_daemon import (
    build_hub_runtime_info,
    clear_hub_runtime,
    default_hub_runtime_path,
    ensure_hub_daemon,
    write_hub_runtime,
)
from .local_policy import initialize_policy, service_policy_path
from .oauth import default_user_data_dir
from .server import create_app, create_stdio_server
from .state import CLIENT_CREDENTIALS, LocalState
from .stdio_bridge import run_stdio_bridge
from .updater import (
    can_trigger_update,
    check_release_with_etag,
    download_and_stage_release,
    fetch_latest_release,
    is_newer_version,
    spawn_detached_updater,
)
from .windows import WindowsObserver, enable_per_monitor_dpi
from .window_security import unelevated_operator


def default_state_dir() -> Path:
    override = os.environ.get("GEMINI_MCP_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    repo_root = Path(__file__).resolve().parents[2]
    if (repo_root / "pyproject.toml").is_file() or (repo_root / ".state").is_dir():
        return repo_root / ".state"
    return default_user_data_dir()


def listen(endpoint: tuple[str, int] = ENDPOINT.loopback) -> socket.socket:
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


def default_access_mode() -> str:
    value = os.environ.get("GEMINI_MCP_ACCESS_MODE", "safe").strip().lower()
    return value if value in {"safe", "full"} else "safe"


def show_full_access_credential(activation: FullAccess) -> bool:
    """Give the local operator the ephemeral credential without writing it to stdout."""
    message = ctypes.WinDLL("user32", use_last_error=True).MessageBoxW
    message.argtypes = (wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT)
    message.restype = ctypes.c_int
    text = "仅用于本次完全访问服务。请保存凭据后选择确定，取消则不启动。\n\n" + activation.local_credential()
    ok_cancel_default_cancel = 0x0001 | 0x0100
    topmost_information = 0x40000 | 0x0040
    return message(None, text, "Gemini-computeruse 本机凭据", ok_cancel_default_cancel | topmost_information) == 1


def serve_full_access(settings_path: Path | None) -> int:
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
                   f"共享回环端口 {ENDPOINT.bind_host}:{ENDPOINT.bind_port} · 窗口控制 · 非提权 Shell · {len(settings['data_roots'])} 个文件数据根", "L3"):
        raise ValueError("Full access was not confirmed locally.")
    activation = FullAccess.issue(console_hwnd=console_hwnd, settings_path=settings_path)
    folder = make_state_directory(Path(os.environ["LOCALAPPDATA"]) / "GeminiComputerUse-FullAccess",
                                  activation, default_state_dir())
    state = LocalState(folder, startup_config=settings)
    controls = Controls(state, full_access=activation, enable_update_monitor=True)
    hotkey = StopHotkey(
        lambda: (controls.stop(), state.audit("local_hotkey_stop", "L0", "success", 0)),
        modifiers=0x4000, virtual_key=0x1B, label=FULL_ACCESS_STOP_HOTKEY_LABEL,
    )
    endpoint = ENDPOINT.loopback
    hub_local_token = secrets.token_urlsafe(32)
    runtime_path = default_hub_runtime_path()
    try:
        controls.hotkey_registered = hotkey.start()
        if not controls.hotkey_registered:
            raise ValueError(f"Full access requires {hotkey.label}. The hotkey could not be registered.")
        app = create_app(state, controls, port=ENDPOINT.bind_port, hub_local_token=hub_local_token)
        if not show_full_access_credential(activation) or controls.stopped.is_set():
            raise ValueError("Full access was cancelled before listening.")
        with listen(endpoint) as listener:
            actual_port = listener.getsockname()[1]
            controls.warm_capture()
            controls.warm_ocr()
            info = build_hub_runtime_info(
                port=actual_port,
                local_token=hub_local_token,
                access_mode="full",
                state_dir=state.folder,
                db_path=controls.hub.db_path,
            )
            write_hub_runtime(info, runtime_path)
            print(f"{SERVER_NAME} · {ENDPOINT.local_url} · {hotkey.label}", flush=True)
            server = uvicorn.Server(uvicorn.Config(
                app, host=ENDPOINT.bind_host, port=actual_port, proxy_headers=False, access_log=False,
                server_header=False, timeout_keep_alive=5, timeout_graceful_shutdown=8,
            ))
            server.run(sockets=[listener])
    finally:
        clear_hub_runtime(runtime_path, pid=os.getpid(), local_token=hub_local_token)
        hotkey.close()
        controls.shutdown()
    return 0


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _env_hub_port() -> int | None:
    raw = os.environ.get("GEMINI_MCP_HUB_PORT", "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def serve_stdio(*, no_bridge: bool = False, hub_port: int | None = None) -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, force=False)
    if not no_bridge and not _env_truthy("GEMINI_MCP_NO_HUB_BRIDGE"):
        runtime_info = ensure_hub_daemon(port=hub_port if hub_port is not None else _env_hub_port())
        return run_stdio_bridge(runtime_info)
    state = LocalState(default_state_dir())
    state.initialize()
    policy_path = service_policy_path(state.folder)
    initialize_policy(policy_path)
    controls = Controls(state, enable_update_monitor=True)
    controls.desktop.local_policy_path = policy_path
    hotkey = StopHotkey(lambda: (controls.stop(), state.audit("local_hotkey_stop", "L0", "success", 0)))
    try:
        controls.hotkey_registered = hotkey.start()
        create_stdio_server(state, controls).run("stdio")
    finally:
        hotkey.close()
        controls.shutdown()
    return 0


def main() -> int:
    enable_per_monitor_dpi()
    parser = argparse.ArgumentParser(prog=SERVER_NAME)
    parser.add_argument(
        "command",
        nargs="?",
        default="serve",
        choices=("serve", "doctor", "token", "client-token", "revoke-client", "check-update", "update"),
    )
    parser.add_argument("--stdio", action="store_true", help="Run local MCP server over stdio instead of HTTP.")
    parser.add_argument("--no-bridge", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--hub-daemon", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--hub-port", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--client", choices=CLIENT_CREDENTIALS)
    parser.add_argument("--stop-on-stdin", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--access-mode", choices=("safe", "full"),
                        default=default_access_mode())
    parser.add_argument("--full-access-settings", type=Path)
    parser.add_argument("--repo", help="GitHub repository (owner/repo) for release checks.")
    parser.add_argument("--release-url", help=argparse.SUPPRESS)
    parser.add_argument("--install-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--restart-exe", help=argparse.SUPPRESS)
    parser.add_argument("--restart-arg", action="append", default=[], help=argparse.SUPPRESS)
    parser.add_argument("--control-activity", default="idle", help=argparse.SUPPRESS)
    parser.add_argument("--yes", action="store_true", help="Apply update without interactive prompt.")
    args = parser.parse_args()
    if args.stdio:
        if (
            args.command != "serve"
            or args.access_mode == "full"
            or args.stop_on_stdin
            or args.client
            or args.hub_daemon
        ):
            parser.error("--stdio requires standard safe-mode serve without HTTP/full-access flags.")
        return serve_stdio(no_bridge=args.no_bridge, hub_port=args.hub_port)
    if args.hub_daemon and (args.command != "serve" or args.access_mode == "full" or args.stop_on_stdin or args.client):
        parser.error("--hub-daemon requires standard safe-mode serve.")
    if args.command == "check-update":
        info = check_release_with_etag(repo=args.repo, release_api_url=args.release_url)
        print(json.dumps({
            "current_version": VERSION,
            "latest_version": info.get("latest_version"),
            "update_available": bool(info.get("update_available", False)),
            "release_url": info.get("release_url"),
            "zip_url": info.get("zip_url"),
            "sha256_url": info.get("sha256_url"),
            "not_modified": bool(info.get("not_modified", False)),
        }, ensure_ascii=False, indent=2))
        return 0
    if args.command == "update":
        allowed, reason = can_trigger_update(args.control_activity)
        if not allowed:
            print(reason, file=sys.stderr)
            return 2
        release = fetch_latest_release(repo=args.repo, release_api_url=args.release_url)
        if not is_newer_version(release.version, VERSION):
            print(f"Already up to date (current={VERSION}, latest={release.version}).")
            return 0
        if not args.yes:
            if not sys.stdin.isatty():
                parser.error("Use --yes to apply updates non-interactively.")
            answer = input(f"Update {SERVER_NAME} from {VERSION} to {release.version}? [y/N]: ").strip().lower()
            if answer not in {"y", "yes"}:
                print("Update cancelled.")
                return 0
        install_dir = (args.install_dir or Path(__file__).resolve().parents[2]).resolve()
        staging_dir, payload_dir = download_and_stage_release(release)
        spawn_detached_updater(
            install_dir=install_dir,
            staging_dir=staging_dir,
            payload_dir=payload_dir,
            target_pid=os.getpid(),
            restart_exe=args.restart_exe,
            restart_args=args.restart_arg,
        )
        print(f"Staged update {release.version}; exiting for safe replacement...")
        return 0
    if args.access_mode == "full":
        if args.command != "serve" or args.client or args.stop_on_stdin:
            parser.error("Full access requires local serve and no legacy launcher options.")
        try:
            return serve_full_access(args.full_access_settings)
        except (OSError, ValueError) as error:
            # OS/TOML errors can include local paths and raw user configuration.
            if type(error) is ValueError:
                parser.error(str(error))
            parser.error("The Full Access mode could not start.")
    if args.full_access_settings is not None:
        parser.error("Full-access settings require --access-mode full.")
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
            "endpoint": ENDPOINT.local_url,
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
    requested_port = args.hub_port if args.hub_port is not None else _env_hub_port()
    bind_port = ENDPOINT.bind_port if requested_port is None else int(requested_port)
    try:
        listener = listen((ENDPOINT.bind_host, bind_port))
    except OSError:
        if args.hub_daemon and requested_port is None:
            listener = listen((ENDPOINT.bind_host, 0))
        else:
            raise

    hub_local_token = secrets.token_urlsafe(32)
    runtime_path = default_hub_runtime_path()
    with listener:
        actual_port = listener.getsockname()[1]
        policy_path = service_policy_path(state.folder)
        initialize_policy(policy_path)
        controls = Controls(state, enable_update_monitor=True)
        controls.desktop.local_policy_path = policy_path
        controls.warm_capture()
        controls.warm_ocr()
        hotkey = StopHotkey(lambda: (controls.stop(), state.audit("local_hotkey_stop", "L0", "success", 0)))
        try:
            controls.hotkey_registered = hotkey.start()
            status = STOP_HOTKEY_LABEL if controls.hotkey_registered else "unavailable (use Ctrl+C)"
            app = create_app(state, controls, port=actual_port, hub_local_token=hub_local_token)
            info = build_hub_runtime_info(
                port=actual_port,
                local_token=hub_local_token,
                access_mode="safe",
                state_dir=state.folder,
                db_path=controls.hub.db_path,
            )
            write_hub_runtime(info, runtime_path)
            print(f"{SERVER_NAME} · http://{ENDPOINT.bind_host}:{actual_port}{ENDPOINT.path} · emergency stop {status}", flush=True)
            server = uvicorn.Server(uvicorn.Config(
                app,
                host=ENDPOINT.bind_host, port=actual_port, proxy_headers=False, access_log=False,
                server_header=False, timeout_keep_alive=5, timeout_graceful_shutdown=8,
            ))
            if args.stop_on_stdin:
                threading.Thread(target=report_control_activity, args=(controls,), daemon=True).start()
                threading.Thread(target=watch_launcher_input, args=(server, controls), daemon=True).start()
            server.run(sockets=[listener])
        finally:
            clear_hub_runtime(runtime_path, pid=os.getpid(), local_token=hub_local_token)
            hotkey.close()
            controls.shutdown()
    return 0


if __name__ == "__main__":
    if os.name != "nt":
        sys.exit(f"{SERVER_NAME} requires Windows.")
    sys.exit(main())
