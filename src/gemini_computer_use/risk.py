"""Small, conservative classifiers for user-data deletion actions."""

import re
import unicodedata


_DELETE_VERB = re.compile(r"\b(delete|erase|destroy|discard|purge|shred|wipe)\b", re.IGNORECASE)
_REMOVE_DATA = re.compile(
    r"\bremove\s+(?:the\s+)?(?:file|files|folder|folders|source|project|record|records|document|documents|"
    r"message|messages|email|emails|account|contact|photo|image|data|history|cache|conversation|chat|"
    r"item|entry|row|version)\b|\bremove\s+from\s+(?:disk|computer|device|account)\b",
    re.IGNORECASE,
)
_CLEAR_DATA = re.compile(
    r"\b(clear|empty)\s+(?:the\s+)?(?:trash|recycle\s+bin|files?|folders?|data|history|records?|documents?)\b",
    re.IGNORECASE,
)
_DELETE_WORDS_ZH = (
    "删除", "移除文件", "移除项目", "移除记录", "移除文档", "移到回收站", "移至回收站",
    "清空回收站", "清空废纸篓", "清空垃圾桶", "清空文件", "清空数据", "清空历史",
    "永久清除", "永久删除", "彻底清除", "彻底删除", "擦除", "抹除", "销毁", "丢弃",
)
_TRASH_TARGETS_ZH = ("回收站", "废纸篓", "垃圾桶")
_TRASH_TARGETS_EN = re.compile(r"\b(recycle\s+bin|trash|trash\s+can)\b", re.IGNORECASE)
_TRASH_ACTIONS_EN = re.compile(
    r"\b(move|send|put|drag)\s+(?:to|into)\s+(?:the\s+)?(?:recycle\s+bin|trash(?:\s+can)?)\b",
    re.IGNORECASE,
)
_DELETE_CONTEXT_ZH = re.compile(
    r"(移除|清除|清空).{0,12}(文件|文件夹|源文件|项目|记录|文档|邮件|消息|账户|账号|联系人|照片|图片|数据|历史|缓存|对话|聊天|版本|内容)",
)
_DELETE_LABELS_ZH = {"移除", "清除", "清空"}
_ACTION_CONTROLS = {"Button", "SplitButton", "MenuItem", "Hyperlink", "CheckBox", "RadioButton"}
_SENSITIVE_WEB_ACTION = re.compile(
    r"\b(?:checkout|check out|pay now|place order|confirm payment|"
    r"change password|reset password|disable mfa|change mfa|disable two factor authentication|"
    r"grant access|authorize app|allow access|upload files?|upload documents?|choose files?)\b"
    r"|结账|立即支付|确认付款|提交订单|更改密码|重置密码|关闭双重验证|授权应用|授予访问权限|上传文件|选择文件"
)
_SEND_ACTION = re.compile(
    r"^(?:send|post|publish|reply|submit)(?:\b|$)|\b(?:send|post)\s*(?:button|message|email|mail)\b"
    r"|^(?:发送|傳送|传送|发布|发表|回复|寄出)"
)


def _normalized_text(*values: object) -> str:
    parts = [str(value) for value in values if value is not None]
    text = unicodedata.normalize("NFKC", " ".join(parts))
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    text = text.casefold()
    return re.sub(r"[_-]+", " ", text)


def is_high_risk_delete_action(*values: object) -> bool:
    """Return true for explicit delete/remove controls, including localized labels."""
    text = _normalized_text(*values)
    if not text:
        return False
    if any(word in text for word in _DELETE_WORDS_ZH):
        return True
    if any(_normalized_text(value).strip() in _DELETE_LABELS_ZH for value in values):
        return True
    return bool(
        _DELETE_VERB.search(text) or _REMOVE_DATA.search(text) or _CLEAR_DATA.search(text)
        or _TRASH_ACTIONS_EN.search(text) or _DELETE_CONTEXT_ZH.search(text)
    )


def is_trash_target(*values: object) -> bool:
    """Identify a recycle-bin or trash drop target for drag-and-drop operations."""
    text = _normalized_text(*values)
    return bool(text and (any(word in text for word in _TRASH_TARGETS_ZH) or _TRASH_TARGETS_EN.search(text)))


def is_sensitive_web_action(label: str) -> bool:
    """Identify explicitly named browser actions that require per-action confirmation."""
    return bool(_SENSITIVE_WEB_ACTION.search(_normalized_text(label)))


def requires_confirmation(*labels: object) -> bool:
    return is_high_risk_delete_action(*labels) or any(
        is_sensitive_web_action(str(label)) or _SEND_ACTION.search(_normalized_text(label).strip())
        for label in labels if label
    )


def delete_key_targets_user_data(window: dict, focused: dict | None, key: str) -> bool:
    """Treat Delete on a selected file or structured data item as a data deletion."""
    main_key = key.rsplit("+", 1)[-1].strip().casefold()
    if main_key != "delete" or not focused or focused.get("editable"):
        return False
    process = str(window.get("process", "")).casefold()
    if process == "explorer.exe":
        return True
    if process in {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe"}:
        return True
    return focused.get("control_type") in {"ListItem", "TreeItem", "DataItem", "Row", "Cell"}


def activation_key_targets_user_data(focused: dict, key: str) -> bool:
    """Recognize a keyboard activation of a named destructive control."""
    return (
        key.strip().casefold() in {"enter", "return", "space"}
        and focused.get("control_type") in _ACTION_CONTROLS
        and requires_confirmation(focused.get("name"), focused.get("automation_id"))
    )
