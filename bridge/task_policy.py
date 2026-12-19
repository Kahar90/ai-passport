import json
import ntpath
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

READ_TOOLS = ("list_apps", "list_windows", "get_window_state")
WRITE_TOOLS = (
    "launch_app",
    "click",
    "double_click",
    "right_click",
    "set_value",
    "type_text",
    "press_key",
    "hotkey",
    "scroll",
)
BRING_TO_FRONT = "bring_to_front"
MAX_DESCRIPTION_CHARS = 1500
MAX_TEXT_CHARS = 4000
MAX_PROGRAM_CHARS = 2000
MAX_LABEL_CHARS = 59
DUPLICATE_REASON = (
    "This exact action just ran. Call get_window_state to check the result "
    "before repeating it."
)
TARGET_TEXT_REASON = (
    "Say in target_text what is at x,y and what a click on it does, for example "
    "\"Send button\". Or click an element_token instead."
)
# In a narrow tab strip the selected tab's close button covers its middle.
SELECTED_TAB_REASON = "Not run: this tab is already selected. Clicking it could close it."
WINDOW_REASON = (
    "Not run: name the window. Pass pid and window_id from list_windows, or an element_token."
)
SHELL_REASON = "Launching shells and system tools is not allowed."
USERS_BROWSER_REASON = (
    "Not run: this browser window was open before the task, so its tabs and address bar are "
    "the user's. Open another page with launch_app urls: Passport opens it in a new tab."
)
USERS_BROWSER_TOKEN_REASON = (
    "Not run: in a browser window that was open before the task, act on an element_token "
    "inside the page from your latest get_window_state, so Passport can see it is part of the page."
)
BROWSER_OPEN_REASON = (
    "Not run: the user's browser is already open, and this would open another window. Open "
    "the page you need with launch_app urls: Passport opens it in a new tab. To show the "
    "browser, call bring_to_front on its window."
)
UNSEEN_TOKEN_REASON = (
    "Not run: that element_token is not in any get_window_state you read. Read the window again."
)
FRAME_TOOLS = ("click", "double_click", "right_click", "set_value", "type_text", "press_key", "hotkey")
# Shortcuts that open, close, switch, move or reload tabs, leave the page, or reach the address bar.
TAB_SHORTCUTS = frozenset(
    frozenset(keys.split("+"))
    for keys in (
        "ctrl+t ctrl+n ctrl+shift+n ctrl+shift+t ctrl+w ctrl+shift+w ctrl+f4 alt+f4 ctrl+l alt+d "
        "f6 ctrl+e ctrl+k ctrl+tab ctrl+shift+tab ctrl+pagedown ctrl+pageup ctrl+shift+pagedown "
        "ctrl+shift+pageup alt+home alt+left alt+right ctrl+u ctrl+h ctrl+j ctrl+o "
        "ctrl+shift+delete f5 ctrl+r ctrl+f5 ctrl+shift+r ctrl+shift+o ctrl+shift+a alt+f alt+e f10 "
        + " ".join(f"ctrl+{digit}" for digit in range(1, 10))
    ).split()
)
SYSTEM_SHORTCUT_REASON = "The Run and system menus are not allowed."
URL_REASON = "Only web links can be opened."
SHELL_STEMS = frozenset(
    {
        "cmd",
        "powershell",
        "pwsh",
        "wt",
        "windowsterminal",
        "regedit",
        "mmc",
        "taskmgr",
        "control",
        "msiexec",
        "windowspowershell",
        "commandprompt",
        "terminal",
        "wsl",
        "bash",
        "conhost",
        "wscript",
        "cscript",
        "mshta",
        "rundll32",
        "reg",
        "registryeditor",
        "taskmanager",
        "controlpanel",
        "gitbash",
        "gitcmd",
        "comspec",
        "pcalua",
        "forfiles",
        "schtasks",
        "regsvr32",
        "python",
        "pythonw",
        "py",
        "node",
        "perl",
        "ruby",
    }
)
SHELL_PREFIXES = ("powershell", "windowspowershell", "windowsterminal")
# name to launch, then the other names a model uses for it
BROWSERS: Dict[str, Tuple[str, ...]] = {
    "chrome": ("Google Chrome", "chrome", "googlechrome"),
    "edge": ("Microsoft Edge", "edge", "msedge", "microsoftedge"),
    "firefox": ("Firefox", "firefox", "mozillafirefox"),
    "brave": ("Brave", "brave", "bravebrowser"),
    "opera": ("Opera", "opera", "operabrowser"),
    "vivaldi": ("Vivaldi", "vivaldi"),
}
NEW_WINDOW = "--new-window"
PRIVATE_FLAGS = ("incognito", "inprivate", "private-window", "private")
PRIVATE_WINDOW = {"edge": "--inprivate", "firefox": "--private-window", "opera": "--private"}
RELAY_REASON = (
    "Do not reach a page through another site. If a notice or a block stops a page the goal "
    "needs, call ask_user so the user can clear it. Otherwise use a different source."
)
# Sites that fetch or keep a copy of another page
RELAY_HOSTS = (
    "r.jina.ai",
    "s.jina.ai",
    "web.archive.org",
    "archive.ph",
    "archive.today",
    "archive.is",
    "archive.li",
    "archive.md",
    "archive.vn",
    "archive.fo",
    "12ft.io",
    "freedium.cfd",
    "translate.goog",
    "webcache.googleusercontent.com",
)
_BROWSER_MAKER = r"(?:(?:my|a|an)\s+)?(?:new\s+)?(?:microsoft\s+|google\s+|mozilla\s+)?"
_BROWSER_END = r"(?=\s*(?:$|[,.;:!?])|\s+(?:browser|window|tab|please|instead|aja|saja)\b"
_NEGATED_RE = re.compile(
    r"\b(?:not|don['’]?t|never|without|avoid|jangan|tanpa)"
    r"(?:\s+(?:use|using|open|launch|start|switch|to|in|on|with|via|it|this|that|the|my|a|an|new|"
    r"microsoft|google|mozilla|pakai|buka|gunakan|di|lewat))*\s*$"
)
_DOCUMENT_RE = re.compile(
    r"\.(?:pdf|docx?|xlsx?|pptx?|txt|md|csv|rtf|png|jpe?g|gif|mp[34]|html?)[\"']?\s*$", re.IGNORECASE
)
GENERIC_BROWSER = frozenset({"browser", "webbrowser", "defaultbrowser"})
APP_KEYS = ("name", "path", "launch_path", "aumid", "bundle_id")
CONFIRM_WORDS = (
    "send",
    "delete",
    "remove",
    "discard",
    "buy",
    "purchase",
    "pay",
    "checkout",
    "order",
    "publish",
    "post",
    "submit",
    "share",
    "transfer",
    "uninstall",
    "format",
    "paper plane",
    "paper airplane",
    "kirim",
    "hapus",
    "beli",
    "bayar",
    "pesan",
    "unggah",
)
_CONFIRM_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(word) for word in CONFIRM_WORDS) + r")\b",
    re.IGNORECASE,
)
_LINE_RE = re.compile(r"^\s*-\s*\[(\d+)\]\s*(.*)$", re.ASCII)
_QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
_SELECTED_TAB_RE = re.compile(r'TabItem "(?:[^"\\]|\\.)*" \[.*\bselected=true\b')
_TAB_ITEM_RE = re.compile(r'TabItem "((?:[^"\\]|\\.)*)"\s*\[(.*?)\]')
_SNAPSHOT_RE = re.compile(r"snapshot_id=(\S+)")
_WINDOW_ID_RE = re.compile(r"\bwindow_id=(\d+)")
# Every row of a tree, numbered or not: its indent, its number, and the rest.
_TREE_LINE_RE = re.compile(r"^(\s*)-\s*(?:\[(\d+)\]\s*)?(.*)$", re.ASCII)
# A web page in a browser window. Pages of the browser's own, such as chrome://, are its frame.
_WEB_PAGE_RE = re.compile(r'^Document\b(?!.*\bvalue="(?:chrome|edge|about|brave|opera|vivaldi):)')
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*):")
_ASCII_DIGITS_RE = re.compile(r"^[0-9]+$")
_KEY_NAMES = {
    "ctrl": "Ctrl",
    "control": "Ctrl",
    "shift": "Shift",
    "alt": "Alt",
    "enter": "Enter",
    "return": "Enter",
    "esc": "Esc",
    "escape": "Esc",
    "tab": "Tab",
    "space": "Space",
    "spacebar": "Space",
    "backspace": "Backspace",
    "delete": "Delete",
    "del": "Delete",
    "insert": "Insert",
    "home": "Home",
    "end": "End",
    "pageup": "PageUp",
    "pagedown": "PageDown",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "win": "Win",
    "cmd": "Cmd",
}
_WIN_KEY_ALIASES = frozenset({"win", "windows", "meta", "super"})
_KEY_ALIASES = {"control": "ctrl", "return": "enter"}
_TARGET_TEXT_SCHEMA = {
    "type": "string",
    "description": "Visible text of the element at x,y. Required when clicking by x,y.",
}


