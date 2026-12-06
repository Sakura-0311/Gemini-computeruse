"""Private MCP and native Windows acceptance tests for Phase 2."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import ctypes as ct
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from desktop_smoke import Client
from gemini_computer_use import full_access_shell as native
from gemini_computer_use import full_access_files as files
from gemini_computer_use import window_security
from gemini_computer_use.full_access import load_settings
from gemini_computer_use.full_access_files import FullAccessFiles, TEXT_BYTES
from gemini_computer_use.input_devices import ActionRejected
from gemini_computer_use.window_security import unelevated_operator
from gemini_computer_use.windows import _open_process
from gemini_computer_use.worker_job import JobLimits, WorkerJob
from test_full_access_phase_one import instance


def wait_until(condition):
    until = monotonic() + 8
    while not condition():
        if monotonic() >= until:
            raise AssertionError("The private test subprocess did not reach the expected state.")
        sleep(0.02)


def alive(pid):
    handle = _open_process(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return False
    try:
        return native._wait(handle, 0) == 258
    finally:
        native._close(handle)


def sleep_child():
    return (
        r'$p = Start-Process "$PSHOME\powershell.exe" -ArgumentList '
        "'-NoProfile -NonInteractive -Command Start-Sleep 30' -NoNewWindow -PassThru; "
    )


@contextmanager
def unelevated_fixture():
    if not unelevated_operator():
        raise AssertionError("The private native test runner must be unelevated.")
    yield


def shell_pool(**limits):
    options = {"memory_mib": 1024, "process_limit": 16, "default_timeout": 30, "max_timeout": 180}
    return native.ShellPool((), **{**options, **limits})


class NativeShellTests(TestCase):
    def test_cmd_and_powershell_exit_code_and_independent_streams(self):
        with TemporaryDirectory() as folder, unelevated_fixture():
            pool = shell_pool()
            for engine, command, code in (
                ("cmd", "echo stdout & echo stderr 1>&2 & exit /b 7", 7),
                ("powershell", '[Console]::Write("stdout"); [Console]::Error.Write("stderr"); exit 9', 9),
            ):
                with self.subTest(engine=engine):
                    result = pool.run("task", engine, command, Path(folder), 5, lambda: True)
                    self.assertEqual((result["status"], result["exit_code"]), ("completed", code))
                    self.assertIn("stdout", result["stdout"])
                    self.assertIn("stderr", result["stderr"])

    def test_rule_denials_and_standard_user_gate_before_any_launch(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            protected = root / "mode.toml"
            pool = native.ShellPool((protected,), memory_mib=1024, process_limit=16,
                                    default_timeout=30, max_timeout=180)
            with patch.object(native, "_create") as create, patch.object(native, "unelevated_operator", return_value=False):
                for command in ("shutdown.exe /r", "diskpart", "format-volume", r"Get-Item \\.\C:",
                                "Start-Process cmd -Verb RunAs", "echo blocked > mode.toml",
                                'echo blocked > "' + str(protected) + '"'):
                    with self.subTest(command=command), self.assertRaisesRegex(ActionRejected, "protected"):
                        pool.run("task", "cmd", command, root, None, lambda: True)
                with self.assertRaisesRegex(ActionRejected, "unelevated"):
                    pool.run("task", "cmd", "echo allowed", root, None, lambda: True)
                create.assert_not_called()

    def test_root_exit_closes_descendants_that_inherited_pipes(self):
        with TemporaryDirectory() as folder, unelevated_fixture():
            result = shell_pool().run("task", "powershell", sleep_child() + "$p.Id", Path(folder), 6, lambda: True)
            self.assertEqual(result["exit_code"], 0)
            self.assertFalse(alive(int(result["stdout"].strip())))
            self.assertLess(result["elapsed_ms"], 6000)

    def test_timeout_terminates_descendant_and_keeps_bounded_output(self):
        with TemporaryDirectory() as folder, unelevated_fixture():
            script = sleep_child() + "$p.Id; Start-Sleep 30"
            result = shell_pool().run("task", "powershell", script, Path(folder), 3, lambda: True)
            self.assertEqual((result["status"], result["exit_code"], result["outcome"]), ("timed_out", None, "unknown"))
            self.assertFalse(alive(int(result["stdout"].strip())))

    def test_both_streams_drain_past_cap_and_truncated_utf8_drops_partial_codepoint(self):
        with TemporaryDirectory() as folder, unelevated_fixture():
            command = '[Console]::Write(([string][char]0x20ac) * 60000); [Console]::Error.Write("e" * 150000)'
            result = shell_pool().run("task", "powershell", command, Path(folder), 8, lambda: True)
            self.assertTrue(result["stdout_truncated"] and result["stderr_truncated"])
            self.assertEqual(result["stdout"], "\u20ac" * (native._OUTPUT_BYTES // 3))
            self.assertEqual(result["stderr"], "e" * native._OUTPUT_BYTES)

    def test_native_job_process_limit_prevents_child_and_settings_protect_hard_timeout(self):
        with TemporaryDirectory() as folder, unelevated_fixture():
            root = Path(folder)
            result = shell_pool(process_limit=1, max_timeout=5).run(
                "task", "powershell", "try { " + sleep_child() + "$p.Id; exit 90 } catch { exit 13 }",
                root, 5, lambda: True,
            )
            self.assertEqual(result["exit_code"], 13)
            with self.assertRaisesRegex(ActionRejected, "timeout limit"):
                shell_pool(max_timeout=5).run("task", "cmd", "echo blocked", root, 6, lambda: True)
            settings = root / "settings.toml"
            settings.write_text("shell_max_timeout_s = 181\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "allowed range"):
                load_settings(settings, root / "legacy")

    def test_emergency_stop_between_create_and_assign_never_resumes_the_root(self):
        with TemporaryDirectory() as folder, unelevated_fixture(), ThreadPoolExecutor(1) as executor:
            pool = shell_pool()
            created, release = Event(), Event()
            original = native._create
            pid = []

            def freeze(*args):
                result = original(*args)
                if result:
                    pid.append(ct.cast(args[-1], ct.POINTER(native._ProcessInfo)).contents.pid)
                    created.set()
                    if not release.wait(6):
                        raise AssertionError("Private startup test failed to return the process handle.")
                return result

            with patch.object(native, "_create", side_effect=freeze), patch.object(native, "_resume") as resume:
                request = executor.submit(pool.run, "task", "cmd", "echo blocked", Path(folder), 5, lambda: True)
                try:
                    self.assertTrue(created.wait(5))
                    pool.stop()
                finally:
                    release.set()
                with self.assertRaisesRegex(ActionRejected, "before execution"):
                    request.result(6)
                resume.assert_not_called()
            self.assertFalse(alive(pid[0]))
            with self.assertRaisesRegex(ActionRejected, "no longer active"):
                pool.run("new", "cmd", "echo blocked", Path(folder), None, lambda: True)


    def test_native_job_has_memory_and_process_caps_without_breakaway(self):
        job = WorkerJob(memory_mib=1024, process_limit=16)
        try:
            limits = JobLimits()
            self.assertTrue(job._query(job._handle, 9, ct.byref(limits), ct.sizeof(limits), None))
            self.assertEqual(limits.limits.flags, 0x2000 | 0x0200 | 0x0008)
            self.assertEqual(limits.job_memory, 1024 * 1024 * 1024)
            self.assertEqual(limits.limits.active_limit, 16)
        finally:
            job.stop()

    def test_request_cancellation_kills_job_and_returns_unknown(self):
        with TemporaryDirectory() as folder, unelevated_fixture(), ThreadPoolExecutor(1) as executor:
            marker = Path(folder) / "child.txt"
            stop = Event()
            pool = shell_pool()
            command = sleep_child() + "[IO.File]::WriteAllText('child.txt', [string]$p.Id); Start-Sleep 30"
            future = executor.submit(pool.run, "job", "powershell", command, Path(folder), 10,
                                     lambda: not stop.is_set())
            try:
                wait_until(lambda: marker.exists() and marker.stat().st_size > 0)
                self.assertTrue(alive(int(marker.read_text())))
            finally:
                stop.set()
            with self.assertRaises(ActionRejected) as error:
                future.result(timeout=4)
            self.assertTrue(error.exception.outcome_unknown)
            self.assertFalse(alive(int(marker.read_text())))


    def test_operator_gate_requires_medium_integrity_without_elevation_or_uiaccess(self):
        for level, privileged, expected in ((0x1000, False, False), (0x2000, False, True), (0x2100, False, True),
                                            (0x2000, True, False), (0x3000, False, False)):
            with self.subTest(level=level, privileged=privileged), patch.object(
                window_security, "_operator", return_value=(b"fixture-user", level, privileged),
            ):
                self.assertEqual(window_security.unelevated_operator(), expected)

    def test_powershell_utf8_chinese_paths_quotes_and_json_roundtrip(self):
        with TemporaryDirectory() as folder, unelevated_fixture():
            cn_dir = Path(folder) / "中文测试目录"
            cn_dir.mkdir()
            target = cn_dir / "配置文件.txt"
            target.write_text("内容", encoding="utf-8")
            command = (
                f'$p = "{target}"; '
                '$payload = [ordered]@{ path = $p; exists = (Test-Path -LiteralPath $p); '
                'msg = "单引号\'内嵌\'与""双引号""中文正常" }; '
                '[Console]::Write(($payload | ConvertTo-Json -Compress))'
            )
            result = shell_pool().run("task", "powershell", command, cn_dir, 8, lambda: True)
            self.assertEqual((result["status"], result["exit_code"]), ("completed", 0))
            parsed = json.loads(result["stdout"])
            self.assertEqual(parsed["path"], str(target))
            self.assertTrue(parsed["exists"])
            self.assertEqual(parsed["msg"], '单引号\'内嵌\'与"双引号"中文正常')

    def test_powershell_large_script_uses_bom_file_channel_and_cleans_up(self):
        with TemporaryDirectory() as folder, unelevated_fixture():
            import tempfile
            before_ps1 = set(Path(tempfile.gettempdir()).glob("gcu-ps-*.ps1"))
            padding = "# 中文注释填充\n" * 2400  # >32KB in UTF-8, >60KB in UTF-16-LE base64
            command = padding + '$x = "大脚本UTF8测试成功"; [Console]::Write($x)'
            self.assertGreater(len(command.encode("utf-8")), 30 * 1024)
            seen_lines = []
            original_prepare = native._prepare_command

            def spy_prepare(engine, cmd, system):
                img, line, temp_path = original_prepare(engine, cmd, system)
                seen_lines.append((line, temp_path))
                return img, line, temp_path

            with patch.object(native, "_prepare_command", side_effect=spy_prepare):
                result = shell_pool().run("task", "powershell", command, Path(folder), 8, lambda: True)

            self.assertEqual((result["status"], result["exit_code"]), ("completed", 0))
            self.assertEqual(result["stdout"], "大脚本UTF8测试成功")
            self.assertEqual(len(seen_lines), 1)
            line, temp_path = seen_lines[0]
            self.assertIn(" -File ", line)
            self.assertIsNotNone(temp_path)
            self.assertFalse(temp_path.exists())
            after_ps1 = set(Path(tempfile.gettempdir()).glob("gcu-ps-*.ps1"))
            self.assertEqual(after_ps1 - before_ps1, set())

    def test_timeout_triggers_taskkill_tree_and_kills_grandchildren(self):
        with TemporaryDirectory() as folder, unelevated_fixture():
            script = sleep_child() + "[Console]::WriteLine($p.Id); Start-Sleep 30"
            with patch.object(native, "_taskkill_tree", wraps=native._taskkill_tree) as taskkill_spy:
                result = shell_pool().run("task", "powershell", script, Path(folder), 2, lambda: True)
            self.assertEqual((result["status"], result["exit_code"], result["outcome"]), ("timed_out", None, "unknown"))
            taskkill_spy.assert_called()
            child_pid = int(result["stdout"].strip().splitlines()[0])
            self.assertFalse(alive(child_pid))


class FileHandleTests(TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.root = Path(temporary)
        self.files = FullAccessFiles([temporary], (self.root / "private",))

    def run_file(self, operation, path, *, destination=None, text=None, check=lambda: None, confirm=lambda *_: True):
        return self.files.run(operation, str(path), None if destination is None else str(destination), text, check, confirm)

    def test_path_formats_system_directories_and_same_user_control_plane_are_denied(self):
        drive = self.root.anchor
        for path in (r"\\missing.invalid\files\a", r"\\.\C:\a", r"\\?\C:\a", self.root / "test:extra",
                     str(self.root) + r"\..\escape", drive + r"Windows\System32\cmd.exe",
                     self.root / "private" / "state.toml"):
            with self.subTest(path=path), self.assertRaisesRegex(ActionRejected, "path|Reserved"):
                self.run_file("read", path)

    def test_junction_and_hard_link_are_not_traversed_or_written(self):
        target = self.root / "real"
        target.mkdir()
        content = target / "file.txt"
        content.write_text("preserve", encoding="utf-8")
        hard = self.root / "hard.txt"
        os.link(content, hard)
        try:
            with self.assertRaisesRegex(ActionRejected, "multiply linked"):
                self.run_file("write", hard, text="unsafe")
        finally:
            hard.unlink()
        junction = self.root / "shortcut"
        subprocess.run([os.environ["COMSPEC"], "/d", "/c", "mklink", "/J", str(junction), str(target)],
                       check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            with self.assertRaisesRegex(ActionRejected, "different file path|Redirected"):
                self.run_file("read", junction / content.name)
        finally:
            junction.rmdir()
        self.assertEqual(content.read_text(encoding="utf-8"), "preserve")

    def test_binary_digest_is_bounded_and_binary_overwrite_is_refused(self):
        binary = self.root / "binary.txt"
        binary.write_bytes(b"\0" * (TEXT_BYTES + 6))
        read = self.run_file("read", binary)
        self.assertNotIn("text", read)
        self.assertEqual((read["kind"], read["digest_bytes"], read["digest_complete"]), ("binary", TEXT_BYTES, False))
        with self.assertRaisesRegex(ActionRejected, "bounded UTF-8"):
            self.run_file("write", binary, text="preserve binary")

    def test_replacing_a_configured_root_does_not_transfer_its_authority(self):
        data = self.root / "configured"
        data.mkdir()
        files = FullAccessFiles([str(data)], ())
        data.rename(self.root / "original")
        data.mkdir()
        (data / "new.txt").write_text("different root", encoding="utf-8")
        with self.assertRaisesRegex(ActionRejected, "root changed"):
            files.run("list", str(data), None, None, lambda: None, lambda *_: True)

    def test_overwrite_substitution_is_rejected_and_cancellation_preserves_destination(self):
        target = self.root / "target.txt"
        target.write_text("original", encoding="utf-8")
        actual = self.files._publish

        def substitute(staged, staged_id, data, path, identity, check):
            replacement = path.with_suffix(".new")
            replacement.write_text("replacement", encoding="utf-8")
            replacement.replace(path)
            return actual(staged, staged_id, data, path, identity, check)

        with patch.object(self.files, "_publish", side_effect=substitute):
            with self.assertRaisesRegex(ActionRejected, "changed"):
                self.run_file("write", target, text="should be denied")
        self.assertEqual(target.read_text(encoding="utf-8"), "replacement")
        calls = 0

        def check():
            nonlocal calls
            calls += 1
            if calls == 3:
                raise ActionRejected("fixture cancellation before commit")

        with self.assertRaisesRegex(ActionRejected, "fixture cancellation"):
            self.run_file("write", target, text="should preserve destination", check=check)
        self.assertEqual(target.read_text(encoding="utf-8"), "replacement")
        self.assertFalse(list(self.root.glob(".gemini-write-*")))

    def test_overwrite_flushes_and_publishes_a_same_directory_temporary(self):
        target = self.root / "existing.txt"
        target.write_text("before", encoding="utf-8")
        native_move = files._move_file

        def replace_after_close(source, destination, flags):
            with Path(source).open("r+b") as staged, Path(destination).open("r+b") as original:
                self.assertEqual(staged.read(), b"after")
                self.assertEqual(original.read(), b"before")
            return native_move(source, destination, flags)

        with (patch.object(files, "_flush", wraps=files._flush) as flush,
              patch.object(files, "_move_file", side_effect=replace_after_close) as move):
            self.run_file("write", target, text="after")
            flush.assert_called_once()
            source, destination, flags = move.call_args.args
            self.assertEqual((Path(source).parent, Path(destination)), (target.parent, target))
            self.assertNotEqual(Path(source), target)
            self.assertEqual(flags, 0x9)
        self.assertEqual(target.read_text(encoding="utf-8"), "after")
        self.assertFalse(list(self.root.glob(".gemini-write-*")))

    def test_replacement_error_preserves_existing_data_and_cleans_temporary(self):
        target = self.root / "existing.txt"
        target.write_text("before", encoding="utf-8")

        def deny_replace(*_):
            ct.set_last_error(5)
            return False

        with patch.object(files, "_move_file", side_effect=deny_replace), self.assertRaises(OSError):
            self.run_file("write", target, text="after")
        self.assertEqual(target.read_text(encoding="utf-8"), "before")
        self.assertFalse(list(self.root.glob(".gemini-write-*")))

    def test_staged_content_changed_after_close_is_rejected_and_removed(self):
        target = self.root / "existing.txt"
        target.write_text("before", encoding="utf-8")
        publish = self.files._publish

        def modify_temporary(temporary, *args):
            temporary.write_text("other", encoding="utf-8")
            return publish(temporary, *args)

        with (patch.object(self.files, "_publish", side_effect=modify_temporary),
              self.assertRaisesRegex(ActionRejected, "temporary file changed")):
            self.run_file("write", target, text="after")
        self.assertEqual(target.read_text(encoding="utf-8"), "before")
        self.assertFalse(list(self.root.glob(".gemini-write-*")))

    def test_flush_failure_never_publishes_and_cleans_temporary(self):
        target = self.root / "existing.txt"
        target.write_text("before", encoding="utf-8")
        with (patch.object(files, "_flush", return_value=False), patch.object(files, "_move_file") as move,
              self.assertRaises(OSError)):
            self.run_file("write", target, text="after")
        move.assert_not_called()
        self.assertEqual(target.read_text(encoding="utf-8"), "before")
        self.assertFalse(list(self.root.glob(".gemini-write-*")))

    def test_removable_volume_requires_explicit_root_and_network_drives_are_denied(self):
        identity = SimpleNamespace(st_dev=42, st_ino=1)
        with (patch.object(files, "_drive_type", side_effect=lambda drive: 4 if drive.startswith("N:") else 2),
              patch.object(files, "_pinned_directories", return_value=nullcontext((1, identity)))):
            authorized = FullAccessFiles(["Q:\\", r"R:\data"], ())
            self.assertEqual(authorized._path(r"Q:\note.txt"), Path(r"Q:\note.txt"))
            self.assertEqual(authorized._path(r"R:\data\note.txt"), Path(r"R:\data\note.txt"))
            for candidate in (r"P:\note.txt", r"R:\other\note.txt", r"N:\note.txt", r"Q:\Windows\file",
                              r"Q:\data\file.txt:stream", r"\\remote\share\note.txt", r"\\?\Q:\note.txt"):
                with self.subTest(candidate=candidate), self.assertRaises(ActionRejected):
                    authorized._path(candidate)

    def test_non_ntfs_link_count_fallback_keeps_list_read_and_overwrite_usable(self):
        path = self.root / "text.txt"
        path.write_text("before", encoding="utf-8")
        real_fstat = os.fstat

        def no_link_count(fd):
            info = real_fstat(fd)
            return SimpleNamespace(
                st_mode=info.st_mode, st_file_attributes=info.st_file_attributes, st_nlink=0,
                st_size=info.st_size, st_ino=info.st_ino, st_dev=info.st_dev, st_mtime_ns=info.st_mtime_ns,
            )

        with (patch.object(files.os, "fstat", side_effect=no_link_count),
              patch.object(files, "_volume_info", return_value=True) as volume_info):
            self.assertEqual(self.run_file("list", self.root)["entries"], [{"name": path.name, "directory": False}])
            self.assertEqual(self.run_file("read", path)["text"], "before")
            self.run_file("write", path, text="after")
            volume_info.assert_called()
        self.assertEqual(path.read_text(encoding="utf-8"), "after")

    def test_delete_demands_fresh_confirmation_and_pins_target_during_it(self):
        target = self.root / "remove.txt"
        target.write_text("data", encoding="utf-8")
        calls = []

        def decline(path, _):
            calls.append(path)
            with self.assertRaises(OSError):
                path.rename(path.with_suffix(".moved"))
            return False

        with self.assertRaisesRegex(ActionRejected, "expired"):
            self.run_file("delete", target, confirm=decline)
        self.assertEqual(calls, [target])
        self.assertTrue(target.exists())
        self.run_file("delete", target)
        self.assertFalse(target.exists())


class PrivateMcpPhaseTwoTests(TestCase):
    def test_auto_neither_discovers_nor_executes_phase_two(self):
        with instance(full=False) as runtime:
            client = Client(runtime.port, runtime.credential)
            try:
                names = {item["name"] for item in client.result("tools/list", {})["tools"]}
                self.assertEqual(len(names), 60)
                self.assertTrue({"shell_run", "filesystem"}.isdisjoint(names))
                with self.assertRaisesRegex(ActionRejected, "full-access"):
                    runtime.controls.shell_run("task", "cmd", "echo denied", None, None)
                with self.assertRaisesRegex(ActionRejected, "full-access"):
                    runtime.controls.filesystem("task", "list", "C:\\", None, None)
            finally:
                client.request("DELETE")

    def test_private_filesystem_round_trip_and_large_body_limit_without_confirmation(self):
        with TemporaryDirectory() as folder:
            parent = Path(folder)
            first, second = parent / "first", parent / "second"
            first.mkdir()
            second.mkdir()
            settings = parent / "full.toml"
            settings.write_text(f"data_roots = {json.dumps([str(first), str(second)])}", encoding="utf-8")
            with instance(full=True, settings_path=settings) as runtime:
                client = Client(runtime.port, runtime.credential)
                try:
                    self.assertTrue(client.tool("get_status")["effective_capabilities"]["filesystem"]["enabled"])
                    task = client.tool("begin_desktop_session")["desktop_session"]

                    def fs(operation, path, **args):
                        return client.tool("filesystem", desktop_session=task, operation=operation, path=str(path), **args)

                    with patch.object(runtime.controls.desktop, "approve") as approve:
                        target = first / "nested" / "file.txt"
                        fs("mkdir", target.parent)
                        fs("write", target, text="x" * TEXT_BYTES)
                        fs("write", target, text="updated")
                        destination = second / target.name
                        fs("move", target, destination=str(destination))
                        self.assertEqual(fs("read", destination)["text"], "updated")
                        self.assertEqual(fs("list", second)["entries"], [{"name": target.name, "directory": False}])
                        approve.assert_not_called()
                        fs("delete", destination)
                        approve.assert_called_once()
                    self.assertFalse(destination.exists())
                finally:
                    client.request("DELETE")

    def test_parallel_task_end_and_emergency_stop_kill_jobs_and_redact_all_paths(self):
        with instance(full=True, trace=True) as runtime, TemporaryDirectory() as folder, unelevated_fixture():
            marker = Path(folder) / "running.txt"
            first, second = (Client(runtime.port, runtime.credential) for _ in range(2))
            sensitive = "secret_phase_two_example_marker"
            try:
                task = first.tool("begin_desktop_session")["desktop_session"]
                good = first.tool("shell_run", desktop_session=task, engine="cmd", command=f"echo {sensitive}")
                self.assertIn(sensitive, good["stdout"])
                first.tool("shell_run", desktop_session=task, engine="cmd", command=f"shutdown /r & echo {sensitive}",
                           denied=True)
                for stop_tool in ("end_desktop_session", "emergency_stop"):
                    marker.unlink(missing_ok=True)
                    task = first.tool("begin_desktop_session")["desktop_session"]
                    script = (sleep_child() + "[IO.File]::WriteAllText('running.txt', [string]$p.Id); "
                              f"[Console]::WriteLine('{sensitive}'); Start-Sleep 30")
                    with ThreadPoolExecutor(1) as executor:
                        pending = executor.submit(first.tool, "shell_run", denied=True, desktop_session=task,
                                                  engine="powershell", command=script, cwd=folder)
                        wait_until(lambda: marker.exists() and marker.stat().st_size > 0)
                        pid = int(marker.read_text(encoding="utf-8"))
                        self.assertTrue(alive(pid))
                        busy = second.tool("shell_run", denied=True, desktop_session=task, engine="cmd",
                                           command="echo unavailable")
                        self.assertIn("operation_busy", json.dumps(busy))
                        kwargs = {"desktop_session": task} if stop_tool == "end_desktop_session" else {}
                        second.tool(stop_tool, **kwargs)
                        denied = pending.result(7)
                        self.assertIn("action_outcome_unknown", json.dumps(denied))
                        self.assertFalse(alive(pid))
                self.assertFalse(second.tool("get_status")["effective_capabilities"]["shell"]["enabled"])
                trace = runtime.state.transport_trace_path.read_text(encoding="utf-8")
                audit = runtime.state.audit_path.read_text(encoding="utf-8")
                for secret in (sensitive, folder, runtime.credential, task):
                    self.assertNotIn(secret, trace + audit)
                events = [json.loads(line) for line in audit.splitlines() if '"shell_run"' in line]
                self.assertTrue({"success", "denied", "unknown"}.issubset({item["result"] for item in events}))
            finally:
                first.request("DELETE")
                second.request("DELETE")
