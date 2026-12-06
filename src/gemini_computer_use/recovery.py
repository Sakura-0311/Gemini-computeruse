"""Machine-readable recovery hints for MCP tool errors and warnings."""

import json
import re


_HINTS = {
    "LOCK_HELD": (
        "hub_lock",
        "Another agent currently holds the required window or foreground_input lock. "
        "Wait via hub_lock(action='acquire', wait_timeout_s=...) or coordinate via hub_mail.",
    ),
    "TASK_ALREADY_CLAIMED": (
        "hub_task",
        "Another agent already claimed or transitioned this task. List pending tasks via hub_task(action='list', status='pending').",
    ),
    "DEPENDENCIES_UNMET": (
        "hub_task",
        "Wait for the listed blocking tasks to finish using hub_task(action='wait', task_ids=..., mode='all') before claiming or dispatching.",
    ),
    "WORKTREE_DIRTY": (
        "hub_task",
        "Inspect, commit, or discard uncommitted changes in the worktree, or call hub_task(action='cleanup_worktree', force=true) to discard it.",
    ),
    "LEASE_EXPIRED": ("get_status", "Call get_status, then select_window to establish a new lease."),
    "emergency_stop": ("local_restart", "Wait for a local restart before requesting another action."),
    "control_paused": ("local_resume", "Wait for someone at the computer to resume control, then take a fresh observation."),
    "desktop_unavailable": ("local_unlock", "Wait for the interactive Windows desktop to be available."),
    "operation_busy": ("wait_for_idle", "Check get_status before requesting another action."),
    "operation_cancelled": ("observe_window", "Observe the window before deciding what to do next."),
    "approval_unavailable": ("await_local_approval", "Wait for a new local instruction before requesting approval again."),
    "scope_not_granted": (
        "local_restart", "Select the required permission scope in the Gemini MCP console and restart the service.",
    ),
    "window_unavailable": ("list_windows", "Find the intended window again and obtain a current lease."),
    "window_minimized": ("focus_window", "Restore or focus the authorized window first, then observe it again."),
    "foreground_changed": ("focus_window", "Focus the authorized window and refresh its state before sending input."),
    "foreground_activation_failed": ("local_focus", "Bring the intended window forward locally, then observe it again."),
    "window_changed": ("observe_window", "Read the current window state before choosing an action."),
    "stale_observation": ("observe_window", "Use a fresh foreground observation from the same lease."),
    "point_obscured": ("observe_window", "Check the foreground window and the current point before choosing an action."),
    "control_changed": ("observe_window", "Find the intended control again from a fresh state."),
    "control_unavailable": ("observe_window", "Find a visible supported control in the current state."),
    "focus_changed": ("observe_window", "Check the current keyboard focus before sending input."),
    "focus_unverified": ("observe_window", "Inspect the focused control before attempting further input."),
    "physical_input_active": ("wait_for_local_input", "Wait for the user to release their keys or mouse buttons, then observe again."),
    "user_takeover": ("observe_window", "The local user took over. Refresh the window before sending input."),
    "USER_INTERRUPTED": ("observe_window", "The local user took over. Refresh the window before sending input."),
    "foreground_guard_unavailable": ("observe_window", "Wait until local foreground control is available, then observe again."),
    "input_not_delivered": ("observe_window", "Observe the target again and check that Windows can receive input."),
    "uia_timeout": ("observe_screen", "Try a fresh screenshot without an accessibility scan."),
    "uia_unavailable": ("observe_screen", "Try a fresh screenshot without an accessibility scan."),
    "capture_timeout": ("observe_window", "Refresh the approved window state before choosing an action."),
    "capture_unavailable": ("focus_window", "Focus the approved window and take a foreground screenshot."),
    "background_authorization_required": ("select_window", "Select this window with background=true and obtain local approval."),
    "background_timeout": ("inspect_background_window", "Read a fresh background window state once the provider is responsive."),
    "chrome_profile_required": ("local_chrome_profile", "Have the user finish choosing a Chrome profile or Guest, then observe again."),
    "browser_disconnected": ("browser_isolated_start", "Start a fresh isolated browser and inspect the page state."),
    "viewport_unverified": ("local_focus", "Focus the paired browser tab, close any ambiguous panes, and take a fresh observation."),
    "tab_lease_revoked": ("local_pairing", "Pair the authorized fixture tab again before choosing a new action."),
    "browser_human_verification_required": (
        "await_human_verification", "Have the user complete any permitted verification manually. Do not replay the request.",
    ),
    "browser_interactive_sign_in_required": (
        "await_local_sign_in", "The user may choose an approved interactive sign-in and bind that tab locally.",
    ),
    "browser_client_certificate_required": (
        "await_local_certificate_selection", "The user may open the authorized site and select their certificate locally.",
    ),
    "browser_real_tab_route": (
        "local_pairing", "The local route recommends a fresh user-approved tab lease. No navigation was started.",
    ),
    "tab_bind_timeout": (
        "local_pairing", "Keep the companion browser open and retry once the local bridge reconnects.",
    ),
    "tab_bridge_lost": (
        "local_pairing", "Keep the companion browser open and retry once the local bridge reconnects.",
    ),
    "browser_http_error": ("review_http_response", "Review the server rejection before choosing another action."),
    # Preserve the error hint for callers that report a confirmed non-execution.
    "no_visual_change": (
        "observe_window",
        "The target area showed no visible change after the action. Do not repeat it blindly, "
        "especially for a write or delete action. Observe the current state first and decide "
        "from there whether the action actually took effect.",
    ),
}

