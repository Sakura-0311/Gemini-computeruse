"""Verify named mounts use the running frozen policy even after an approval."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from gemini_computer_use.desktop import ActionRejected
from gemini_computer_use.local_tools import WorkspaceFiles
from gemini_computer_use.policy_loader import load_policy


def denied(operation):
    try:
        operation()
    except ActionRejected:
        return
    raise AssertionError("An out-of-scope mounted workspace action was accepted.")


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        root = Path(folder)
        state, read_only, writable, blocked = (root / name for name in ("state", "ro", "rw", "denied"))
        for directory in (state, read_only, writable, blocked):
            directory.mkdir()
        (read_only / "source.txt").write_text("synthetic fixture", encoding="utf-8")
        policy = load_policy()
        filesystem = policy["filesystem_scope"]
        filesystem.update(
            workspace_root=str(root), mounted_read_only_roots=["ro"],
            mounted_read_write_roots=["rw", "denied", "state", "."],
            hard_deny_paths=["denied", "rw/secret.txt", "state/workspace/protected.txt"],
        )
        (writable / "secret.txt").write_text("synthetic secret", encoding="utf-8")
        approved = Mock()
        approved.authorize_mcp_action.return_value = "fixture-task"
        work = WorkspaceFiles(state / "workspace", approved, mounts={"ro": str(read_only), "rw": str(writable),
                                                                      "denied": str(blocked), "outside": str(root),
                                                                      "state": str(state)})
        with patch("gemini_computer_use.local_tools.load_policy", return_value=policy):
            assert work.list()["names"] == []
            protected = state / "workspace" / "protected.txt"
            (state / "workspace" / "ordinary.txt").write_text("fixture", encoding="utf-8")
            assert work.list("rw")["names"] == []
            denied(lambda: work.create("protected.txt", "fixture"))
            assert not protected.exists()
            protected.write_text("synthetic protected data", encoding="utf-8")
            assert work.list()["names"] == ["ordinary.txt"]
            denied(lambda: work.read("protected.txt", "fixture-task"))
            denied(lambda: work.read("secret.txt", "fixture-task", "rw"))
            denied(lambda: work.create("secret.txt", "fixture", "fixture-task", "rw"))
            denied(lambda: work.move("secret.txt", "moved.txt", "fixture-task", "rw"))
            denied(lambda: work.remove(True, "secret.txt", "fixture-task", "rw"))
            approved.approve.assert_not_called()
            assert work.list("ro")["names"] == ["source.txt"]
            assert work.read("source.txt", "fixture-task", "ro")["text"] == "synthetic fixture"
            denied(lambda: work.create("blocked.txt", "fixture", "fixture-task", "ro"))
            denied(lambda: work.list("denied"))
            denied(lambda: work.list("outside"))
            denied(lambda: work.list("state"))
            denied(lambda: work.read("../source.txt", "fixture-task", "rw"))
            work.create("new.txt", "fixture", "fixture-task", "rw")
            assert approved.authorize_mcp_action.call_args.kwargs["scoped_to"][:2] == ("rw", "new.txt")
            denied(lambda: work.move("new.txt", "secret.txt", "fixture-task", "rw"))
            work.move("new.txt", "renamed.txt", "fixture-task", "rw")
            file = writable / "renamed.txt"
            assert file.read_text(encoding="utf-8") == "fixture"
            denied(lambda: work.remove(False, "renamed.txt", "fixture-task", "rw"))
            approved.approve.side_effect = ActionRejected("denied locally")
            denied(lambda: work.remove(True, "renamed.txt", "fixture-task", "rw"))
            assert file.is_file()

            def replace_after_approval(*_args, **_kwargs):
                file.rename(writable / "original.txt")
                file.write_text("replacement", encoding="utf-8")

            approved.approve.side_effect = replace_after_approval
            denied(lambda: work.remove(True, "renamed.txt", "fixture-task", "rw"))
            assert file.read_text(encoding="utf-8") == "replacement"
            approved.approve.side_effect = None
            assert work.remove(True, "renamed.txt", "fixture-task", "rw")["removed"] == "renamed.txt"
            assert approved.approve.call_args.kwargs["risk"] == "L3"
            assert not file.exists() and (writable / "original.txt").read_text(encoding="utf-8") == "fixture"

            def remove_mount(*_args, **_kwargs):
                filesystem["mounted_read_write_roots"].remove("rw")
                return "fixture-task"

            approved.authorize_mcp_action.side_effect = remove_mount
            denied(lambda: work.create("revoked.txt", "fixture", "fixture-task", "rw"))
            assert not (writable / "revoked.txt").exists()
    print("Named mount authorization, ACL policy boundary, read-only and mid-confirmation revocation passed.")