@dataclass(frozen=True)
class Decision:
    kind: str
    arguments: dict
    reason: str
    label: str


_FORBID_SAVE_RE = re.compile(
    r"(?:\bdon['’]?t\s+save\b|\bdo\s+not\s+save\b|\bwithout\s+saving\b"
    r"|\bleave\b[^.]*\bunsaved\b|\bnever\s+save\b|\bjangan\s+simpan\b)",
    re.IGNORECASE,
)
_FORBID_MODIFY_RE = re.compile(
    r"(?:\bwithout\s+modifying\b|\bdon['’]?t\s+modify\b|\bdo\s+not\s+modify\b"
    r"|\bdon['’]?t\s+(?:open\s+or\s+)?edit\b|\bdo\s+not\s+(?:open\s+or\s+)?edit\b"
    r"|\bwithout\s+changing\b|\bread[\s-]?only\b)",
    re.IGNORECASE,
)
_FORBID_LAUNCH_RE = re.compile(
    r"(?:\bdon['’]?t\s+open\b|\bdo\s+not\s+open\b|\bwithout\s+opening\b)", re.IGNORECASE
)
_BROWSER_NAMES_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(name) for key in BROWSERS for name in (key, *BROWSERS[key])) + r")\b",
    re.IGNORECASE,
)
_EXPLICIT_SAVE_RE = re.compile(
    r"(?:\bsave\b|\bexport\b|\bsimpan\b)", re.IGNORECASE
)
_EXPLICIT_SAVE_NEGATED_RE = re.compile(
    r"\b(?:not|never|without|don['’]?t|do\s+not|jangan|tanpa)\b"
    r"(?:\s+\w+){0,3}?\s+(?:save|export|simpan)\b",
    re.IGNORECASE,
)
_FILENAME_RE = re.compile(
    r"\b[\w\-. ]+\.(?:pdf|docx?|xlsx?|pptx?|txt|md|csv|rtf|png|jpe?g|gif|mp[34]|html?)\b",
    re.IGNORECASE,
)
_SINGLE_BROWSER_TAB_RE = re.compile(
    r"(?:\bone\s+(?:working\s+)?browser\s+tab\b|\bsingle\s+browser\s+tab\b"
    r"|\bsame\s+tab\b|\breuse\s+one\s+tab\b)",
    re.IGNORECASE,
)
_WRITE_NOTE_RE = re.compile(
    r"\b(?:write|put|add|update|draft|change)\b[^.]*\b(?:note|document)\b",
    re.IGNORECASE,
)
_SAVE_LABEL_RE = re.compile(r"\bsave(?:\s+as)?\b", re.IGNORECASE)
_MUTATION_NAV_KEYS = frozenset(
    {"up", "down", "left", "right", "pageup", "pagedown", "home", "end", "escape", "esc"}
)
_MUTATION_READ_SHORTCUTS = frozenset(
    {
        frozenset({"ctrl", "c"}),
        frozenset({"ctrl", "a"}),
        frozenset({"ctrl", "insert"}),
        frozenset({"shift", "insert"}),
        frozenset({"ctrl", "shift", "c"}),
    }
)


@dataclass(frozen=True)
class GoalConstraints:
    forbid_save: bool = False
    forbid_modify: bool = False
    forbid_launch: bool = False
    explicit_save: bool = False
    single_browser_tab: bool = False


def _forbid_launch(text: str) -> bool:
    """A negated open that rules out launching anything, not just a named browser.

    "Don't open this in Edge" only rules out Edge (a browser choice), so it is not
    a launch ban. "Don't open Chrome" bans launching, because the browser is the
    thing being opened, not a target of the open.
    """
    for match in _FORBID_LAUNCH_RE.finditer(text):
        tail = text[match.end(): match.end() + 40]
        browser = _BROWSER_NAMES_RE.search(tail)
        if browser is not None:
            between = tail[: browser.start()].lower()
            if re.search(r"\b(?:in|on|with|via|to|into)\b", between):
                continue
        return True
    return False