# Codes not in this set default to retryable when the action is confirmed not executed
# (outcome="not_executed" -- nothing happened, so retrying carries no duplicate-effect risk).
# Codes in this set override that default to False even when not_executed, because retrying
# them without an external change (e.g. a new local instruction) cannot plausibly succeed.
_NOT_EXECUTED_NOT_RETRYABLE = frozenset({
    "emergency_stop", "control_paused", "desktop_unavailable", "approval_unavailable",
    "chrome_profile_required", "foreground_guard_unavailable", "scope_not_granted",
    "viewport_unverified", "tab_lease_revoked",
    "browser_human_verification_required", "browser_interactive_sign_in_required",
    "browser_client_certificate_required", "browser_real_tab_route", "browser_http_error",
})


def _default_retryable(code: str, *, outcome_unknown: bool) -> bool:
    """Infer a conservative default for whether retrying the same action is sensible.

    An outcome of "unknown" means the action may have already taken effect, so retrying it
    blindly risks a duplicate side effect (a second submit, a second delete); the default is
    therefore False. An outcome of "not_executed" means nothing happened, so retrying carries
    no duplicate-effect risk by itself -- the default is therefore True, unless the code is
    one where retrying without some other local change (approval, desktop unlock, a different
    Chrome profile choice, emergency stop clearing) cannot plausibly succeed on its own.
    """
    if outcome_unknown:
        return False
    return code not in _NOT_EXECUTED_NOT_RETRYABLE


def no_visual_change_recovery(*, background: bool = False) -> dict:
    """Recovery for an action that was delivered but whose effect is unconfirmed."""
    return {
        "outcome": "unknown",
        "next_step": "inspect_background_window" if background else "observe_window",
        "retryable": _default_retryable("no_visual_change", outcome_unknown=True),
        "instruction": (
            "The target area showed no visible change after the action. The action was dispatched, "
            "but its effect could not be confirmed -- do not repeat it blindly, especially for a write "
            "or delete action. Observe the current state first and decide from there."
        ),
    }


def recovery_text(code: str, message: str, *, tool: str, outcome_unknown: bool = False) -> str:
    """Preserve the standard text error while adding consistent next-step metadata."""
    text = f"[{code}] {message}"
    http_status = re.fullmatch(r"browser_http_([45][0-9]{2})", code)
    background = tool.startswith("background_") or tool == "inspect_background_window"
    if outcome_unknown:
        next_step = "inspect_background_window" if background else "observe_window"
        if tool.startswith("browser_isolated_"):
            next_step = "browser_isolated_snapshot"
        elif tool in {"launch_app", "select_window", "select_foreground"}:
            next_step = "list_windows"
        elif not background and not tool.startswith(("observe_", "inspect_", "focus_")) and tool not in {
            "click", "click_element", "drag", "scroll", "press_keys", "type_text", "navigate_browser", "set_window_state",
            "fill_field", "interact_and_wait",
        }:
            next_step = "verify_target_state"
        instruction = "Check the target using a fresh read-only observation. Do not repeat the action without verifying its effect."
        if tool == "write_clipboard":
            next_step, instruction = "inspect_clipboard_locally", "Check the clipboard locally before requesting another write."
        if code == "browser_disconnected":
            next_step = "browser_isolated_start"
            instruction = "Start a fresh isolated browser and verify whether the action took effect before repeating it."
        if code == "no_visual_change":
            recovery = no_visual_change_recovery(background=background)
            next_step, instruction = recovery["next_step"], recovery["instruction"]
    elif http_status:
        next_step, instruction = _HINTS["browser_http_error"]
    elif code in _HINTS:
        next_step, instruction = _HINTS[code]
        if background and code == "window_minimized":
            next_step, instruction = "local_restore", "Have the user restore the target, then inspect it again."
        if background and next_step in {"observe_window", "observe_screen"}:
            next_step = "inspect_background_window"
    else:
        return text
    if tool.startswith("browser_real_tab_") and code == "stale_observation":
        next_step = "browser_real_tab_snapshot"
        instruction = "Wait for the same-origin document to finish loading, then take a fresh tab snapshot."
    payload = {
        "code": code,
        "outcome": "unknown" if outcome_unknown else "not_executed",
        "next": next_step,
        "retryable": _default_retryable(code, outcome_unknown=outcome_unknown),
    }
    if code == "LEASE_EXPIRED":
        payload["retryable"] = True
    if http_status:
        payload.update(http_status=int(http_status[1]), outcome="blocked", retryable=False)
    if code in {"browser_human_verification_required", "browser_interactive_sign_in_required",
                "browser_client_certificate_required"} and not outcome_unknown:
        payload["outcome"] = "blocked"
    if code in {"browser_interactive_sign_in_required", "browser_client_certificate_required",
                "browser_real_tab_route"} and not outcome_unknown:
        payload["escalation_recommended"] = "real_chrome_tab"
    return f"{text}\nRecovery: {json.dumps(payload, separators=(',', ':'))}\n{instruction}"