def _explicit_save(text: str) -> bool:
    """A save or export the goal actually asks for, not one it rules out."""
    has_filename = _FILENAME_RE.search(text) is not None
    for match in _EXPLICIT_SAVE_RE.finditer(text):
        if _EXPLICIT_SAVE_NEGATED_RE.search(text[: match.end()]):
            continue
        return True
    return has_filename


def _parse_goal_constraints(goal: str) -> GoalConstraints:
    text = goal if isinstance(goal, str) else ""
    if not text.strip():
        return GoalConstraints()
    return GoalConstraints(
        forbid_save=bool(_FORBID_SAVE_RE.search(text)),
        forbid_modify=bool(_FORBID_MODIFY_RE.search(text)),
        forbid_launch=_forbid_launch(text),
        explicit_save=_explicit_save(text),
        single_browser_tab=bool(_SINGLE_BROWSER_TAB_RE.search(text)),
    )


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return text[:1]
    return text[: limit - 1] + "…"


def _with_quoted(
    prefix: str,
    suffix: str,
    inner: Optional[str],
    fallback: str,
) -> str:
    if not inner:
        return fallback
    available = MAX_LABEL_CHARS - len(prefix) - len(suffix)
    clipped = _clip(inner, available)
    if not clipped:
        return fallback
    return prefix + clipped + suffix


def _format_key(value: str) -> str:
    text = value.strip()
    if not text:
        return ""
    lower = text.lower()
    if lower in _KEY_NAMES:
        return _KEY_NAMES[lower]
    if len(text) == 1:
        return text.upper()
    if lower.startswith("f") and lower[1:].isdigit():
        return "F" + lower[1:]
    return text[0].upper() + text[1:]


def _normalize_key(token: str) -> str:
    lower = token.strip().lower()
    return _KEY_ALIASES.get(lower, lower)


def _key_tokens(keys: Any) -> Optional[List[str]]:
    if isinstance(keys, str):
        tokens = [part.strip() for part in re.split(r"[+,]", keys)]
    elif isinstance(keys, (list, tuple)):
        tokens = [part.strip() for part in keys if isinstance(part, str)]
    else:
        return None
    tokens = [token for token in tokens if token]
    if not tokens or len(tokens) > 12:
        return None
    return tokens


def _is_ctrl_enter(keys: Any) -> bool:
    tokens = _key_tokens(keys)
    if tokens is None or len(tokens) != 2:
        return False
    normalized = [_normalize_key(token) for token in tokens]
    return set(normalized) == {"ctrl", "enter"}


def _is_system_shortcut(keys: Any) -> bool:
    tokens = _key_tokens(keys)
    if tokens is None:
        return False
    normalized = [_normalize_key(token) for token in tokens]
    has_win = any(token in _WIN_KEY_ALIASES for token in normalized)
    has_target = any(token in ("r", "x") for token in normalized)
    return has_win and has_target


def _is_ctrl_enter_press(key: Any, modifiers: Any) -> bool:
    if not isinstance(key, str) or _normalize_key(key) != "enter":
        return False
    if isinstance(modifiers, str):
        raw = [part for part in re.split(r"[+,\s]+", modifiers) if part]
    elif isinstance(modifiers, (list, tuple)):
        raw = [part for part in modifiers if isinstance(part, str)]
    else:
        return False
    return any(_normalize_key(part) == "ctrl" for part in raw if part.strip())


def _canonical(arguments: Dict[str, Any]) -> str:
    try:
        return json.dumps(
            arguments,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
    except (TypeError, ValueError):
        return repr(arguments)


def _app_stem(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    base = ntpath.basename(value.strip().strip("\"'")).lower().rstrip(". ")
    return re.sub(r"[\W_]+", "", re.sub(r"\.(?:exe|lnk|com)$", "", base))


def _program(value: Any) -> str:
    """The program of a command line, without its arguments."""
    if not isinstance(value, str):
        return ""
    text = value.strip()[:MAX_PROGRAM_CHARS]
    match = re.match(
        r'"([^"]+)"|(.*?\.(?:exe|com))(?![\w.])|(.*?)(?=\s+(?:--?|/)\w|$)', text, re.IGNORECASE
    )
    return next((part for part in match.groups() if part), text) if match else text


def _is_shell_tool(value: Any) -> bool:
    """Whether an app name, a path or a whole command line starts a shell."""
    if not isinstance(value, str):
        return False
    if len(value) > MAX_PROGRAM_CHARS:
        return True
    if _is_safe_web_url(value):
        return False
    parts = re.findall(r"[^\s\"'=]+\.(?:exe|com)\b", value, re.IGNORECASE)
    program = _program(value)
    document = _DOCUMENT_RE.search(value) is not None
    if program != value.strip() or not document:
        parts.append(program)
    if not document:
        parts += [value, *(word for word in value.split()[:1] if not re.search(r"[\\/]", word))]
    stems = {_app_stem(part) for part in parts}
    return bool(stems & SHELL_STEMS) or any(stem.startswith(SHELL_PREFIXES) for stem in stems)


def _browser_key(stem: str) -> Optional[str]:
    stem = re.sub(r"(?:beta|dev|canary|nightly|stable|gx|portable|proxy|\d+)$", "", stem)
    return next((key for key, names in BROWSERS.items() if stem in names), None)


def _is_private_flag(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lstrip("-/").lower() in PRIVATE_FLAGS


def _as_list(value: Any) -> List[Any]:
    return list(value) if isinstance(value, (list, tuple)) else [value]


@dataclass(frozen=True)
class Browser:
    key: str
    path: Optional[str] = None


def _installed_browser(key: str) -> Browser:
    try:
        import winreg
    except ImportError:
        return Browser(key)
    programs = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
    program = "msedge" if key == "edge" else key
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            return Browser(key, winreg.QueryValue(root, rf"{programs}\{program}.exe") or None)
        except OSError:
            continue
    return Browser(key)


def default_browser() -> Optional[Browser]:
    """The browser Windows opens links with."""
    try:
        import winreg

        links = r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, links) as handle:
            prog_id = str(winreg.QueryValueEx(handle, "ProgId")[0]).lower()
    except (ImportError, OSError):
        return None
    key = next((name for name in BROWSERS if name in prog_id), None)
    return _installed_browser(key) if key else None


def _goal_names(goal: str, key: str) -> bool:
    """Whether the goal names this browser, other than to rule it out."""
    return any(
        not _NEGATED_RE.search(goal[: match.start()]) for match in re.finditer(rf"\b{key}\b", goal)
    )


def _asked_browser(goal: str) -> Optional[str]:
    """The browser the goal asks for. "Edge computing" is not a browser."""
    asked = []
    for key in BROWSERS:
        for verbs, end in (
            (r"open|launch|start|use|using|switch\s+to|buka|pakai|gunakan", r"|\s+(?:and|then|to|for|this|dan|lalu|untuk)\b)"),
            (r"in|on|with|via|di|lewat", r"|\s+the\b)"),
        ):
            pattern = (
                rf"\b(?:{verbs})\s+(?:{_BROWSER_MAKER}{key}\b{_BROWSER_END}{end}"
                rf"|the\s+{_BROWSER_MAKER}{key}\s+(?:browser|window|tab)\b)"
            )
            asked += [
                (match.start(), key)
                for match in re.finditer(pattern, goal)
                if not _NEGATED_RE.search(goal[: match.start()])
            ]
    return min(asked)[1] if asked else None


def named_browsers(goal: str) -> List[Browser]:
    """The installed browsers that the goal names."""
    named = [_installed_browser(key) for key in BROWSERS if _goal_names(goal.lower(), key)]
    return [browser for browser in named if browser.path]


def _is_safe_web_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or re.search(r"[\s\"'\x00-\x1f]", text):
        return False
    match = _SCHEME_RE.match(text)
    if match is None:
        return False
    return match.group(1).lower() in ("http", "https")


def _is_relayed_url(value: Any) -> bool:
    """Another site asked for a copy of a page, which goes around a company notice."""
    if not isinstance(value, str):
        return False
    text = value.strip().lower().removeprefix("view-source:")
    if not text or len(text) > MAX_TEXT_CHARS or re.search(r"\s", text):
        return False
    try:
        url = urlsplit(text if re.match(r"https?://", text) else "https://" + text)
        host = (url.hostname or "").rstrip(".")
    except ValueError:
        return False
    if any(host == relay or host.endswith("." + relay) for relay in RELAY_HOSTS):
        return True
    if host == "translate.google.com" and url.path.startswith("/translate"):
        return True
    return "." in host and re.search(r"/https?(?::|%3a)/?", url.path) is not None


def _confirm_title(name: str, element_label: Optional[str]) -> str:
    if name == "double_click":
        return _with_quoted(
            "Double-click “",
            "”?",
            element_label,
            "Double-click?",
        )
    return _with_quoted("Click “", "”?", element_label, "Click?")


STRIPPED_ARGUMENTS: Dict[str, Tuple[str, ...]] = {
    "get_window_state": ("since", "screenshot_out_file", "tree_format", "query"),
    **{name: ("scope", "target") for name in WRITE_TOOLS},
}


def _names_window(args: Dict[str, Any]) -> bool:
    """Without a window the driver acts on whatever is in front, the user's own work included."""
    token = args.get("element_token")
    if isinstance(token, str) and token.strip():
        return True
    return all(
        isinstance(args.get(key), int) and not isinstance(args.get(key), bool) and args[key] > 0
        for key in ("pid", "window_id")
    )


def _without_properties(schema: Dict[str, Any], names: Tuple[str, ...]) -> Dict[str, Any]:
    trimmed = dict(schema)
    properties = schema.get("properties")
    if isinstance(properties, dict):
        trimmed["properties"] = {
            key: value for key, value in properties.items() if key not in names
        }
    required = schema.get("required")
    if isinstance(required, list):
        trimmed["required"] = [key for key in required if key not in names]
    return trimmed


def _with_target_text(schema: Any) -> Any:
    if not isinstance(schema, dict):
        return schema
    updated = dict(schema)
    raw_properties = schema.get("properties")
    properties = dict(raw_properties) if isinstance(raw_properties, dict) else {}
    properties["target_text"] = dict(_TARGET_TEXT_SCHEMA)
    updated["properties"] = properties
    required = schema.get("required")
    if isinstance(required, list):
        updated["required"] = [key for key in required if key != "target_text"]
    return updated


class TaskPolicy:
    def __init__(
        self,
        background: bool,
        goal: str = "",
        browser: Optional[Browser] = None,
        named: Sequence[Browser] = (),
        users_browsers: frozenset = frozenset(),
    ) -> None:
        self.background = bool(background)
        self._users_browsers = set(users_browsers)
        self._goal = goal.lower()
        self._constraints = _parse_goal_constraints(goal if isinstance(goal, str) else "")
        self._browser = browser
        self._named = {each.key: each for each in named}
        self._asked = self._named.get(_asked_browser(self._goal) or "")
        self._windows: Set[Any] = set()
        self._private: Set[Any] = set()
        allowed = set(READ_TOOLS) | set(WRITE_TOOLS)
        if not self.background:
            allowed.add(BRING_TO_FRONT)
        self._allowed = frozenset(allowed)
        self._recent_writes: set[Tuple[str, str]] = set()
        self._trees: Dict[str, str] = {}
        self._user_tabs: Dict[int, Set[str]] = {}
        self._task_tabs: Dict[int, List[str]] = {}
        self._task_tab_opened: Set[int] = set()
        self._latest_trees: Dict[int, str] = {}

    def observe(self, tree_text: Any) -> None:
        if not isinstance(tree_text, str):
            return
        match = _SNAPSHOT_RE.search(tree_text)
        key = match.group(1) if match is not None else ""
        self._trees[key] = tree_text
        window = self._tree_window(tree_text)
        if window is not None and window in self._users_browsers:
            self._latest_trees[window] = tree_text
            self._snapshot_user_tabs(window, tree_text)

    def _tree_window(self, tree_text: str) -> Optional[int]:
        match = _WINDOW_ID_RE.search(tree_text)
        return int(match.group(1)) if match else None

    def _tab_items(self, tree_text: str) -> List[Tuple[str, bool]]:
        tabs: List[Tuple[str, bool]] = []
        for match in _TAB_ITEM_RE.finditer(tree_text):
            title = match.group(1).strip()
            selected = re.search(r"\bselected=true\b", match.group(2)) is not None
            tabs.append((title, selected))
        return tabs

    def _snapshot_user_tabs(self, window: int, tree_text: str) -> None:
        if window in self._user_tabs or window in self._task_tab_opened:
            return
        self._user_tabs[window] = {
            title for title, _ in self._tab_items(tree_text) if title
        }

    def note_task_tab(self, window_id: int, title: str = "") -> None:
        if not isinstance(window_id, int) or isinstance(window_id, bool):
            return
        self._task_tab_opened.add(window_id)
        if isinstance(title, str) and title.strip():
            self._task_tabs.setdefault(window_id, []).append(title.strip())

    def _tab_title_matches(self, title: str, known: str) -> bool:
        if title == known:
            return True
        stripped = re.sub(r"\s*[-|]\s*(?:Google Chrome|Microsoft Edge|Firefox|Brave|Opera|Vivaldi)\s*$", "", title, flags=re.IGNORECASE)
        known_stripped = re.sub(r"\s*[-|]\s*(?:Google Chrome|Microsoft Edge|Firefox|Brave|Opera|Vivaldi)\s*$", "", known, flags=re.IGNORECASE)
        if stripped == known_stripped:
            return True
        if len(known) >= 3 and (title.startswith(known) or stripped.startswith(known_stripped)):
            return True
        return False

    def _selected_tab(self, window: int) -> Optional[str]:
        tree = self._latest_trees.get(window)
        if tree is None:
            return None
        for title, selected in self._tab_items(tree):
            if selected:
                return title
        return None

    def _selected_tab_is_task_owned(self, window: int) -> bool:
        if window not in self._task_tab_opened:
            return False
        selected = self._selected_tab(window)
        if selected is None:
            return False
        noted = self._task_tabs.get(window, [])
        if noted and any(self._tab_title_matches(selected, known) for known in noted):
            return True
        # Without a pre-task snapshot we cannot tell a task tab from a user tab by
        # title alone, so fail closed and treat the tab as the user's.
        if window not in self._user_tabs:
            return False
        pre_existing = self._user_tabs.get(window, set())
        if any(self._tab_title_matches(selected, known) for known in pre_existing):
            return False
        return selected not in pre_existing

    def _element_rows(self, element_token: Any) -> Optional[Tuple[List[Tuple[int, str]], int]]:
        """The rows of the tree the token is from, as (indent, text), and the token's place in them."""
        if not isinstance(element_token, str):
            return None
        token = element_token.strip()
        if ":" not in token:
            return None
        prefix, index_text = token.rsplit(":", 1)
        index_text = index_text.strip()
        if _ASCII_DIGITS_RE.match(index_text) is None:
            return None
        target = int(index_text)
        has_snapshots = any(key for key in self._trees if key != "")
        if prefix == "" and has_snapshots:
            return None
        tree = self._trees.get(prefix)
        if tree is None and not has_snapshots:
            tree = self._trees.get("")
        if tree is None:
            return None
        rows: List[Tuple[int, str]] = []
        at = None
        for line in tree.splitlines():
            match = _TREE_LINE_RE.match(line)
            if match is None:
                continue
            if match.group(2) is not None and int(match.group(2)) == target and at is None:
                at = len(rows)
            rows.append((len(match.group(1)), match.group(3)))
        return (rows, at) if at is not None else None

    def _element_row(self, element_token: Any) -> Optional[str]:
        found = self._element_rows(element_token)
        return found[0][found[1]][1] if found is not None else None

    def _element_label(self, element_token: Any) -> Optional[str]:
        quoted = _QUOTED_RE.search(self._element_row(element_token) or "")
        return (quoted.group(1).strip() or None) if quoted is not None else None

    def release(self, window: int) -> None:
        """Windows reused this id for a window the task opened, which is no longer the user's."""
        self._users_browsers.discard(window)

    def _in_a_page(self, element_token: Any) -> bool:
        """The element sits inside a web page, below its Document, not in the browser's frame."""
        found = self._element_rows(element_token)
        if found is None:
            return False
        rows, at = found
        indent = rows[at][0]
        for row_indent, text in reversed(rows[:at]):
            if row_indent < indent:
                if _WEB_PAGE_RE.match(text):
                    return True
                indent = row_indent
        return False

    def _action_window(self, args: Dict[str, Any]) -> Optional[int]:
        window = args.get("window_id")
        if isinstance(window, int) and not isinstance(window, bool):
            return window
        token = args.get("element_token")
        if not isinstance(token, str) or ":" not in token:
            return None
        match = _WINDOW_ID_RE.search(self._trees.get(token.rsplit(":", 1)[0].strip(), ""))
        return int(match.group(1)) if match else None

    def action_window(self, args: Dict[str, Any]) -> Optional[int]:
        if not isinstance(args, dict):
            return None
        return self._action_window(args)

    def _shortcut_tokens(self, name: str, args: Dict[str, Any]) -> Optional[frozenset]:
        if name == "hotkey":
            tokens = _key_tokens(args.get("keys"))
        else:
            modifiers = args.get("modifiers")
            raw = [args.get("key"), *(modifiers if isinstance(modifiers, (list, tuple)) else [modifiers])]
            tokens = [part for key in raw if isinstance(key, str) for part in re.split(r"[+,\s]+", key) if part]
        if tokens is None:
            return None
        return frozenset(_normalize_key(part) for part in tokens if part)

    def _is_in_tab_navigation(self, name: str, args: Dict[str, Any]) -> bool:
        tokens = self._shortcut_tokens(name, args)
        if tokens is None:
            return False
        return tokens in (
            frozenset({"ctrl", "l"}),
            frozenset({"alt", "d"}),
            frozenset({"alt", "left"}),
            frozenset({"alt", "right"}),
            frozenset({"f5"}),
            frozenset({"ctrl", "r"}),
            frozenset({"ctrl", "shift", "r"}),
        )

    def _is_in_tab_frame_control(self, name: str, args: Dict[str, Any], token: Any) -> bool:
        if name in ("click", "double_click"):
            label = self._element_label(token)
            if label is None:
                label = self._target_text(args)
            if not label:
                return False
            return label.strip() in ("Back", "Forward", "Reload")
        if name in ("click", "set_value", "type_text"):
            label = self._element_label(token)
            if label is None:
                return False
            return label.strip() in ("Address and search bar", "Address bar", "Address")
        return False

    def _is_protected_frame_target(self, name: str, args: Dict[str, Any], token: Any) -> bool:
        """Tab strip controls and the window Close button stay the user's even in a task tab."""
        if name not in ("click", "double_click"):
            return False
        row = self._element_row(token) or ""
        if _TAB_ITEM_RE.search(row):
            return True
        label = self._element_label(token)
        if label is None:
            label = self._target_text(args)
        if not label:
            return False
        return label.strip() in ("New tab", "Close")

    def _is_save_action(self, name: str, args: Dict[str, Any]) -> bool:
        if name == "hotkey":
            tokens = _key_tokens(args.get("keys"))
            if tokens is None:
                return False
            normalized = frozenset(_normalize_key(token) for token in tokens)
            return normalized in (frozenset({"ctrl", "s"}), frozenset({"ctrl", "shift", "s"}))
        if name == "press_key":
            key = args.get("key")
            if not isinstance(key, str):
                return False
            normalized = _normalize_key(key)
            if normalized == "f12":
                return True
            if normalized == "s":
                modifiers = args.get("modifiers")
                if isinstance(modifiers, str):
                    raw = [part for part in re.split(r"[+,\s]+", modifiers) if part]
                elif isinstance(modifiers, (list, tuple)):
                    raw = [part for part in modifiers if isinstance(part, str)]
                else:
                    raw = []
                return any(_normalize_key(part) == "ctrl" for part in raw if part.strip())
            return False
        if name in ("click", "double_click"):
            label = self._element_label(args.get("element_token"))
            if label is None:
                label = self._target_text(args)
            if not label:
                return False
            return _SAVE_LABEL_RE.search(label) is not None
        return False

    def _is_mutation(self, name: str, args: Dict[str, Any]) -> bool:
        if name in ("type_text", "set_value"):
            return True
        if name == "press_key":
            key = args.get("key")
            if not isinstance(key, str):
                return False
            return _normalize_key(key) not in _MUTATION_NAV_KEYS
        if name == "hotkey":
            tokens = _key_tokens(args.get("keys"))
            if tokens is None:
                return True
            normalized = frozenset(_normalize_key(token) for token in tokens)
            return normalized not in _MUTATION_READ_SHORTCUTS
        return False

    def _browser_shortcut(self, name: str, args: Dict[str, Any]) -> bool:
        if name == "hotkey":
            keys: List[Any] = list(_key_tokens(args.get("keys")) or [])
        else:
            modifiers = args.get("modifiers")
            keys = [args.get("key"), *(modifiers if isinstance(modifiers, (list, tuple)) else [modifiers])]
        # "Ctrl+T" can come as one key.
        parts = [part for key in keys if isinstance(key, str) for part in re.split(r"[+,\s]+", key)]
        return frozenset(_normalize_key(part) for part in parts if part) in TAB_SHORTCUTS

    def _target_text(self, args: Dict[str, Any]) -> Optional[str]:
        raw = args.get("target_text")
        if not isinstance(raw, str):
            return None
        stripped = raw.strip()
        if not stripped:
            return None
        return stripped

    def tool_defs(self, raw_tools: Any) -> list:
        if not isinstance(raw_tools, (list, tuple)):
            return []
        selected: Dict[str, Dict[str, Any]] = {}
        for tool in raw_tools:
            if not isinstance(tool, dict):
                continue
            name = tool.get("name")
            if not isinstance(name, str) or name not in self._allowed:
                continue
            if name in selected:
                continue
            description = tool.get("description", "")
            if not isinstance(description, str):
                description = ""
            parameters = tool.get("inputSchema", {})
            stripped = STRIPPED_ARGUMENTS.get(name, ())
            if isinstance(parameters, dict) and any(
                key in stripped for key in parameters.get("properties") or ()
            ):
                parameters = _without_properties(parameters, stripped)
            if name in ("click", "double_click"):
                parameters = _with_target_text(parameters)
            selected[name] = {
                "type": "function",
                "function": {
                    "name": name,
                    "description": description[:MAX_DESCRIPTION_CHARS],
                    "parameters": parameters,
                },
            }
        return [selected[name] for name in sorted(selected)]

    def _normalize_write_arguments(
        self,
        name: str,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        if self.background and name in WRITE_TOOLS and name != "launch_app":
            arguments["delivery_mode"] = "background"
        return arguments

    def _users_browser(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Browse in the user's own browser. Pages open as new tabs; a private or an
        empty browser gets a window of the task's own.

        A browser the goal names takes its place. Windows sends links opened by
        name to the default browser, so that one gets them by path.
        """
        extra = _as_list(args.get("additional_arguments") or [])
        stems = set()
        for key in APP_KEYS:
            program = _program(args.get(key))
            # D:\Music\Opera is a folder
            folder = "path" in key and re.search(r"[\\/]", program) and not extra
            if not folder or program.lower().endswith((".exe", ".lnk")):
                stems.add(_app_stem(program))
        stems.discard("")
        if not stems and any(args.get(key) for key in APP_KEYS):
            return args
        picked = next(filter(None, map(_browser_key, stems)), None)
        if stems and picked is None and not stems & GENERIC_BROWSER:
            return args
        wanted = picked is not None and _goal_names(self._goal, picked)
        if wanted and picked in self._named:
            browser = self._named[picked]
        elif self._asked and not wanted:
            browser = self._asked
        elif picked and (wanted or self._browser is None):
            browser = Browser(picked)
        elif self._browser is None:
            return args
        else:
            browser = self._browser
        urls = [
            url
            for key in ("urls", "additional_arguments")
            for url in _as_list(args.get(key))
            if _is_safe_web_url(url)
        ]
        joins_private = browser.path in self._private
        private = joins_private or any(map(_is_private_flag, extra))
        opened = {"name": BROWSERS[browser.key][0]}
        if urls and browser.path in self._windows and not private:
            if browser == self._browser:
                return {"urls": urls}
            return {**opened, "path": browser.path, "additional_arguments": urls}
        flags = [PRIVATE_WINDOW.get(browser.key, "--incognito")] if private else []
        if not urls or private and not joins_private:
            flags.append(NEW_WINDOW)
        # By name, urls would go to the default browser's open window: pass them as arguments.
        if browser.path is None and not urls:
            return opened
        where = {"path": browser.path} if browser.path else {}
        return {**opened, **where, "additional_arguments": [*flags, *urls]}

    def check(self, name: str, arguments: Any) -> Decision:
        if not isinstance(arguments, dict):
            args: Dict[str, Any] = {}
            label = self.label(name if isinstance(name, str) else "", args)
            return Decision(
                kind="deny",
                arguments=args,
                reason="Arguments must be a JSON object.",
                label=label,
            )
        stripped = STRIPPED_ARGUMENTS.get(name, ()) if isinstance(name, str) else ()
        args = {
            key: value
            for key, value in arguments.items()
            if key not in stripped
        }
        if not isinstance(name, str) or name not in self._allowed:
            label = self.label(name if isinstance(name, str) else "", args)
            return Decision(
                kind="deny",
                arguments=args,
                reason="This tool is not available.",
                label=label,
            )
        target_text = self._target_text(args)
        label = self.label(name, args)
        if self._constraints.forbid_launch and name == "launch_app":
            return Decision(
                kind="deny",
                arguments=args,
                reason="Not run: the goal says not to open anything.",
                label=label,
            )
        if self._constraints.forbid_modify and self._is_mutation(name, args):
            return Decision(
                kind="deny",
                arguments=args,
                reason="Not run: the goal says to read only, without changing anything.",
                label=label,
            )
        if self._constraints.forbid_save and self._is_save_action(name, args):
            return Decision(
                kind="deny",
                arguments=args,
                reason="Not run: the goal says not to save.",
                label=label,
            )
        if (
            self._constraints.forbid_save is False
            and self._constraints.explicit_save is False
            and self._goal.strip()
            and _WRITE_NOTE_RE.search(self._goal)
            and self._is_save_action(name, args)
        ):
            return Decision(
                kind="confirm",
                arguments=args,
                reason="This action may save the note. Confirm first.",
                label=label,
            )
        if self.background:
            mode = args.get("delivery_mode")
            if isinstance(mode, str) and mode.lower() == "foreground":
                return Decision(
                    kind="deny",
                    arguments=args,
                    reason=(
                        "Stop and tell the user this step needs the foreground."
                    ),
                    label=label,
                )
            args = self._normalize_write_arguments(name, args)
        if name in ("click", "double_click"):
            args.pop("target_text", None)
        if name == "launch_app":
            for value in (
                *(args.get(key) for key in APP_KEYS),
                *_as_list(args.get("additional_arguments")),
            ):
                if _is_shell_tool(value):
                    return Decision(
                        kind="deny",
                        arguments=args,
                        reason=SHELL_REASON,
                        label=label,
                    )
            aumid = args.get("aumid")
            if isinstance(aumid, str):
                lower = aumid.lower()
                if "windowsterminal" in lower or "powershell" in lower:
                    return Decision(
                        kind="deny",
                        arguments=args,
                        reason=SHELL_REASON,
                        label=label,
                    )
            urls = args.get("urls")
            if isinstance(urls, str):
                url_entries: List[Any] = [urls]
            elif isinstance(urls, (list, tuple)):
                url_entries = list(urls)
            elif urls is None:
                url_entries = []
            else:
                return Decision(
                    kind="deny",
                    arguments=args,
                    reason=URL_REASON,
                    label=label,
                )
            for entry in url_entries:
                if not _is_safe_web_url(entry):
                    return Decision(
                        kind="deny",
                        arguments=args,
                        reason=URL_REASON,
                        label=label,
                    )
            if any(
                _is_relayed_url(value)
                for key in ("urls", "additional_arguments")
                for value in _as_list(args.get(key))
            ):
                return Decision(kind="deny", arguments=args, reason=RELAY_REASON, label=label)
            args = self._users_browser(args)
            args.pop("delivery_mode", None)
            extra = _as_list(args.get("additional_arguments"))
            if (
                self._users_browsers
                and NEW_WINDOW in extra
                and not any(map(_is_private_flag, extra))
            ):
                # The user wants tabs in the browser they have open, not a window per task.
                return Decision(kind="deny", arguments=args, reason=BROWSER_OPEN_REASON, label=label)
            if (
                self._constraints.single_browser_tab
                and any(
                    _is_safe_web_url(url)
                    for key in ("urls", "additional_arguments")
                    for url in _as_list(args.get(key))
                )
                and any(
                    window in self._task_tab_opened
                    for window in self._users_browsers
                )
            ):
                return Decision(
                    kind="deny",
                    arguments=args,
                    reason=(
                        "Not run: the goal asks for one browser tab and a task tab is already "
                        "open. Reuse it: press Ctrl+L or set_value on the address bar to go to "
                        "the next page."
                    ),
                    label=label,
                )
        if name in ("type_text", "set_value"):
            for key in ("text", "value"):
                value = args.get(key)
                if _is_relayed_url(value):
                    return Decision(kind="deny", arguments=args, reason=RELAY_REASON, label=label)
                if isinstance(value, str) and len(value) > MAX_TEXT_CHARS:
                    return Decision(
                        kind="deny",
                        arguments=args,
                        reason=(
                            "Text is too long. Keep it to 4000 characters or "
                            "fewer."
                        ),
                        label=label,
                    )
        if name == "hotkey" and _is_system_shortcut(args.get("keys")):
            return Decision(
                kind="deny",
                arguments=args,
                reason=SYSTEM_SHORTCUT_REASON,
                label=label,
            )
        if name in WRITE_TOOLS and name != "launch_app" and not _names_window(args):
            return Decision(kind="deny", arguments=args, reason=WINDOW_REASON, label=label)
        token = args.get("element_token")
        if self._users_browsers and name in FRAME_TOOLS and token is not None and self._element_row(token) is None:
            return Decision(kind="deny", arguments=args, reason=UNSEEN_TOKEN_REASON, label=label)
        if name in FRAME_TOOLS and self._action_window(args) in self._users_browsers:
            window = self._action_window(args)
            task_owned = self._selected_tab_is_task_owned(window)
            if name in ("hotkey", "press_key"):
                if self._browser_shortcut(name, args):
                    if task_owned and self._is_in_tab_navigation(name, args):
                        pass
                    else:
                        return Decision(kind="deny", arguments=args, reason=USERS_BROWSER_REASON, label=label)
            elif task_owned and self._is_in_tab_frame_control(name, args, token):
                pass
            elif task_owned and self._is_protected_frame_target(name, args, token):
                return Decision(kind="deny", arguments=args, reason=USERS_BROWSER_REASON, label=label)
            elif name == "right_click" or self._element_row(token) is not None and not self._in_a_page(token):
                return Decision(kind="deny", arguments=args, reason=USERS_BROWSER_REASON, label=label)
            elif token is None:
                return Decision(
                    kind="deny", arguments=args, reason=USERS_BROWSER_TOKEN_REASON, label=label
                )
        if name in WRITE_TOOLS:
            key = (name, _canonical(args))
            if key in self._recent_writes:
                return Decision(
                    kind="deny",
                    arguments=args,
                    reason=DUPLICATE_REASON,
                    label=label,
                )
        if name in ("click", "double_click"):
            if "element_token" in args and args.get("element_token") is not None:
                row = self._element_row(args.get("element_token")) or ""
                if _SELECTED_TAB_RE.match(row):
                    return Decision(kind="deny", arguments=args, reason=SELECTED_TAB_REASON, label=label)
                element_label = self._element_label(args.get("element_token"))
                if element_label is None:
                    return Decision(
                        kind="confirm",
                        arguments=args,
                        reason="This action may send or change something. Confirm first.",
                        label=_confirm_title(name, None),
                    )
                if _CONFIRM_RE.search(element_label):
                    return Decision(
                        kind="confirm",
                        arguments=args,
                        reason="This action may send or change something. Confirm first.",
                        label=_confirm_title(name, element_label),
                    )
            else:
                if not target_text:
                    return Decision(
                        kind="deny",
                        arguments=args,
                        reason=TARGET_TEXT_REASON,
                        label=label,
                    )
                if _CONFIRM_RE.search(target_text):
                    return Decision(
                        kind="confirm",
                        arguments=args,
                        reason="This action may send or change something. Confirm first.",
                        label=_confirm_title(name, target_text),
                    )
        if name == "hotkey" and _is_ctrl_enter(args.get("keys")):
            return Decision(
                kind="confirm",
                arguments=args,
                reason="This shortcut may submit or send. Confirm first.",
                label="Press Ctrl+Enter?",
            )
        if name == "press_key" and _is_ctrl_enter_press(
            args.get("key"), args.get("modifiers")
        ):
            return Decision(
                kind="confirm",
                arguments=args,
                reason="This shortcut may submit or send. Confirm first.",
                label="Press Ctrl+Enter?",
            )
        return Decision(
            kind="allow",
            arguments=args,
            reason="Allowed.",
            label=label,
        )

    def record(self, name: str, arguments: Any) -> None:
        if name == "get_window_state":
            self._recent_writes.clear()
            return
        if not isinstance(name, str) or name not in WRITE_TOOLS:
            return
        if not isinstance(arguments, dict):
            args: Dict[str, Any] = {}
        else:
            args = dict(arguments)
        if name in ("click", "double_click"):
            args.pop("target_text", None)
        if name == "launch_app" and NEW_WINDOW in _as_list(args.get("additional_arguments")):
            private = any(map(_is_private_flag, _as_list(args["additional_arguments"])))
            (self._private if private else self._windows).add(str(args.get("path")))
        if name == "launch_app":
            self._record_task_tab_launch(args)
        args = self._normalize_write_arguments(name, args)
        self._recent_writes.add((name, _canonical(args)))

    def _launch_targets_users_browser(self, args: Dict[str, Any]) -> bool:
        """Whether a url launch lands in the user's open browser rather than another program."""
        path = args.get("path")
        if isinstance(path, str) and path.strip():
            if self._browser is not None and self._browser.path:
                return path.strip().lower() == self._browser.path.strip().lower()
            return False
        name = args.get("name")
        if isinstance(name, str) and name.strip():
            picked = _browser_key(_app_stem(name))
            if picked is None:
                return False
            return self._browser is not None and picked == self._browser.key
        # The pure url-join form opens a tab in the browser already in front.
        return True

    def _record_task_tab_launch(self, args: Dict[str, Any]) -> None:
        urls = [url for key in ("urls", "additional_arguments") for url in _as_list(args.get(key)) if _is_safe_web_url(url)]
        if not urls:
            return
        extra = _as_list(args.get("additional_arguments"))
        if NEW_WINDOW in extra or any(map(_is_private_flag, extra)):
            return
        if not self._launch_targets_users_browser(args):
            return
        # With more than one candidate window we cannot tell which one got the tab,
        # so fail closed and mark none.
        if len(self._users_browsers) == 1:
            self._task_tab_opened.add(next(iter(self._users_browsers)))

    def label(self, name: str, arguments: Any) -> str:
        args = arguments if isinstance(arguments, dict) else {}
        if name == "launch_app":
            args = self._users_browser(args)
            raw_name = args.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                raw_name = ""
                for key in ("launch_path", "path"):
                    candidate = args.get(key)
                    if isinstance(candidate, str) and candidate.strip():
                        raw_name = ntpath.basename(candidate.strip())
                        break
            if raw_name.strip():
                clipped = _clip(raw_name, MAX_LABEL_CHARS - len("Opening "))
                return "Opening " + clipped
            return "Opening a page" if args.get("urls") else "Opening an app"
        if name == "get_window_state":
            return "Looking at the window"
        if name in ("list_windows", "list_apps"):
            return "Finding the window"
        if name in ("click", "double_click", "right_click"):
            if "element_token" in args and args.get("element_token") is not None:
                element_label = self._element_label(args.get("element_token"))
            else:
                element_label = self._target_text(args)
            if name == "click":
                return _with_quoted(
                    "Clicking “",
                    "”",
                    element_label,
                    "Clicking",
                )
            if name == "double_click":
                return _with_quoted(
                    "Double-clicking “",
                    "”",
                    element_label,
                    "Double-clicking",
                )
            return _with_quoted(
                "Right-clicking “",
                "”",
                element_label,
                "Right-clicking",
            )
        if name == "set_value":
            element_label = self._element_label(args.get("element_token"))
            return _with_quoted(
                "Filling in “",
                "”",
                element_label,
                "Filling in",
            )
        if name == "type_text":
            return "Typing"
        if name == "press_key":
            raw_key = args.get("key")
            if isinstance(raw_key, str) and raw_key.strip():
                formatted = _format_key(raw_key)
                if formatted:
                    return _clip("Pressing " + formatted, MAX_LABEL_CHARS)
            return "Pressing a key"
        if name == "hotkey":
            tokens = _key_tokens(args.get("keys"))
            if tokens:
                formatted = "+".join(_format_key(token) for token in tokens)
                if formatted.strip("+"):
                    return _clip("Pressing " + formatted, MAX_LABEL_CHARS)
            return "Pressing a shortcut"
        if name == "scroll":
            return "Scrolling"
        if name == BRING_TO_FRONT:
            return "Bringing the window forward"
        if isinstance(name, str) and name.strip():
            return _clip(name, MAX_LABEL_CHARS)
        return "Working"
