import base64
import hashlib
import io
import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from bridge.direct import EditError, WindowsClipboard, _MinutesJsonProcess
from bridge.task_cua import front_window, top_windows, window_program, window_title
from bridge.task_policy import (
    WRITE_TOOLS,
    TaskPolicy,
    _browser_key,
    default_browser,
    named_browsers,
)
from bridge.workbench import WORKBENCH_TOOLS

TASK_STEP_TIMEOUT = 90.0
MAX_STEPS = 40
MAX_SECONDS = 300.0
MAX_TOOL_TEXT_CHARS = 30000
MAX_ROW_CHARS = 4000
MAX_TITLE_CHARS = 140
KEEP_FRONT_SECONDS = 1.0
KEEP_FRONT_ACTION_SECONDS = 0.2
# A launch can open a second window a moment later, such as a company notice.
LAUNCH_SETTLE_SECONDS = 2.0
LAUNCH_QUIET_SECONDS = 0.5
NEW_WINDOW_TEXT = '\nNew window: "{}" pid={} window_id={}' 
OPENED_IN_TEXT = '\nOpened in: "{}" pid={} window_id={}'
# The driver's cursor overlay is a window too; a launch never opens there.
DRIVER_WINDOW_PREFIX = "Cua."
MAX_SCREENSHOT_EDGE = 1600
SCREENSHOT_QUALITY = 80
MAX_FALLBACK_IMAGE_BYTES = 3 * 1024 * 1024
OLDER_SCREENSHOT_TEXT = "[older screenshot removed]"
APPROVED_TEXT = "The user approved this action in Passport. "
DECLINED_TEXT = (
    "The user declined this action. Do not retry it; finish and say what is left."
)
FOREGROUND_HINT = 'Retry this action with delivery_mode:"foreground"'
TITLE_CLIENT_ERROR = "Couldn't start the computer controller"
TITLE_STEPPER_ERROR = "DeepSeek didn't answer"
NOT_RUN_TEXT = "Not run: the task has no actions left."
LOW_STEPS_TEXT = (
    "Passport note: {} actions left. Use them only to finish the goal, then reply with the result."
)
WRAP_UP_TEXT = (
    "Passport note: no actions are left, so call no tool. Reply now in the language of the goal. "
    "Start with one short sentence saying what is done and what is not. If the goal asked for "
    "information, add a blank line and then what you found so far."
)
TITLE_TOO_MANY_STEPS = "Stopped after too many steps"
TITLE_TIMEOUT = "Took too long"
TITLE_CALL_ERROR = "Couldn't control the computer"
TITLE_UNEXPECTED = "Something went wrong"
TITLE_STOPPED = "Nothing else will run."
TITLE_NOTE = "Adjusting to what you said"
TITLE_RESUMED = "Going on"
NOTE_LABEL = "You: {}"
MAX_NOTE_CHARS = 1000
ASK_USER = "ask_user"
ASK_USER_TOOL = {
    "type": "function",
    "function": {
        "name": ASK_USER,
        "description": (
            "Pause and ask the user. Use it only when you cannot go on without them: a sign-in, "
            "a password or code, a company notice or terms to accept, a permission prompt, or a "
            "choice only the user can make. Passport shows the question and waits until the user "
            "answers or presses Continue. Never ask in your final reply instead: a final reply "
            "ends the task."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": (
                        "One or two short sentences in the language of the goal: what blocks "
                        "the task and what the user should do, for example \"ICPM asks you to "
                        "accept its notice for chatgpt.com. Accept it, then press Continue.\""
                    ),
                }
            },
            "required": ["question"],
        },
    },
}
NOTE_TEXT = (
    "The user added this while you worked: \"{}\". Follow it from now on. Where it differs "
    "from the goal, it replaces that part of the goal."
)
NOTE_SKIP_TEXT = "Not run: the user added an instruction. Read it below, then plan again."
ANSWER_TEXT = "The user answered: \"{}\". Look at the window again before you act."
CONTINUE_TEXT = "The user pressed Continue. Look at the window again before you act."
TITLE_DONE = "Done"
TITLE_NO_PROGRESS = "Stopped: the edits were not taking effect"
TITLE_UNCONFIRMED = "Couldn't confirm the task finished"
COPY_TO_CLIPBOARD = "copy_to_clipboard"
COPY_TO_CLIPBOARD_TOOL = {
    "type": "function",
    "function": {
        "name": COPY_TO_CLIPBOARD,
        "description": (
            "Put text on the clipboard without opening, focusing or editing any "
            "application. Use it when the goal is only to copy something to the "
            "clipboard. Pass the exact text to copy."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "The exact text to place on the clipboard.",
                }
            },
            "required": ["text"],
        },
    },
}
LOOP_NOTE_TEXT = (
    "Passport note: your edits are not taking effect. The window state did not "
    "change after your last writes. Change your approach instead of repeating the "
    "same action, or reply with what is done and what is not."
)
VERIFY_NOTE_TEXT = (
    "Passport note: before you finish, say what actually changed and what you "
    "verified. If the goal is not complete, say so and what is left; if it is "
    "complete, say what you confirmed."
)
NO_PROGRESS_NOTE_AT = 2
NO_PROGRESS_HALT_AT = 3
ERROR_HALT_AT = 5
_VOLATILE_STATE_RE = re.compile(
    r"\b(?:snapshot_id|ui_tree_revision)=[^\s]+"
)
_INCOMPLETE_HINTS = (
    "ran out of actions",
    "run out of actions",
    "action limit",
    "out of actions",
    "not quite right",
    "before i could",
    "couldn't finish",
    "could not finish",
    "did not finish",
    "didn't finish",
    "incomplete",
    "unable to finish",
    "couldn't complete",
    "could not complete",
)


def _state_fingerprint(text: Any) -> str:
    """A hash of a window state with volatile header tokens removed, so identical
    UI state hashes identically."""
    if not isinstance(text, str):
        return ""
    normalized = _VOLATILE_STATE_RE.sub("", text)
    normalized = "\n".join(line.rstrip() for line in normalized.splitlines())
    return hashlib.sha256(normalized.encode("utf-8", "replace")).hexdigest()


def _is_bare_done(content: Any) -> bool:
    """Empty content or a bare "Done" with no period, which claims nothing."""
    if content is None:
        return True
    text = str(content).strip()
    return text == "" or text.lower() == "done"


def _admits_incomplete(content: Any) -> bool:
    if not isinstance(content, str):
        return False
    lowered = content.lower()
    return any(hint in lowered for hint in _INCOMPLETE_HINTS)


class _LoopGuard:
    """Detects edit loops across observations so the run stops instead of burning
    its whole budget repeating writes that change nothing."""

    def __init__(self) -> None:
        # window_id to the set of state fingerprints seen for it.
        self._seen: Dict[Any, Set[str]] = {}
        # window_id to the last fingerprint observed for it.
        self._last: Dict[Any, str] = {}
        # window_id to the last mutating write signature awaiting an observation.
        self._pending_write: Dict[Any, str] = {}
        # write signatures already repeated across observations, per window.
        self._write_history: Dict[Any, List[str]] = {}
        self.no_progress = 0
        self.errors = 0
        self.warnings = 0

    def reset(self) -> None:
        self._seen.clear()
        self._last.clear()
        self._pending_write.clear()
        self._write_history.clear()
        self.no_progress = 0
        self.errors = 0
        self.warnings = 0

    def note_error(self) -> None:
        self.errors += 1

    def note_success(self) -> None:
        self.errors = 0

    def observe(self, window_id: Any, text: Any) -> bool:
        """Record a get_window_state result. Returns True when a no-progress write
        cycle was just detected."""
        fingerprint = _state_fingerprint(text)
        if not fingerprint:
            return False
        seen = self._seen.setdefault(window_id, set())
        last = self._last.get(window_id)
        pending = self._pending_write.pop(window_id, None)
        progressed = False
        if pending is not None:
            history = self._write_history.setdefault(window_id, [])
            repeated = pending in history
            unchanged = last is not None and fingerprint == last
            oscillating = fingerprint in seen
            if unchanged or oscillating or repeated:
                self.no_progress += 1
                progressed = False
            else:
                self.no_progress = 0
                progressed = True
            history.append(pending)
            if len(history) > 8:
                del history[:-8]
        seen.add(fingerprint)
        self._last[window_id] = fingerprint
        return pending is not None and not progressed

    def note_write(self, window_id: Any, signature: str) -> None:
        if window_id is None:
            return
        self._pending_write[window_id] = signature


def _encode_payload(
    goal: Any,
    background: Any,
    messages: Any,
    tools: Any,
) -> bytes:
    if (
        not isinstance(goal, str)
        or not isinstance(background, bool)
        or not isinstance(messages, list)
        or not isinstance(tools, list)
    ):
        raise EditError("invalid task step input")
    payload = {
        "goal": goal,
        "background": background,
        "messages": messages,
        "tools": tools,
    }
    try:
        return json.dumps(payload, ensure_ascii=False).encode(
            "utf-8", errors="strict"
        )
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise EditError("invalid task step input") from exc


def _parse_step_reply(raw: str) -> Dict[str, Any]:
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise EditError("Minutes task step produced invalid JSON") from exc
    if not isinstance(obj, dict):
        raise EditError("Minutes task step JSON is not an object")
    if "content" not in obj:
        raise EditError("Minutes task step returned no content")
    content = obj.get("content")
    if content is not None and not isinstance(content, str):
        raise EditError("Minutes task step content is not a string")
    raw_calls = obj.get("tool_calls")
    if not isinstance(raw_calls, list):
        raise EditError("Minutes task step returned invalid tool calls")
    calls: List[Dict[str, str]] = []
    for item in raw_calls:
        if not isinstance(item, dict):
            raise EditError("Minutes task step returned an invalid tool call")
        call_id = item.get("id")
        name = item.get("name")
        arguments = item.get("arguments")
        if (
            not isinstance(call_id, str)
            or not call_id
            or not isinstance(name, str)
            or not name
            or not isinstance(arguments, str)
        ):
            raise EditError("Minutes task step returned an invalid tool call")
        calls.append({"id": call_id, "name": name, "arguments": arguments})
    return {"content": content, "tool_calls": calls}


class MinutesTaskStepper(_MinutesJsonProcess):
    def step(
        self,
        goal: str,
        background: bool,
        messages: list,
        tools: list,
    ) -> dict:
        body = _encode_payload(goal, background, messages, tools)
        raw = self._run_json(
            ["--task-step", "--json"],
            body,
            TASK_STEP_TIMEOUT,
            "task step",
        )
        return _parse_step_reply(raw)


@dataclass(frozen=True)
class TaskOutput:
    """Something the task made that the card can open: a saved file or an app window."""

    kind: str
    target: Any
    label: str


@dataclass(frozen=True)
class TaskUpdate:
    state: str
    title: str
    steps: Tuple[Tuple[str, bool], ...]
    detail: str = ""
    calls: int = 0
    launches: int = 0
    output: Optional[TaskOutput] = None


# Files the card may open: documents, never programs or scripts.
DOCUMENT_EXTENSIONS = frozenset(
    "pdf doc docx odt rtf txt md csv xls xlsx ods ppt pptx odp png jpg jpeg gif html htm drawio".split()
)
MAX_LABEL_CHARS = 16
MAX_PATH_CHARS = 260
# A saved file's clock can be a moment behind ours.
SAVE_SLACK_SECONDS = 2.0
WRITING_TOOLS = ("type_text", "set_value")
KEYBOARD_TOOLS = ("type_text", "press_key", "hotkey")
# Windows the task changed, so that the card can show one.
CHANGING_TOOLS = WRITING_TOOLS + ("hotkey", "press_key")
USER_FOLDERS = ("Documents", "Desktop", "Downloads")
_DRIVE_RE = re.compile(r"(?<![A-Za-z])[A-Za-z]:\\")
_EXTENSION_RE = re.compile(r"\.([A-Za-z0-9]{1,5})(?=$|[\s,;:!?)\]\"'`*\u2019\u201d]|\.(?:\s|$))")


def _label(verb: str, name: str, fallback: str) -> str:
    label = f"{verb} {name}"
    return label if name and len(label) <= MAX_LABEL_CHARS else f"{verb} {fallback}"


def _user_folders() -> Dict[str, List[str]]:
    """The user's Documents, Desktop and Downloads folders, OneDrive copies included."""
    roots = [os.path.expanduser("~")] + [
        os.environ[key] for key in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")
        if os.environ.get(key)
    ]
    return {
        name.lower(): [os.path.join(root, name) for root in roots if os.path.isdir(os.path.join(root, name))]
        for name in USER_FOLDERS
    }


def _where_saved(path: str) -> List[str]:
    """The path, then the same name in the user's real folder of that name.

    The model can write a Documents path with the user's display name instead of the
    profile folder's name.
    """
    if os.path.isfile(path):
        return [path]
    folder = os.path.basename(os.path.dirname(path)).lower()
    name = os.path.basename(path)
    return [os.path.join(real, name) for real in _user_folders().get(folder, [])]


def _typed_stems(typed: Sequence[str]) -> Set[str]:
    return {
        os.path.splitext(re.split(r"[\\/]", value.strip())[-1])[0].strip().lower() for value in typed
    }


def _fresh(path: str, since: float) -> bool:
    try:
        return os.path.isfile(path) and os.path.getmtime(path) >= since - SAVE_SLACK_SECONDS
    except OSError:
        return False


def titled_file(window: int, since: float, typed: Sequence[str]) -> Optional[str]:
    """The file an app window is titled with, such as "Trip List.txt - Notepad", when the
    task saved it in one of the user's folders under a name it typed."""
    title = window_title(window)
    if not title or " - " not in title or _may_be_browser(window_program(window)):
        return None
    name = title.split(" - ", 1)[0].lstrip("*").strip()
    stem, extension = os.path.splitext(name)
    if extension[1:].lower() not in DOCUMENT_EXTENSIONS:
        stem, extension = name, ""
    if not stem.strip() or stem.strip().lower() not in _typed_stems(typed):
        return None
    for folder in (each for found in _user_folders().values() for each in found):
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for each in names:
            each_stem, each_extension = os.path.splitext(each)
            if extension:
                matches = each.lower() == name.lower()
            else:
                matches = (
                    each_stem.strip().lower() == stem.strip().lower()
                    and each_extension[1:].lower() in DOCUMENT_EXTENSIONS
                )
            if matches and _fresh(os.path.join(folder, each), since):
                return os.path.join(folder, each)
    return None


def saved_file(text: str, since: float, typed: Sequence[str]) -> Optional[Tuple[str, str]]:
    """A document the result names by full path, that changed since the task began and
    whose name the task typed, as in a Save As box. A page can't make the task offer a
    file it did not save. Gives the path as named and where the file is."""
    names = _typed_stems(typed)
    for start in _DRIVE_RE.finditer(text):
        rest = text[start.start():start.start() + MAX_PATH_CHARS].split("\n", 1)[0]
        for end in _EXTENSION_RE.finditer(rest):
            if end.group(1).lower() not in DOCUMENT_EXTENSIONS:
                continue
            path = rest[:end.end()]
            stem = os.path.splitext(os.path.basename(path))[0].strip().lower()
            if not stem or stem not in names:
                continue
            for candidate in _where_saved(path):
                if _fresh(candidate, since):
                    return path, candidate
    return None


def _may_be_browser(program: str) -> bool:
    """A program that can't be named could be a browser."""
    return not program or _browser_key(program) is not None


def written_window(window: int) -> Optional[TaskOutput]:
    """The app window the task wrote in, unless it is a browser or has closed."""
    title = window_title(window)
    if not title or _may_be_browser(window_program(window)):
        return None
    app = title.rsplit(" - ", 1)[1].strip() if " - " in title else ""
    return TaskOutput("window", window, _label("Show", app, "window"))


def _encode_screenshot_jpeg(data: str) -> Tuple[str, str]:
    from PIL import Image

    raw = base64.b64decode(data.encode("ascii"), validate=True)
    image = Image.open(io.BytesIO(raw))
    image.load()
    if image.mode != "RGB":
        image = image.convert("RGB")
    width, height = image.size
    if width < 1 or height < 1:
        raise ValueError("empty screenshot")
    longest = max(width, height)
    if longest > MAX_SCREENSHOT_EDGE:
        if width >= height:
            new_width = MAX_SCREENSHOT_EDGE
            new_height = max(1, int(round(height * new_width / width)))
        else:
            new_height = MAX_SCREENSHOT_EDGE
            new_width = max(1, int(round(width * new_height / height)))
        image = image.resize((new_width, new_height), Image.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=SCREENSHOT_QUALITY)
    return "image/jpeg", base64.b64encode(buffer.getvalue()).decode("ascii")


def _prepare_image(mime: Any, data: Any) -> Optional[Tuple[str, str]]:
    if (
        not isinstance(mime, str)
        or not mime
        or not isinstance(data, str)
        or not data
    ):
        return None
    try:
        return _encode_screenshot_jpeg(data)
    except Exception:
        try:
            raw = base64.b64decode(data.encode("ascii"), validate=True)
        except Exception:
            raw = None
        size = len(data) if raw is None else len(raw)
        if size <= MAX_FALLBACK_IMAGE_BYTES:
            return mime, data
        return None


def _is_image_user_message(message: Any) -> bool:
    if not isinstance(message, dict) or message.get("role") != "user":
        return False
    content = message.get("content")
    if not isinstance(content, list):
        return False
    for part in content:
        if isinstance(part, dict) and part.get("type") == "image_url":
            return True
    return False


def _remove_older_screenshots(messages: List[Dict[str, Any]]) -> None:
    for message in messages:
        if _is_image_user_message(message):
            message["content"] = OLDER_SCREENSHOT_TEXT


def _parse_tool_arguments(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def _validate_reply(
    reply: Any,
) -> Tuple[Optional[str], List[Dict[str, str]]]:
    if not isinstance(reply, dict):
        raise ValueError("reply is not an object")
    content = reply.get("content")
    if content is not None and not isinstance(content, str):
        raise ValueError("content is not a string")
    raw_calls = reply.get("tool_calls", [])
    if raw_calls is None:
        raw_calls = []
    if not isinstance(raw_calls, list):
        raise ValueError("tool_calls is not a list")
    calls: List[Dict[str, str]] = []
    for item in raw_calls:
        if not isinstance(item, dict):
            raise ValueError("tool call is not an object")
        call_id = item.get("id")
        name = item.get("name")
        arguments = item.get("arguments")
        if (
            not isinstance(call_id, str)
            or not call_id
            or not isinstance(name, str)
            or not name
            or not isinstance(arguments, str)
        ):
            raise ValueError("tool call is invalid")
        calls.append({"id": call_id, "name": name, "arguments": arguments})
    return content, calls


_ATTRIBUTES_RE = re.compile(r' \[((?:"(?:[^"\\]|\\.)*"|\[[^\]]*\]|[^"\[\]])*)\]$')
_NOISE_RE = re.compile(r'("(?:[^"\\]|\\.)*")| ?\b(?:id=[^\s"]+|actions=\[[^\]]*\])')
_LINK_RE = re.compile(r"- \[\d+\] Hyperlink \"[^\"]")
_LINK_VALUE_RE = re.compile(r'(?:^| )value="(?:[^"\\]|\\.)*"')


def _compact_tree(text: str) -> str:
    """A window's rows without what the model never uses, which is most of a web page."""
    lines = []
    for line in text.splitlines():
        line = line.strip()
        short = line.startswith("- ") and len(line) <= MAX_ROW_CHARS
        found = _ATTRIBUTES_RE.search(line) if short else None
        if found is not None:
            kept = _NOISE_RE.sub(lambda match: match.group(1) or "", found.group(1))
            if _LINK_RE.match(line):
                kept = _LINK_VALUE_RE.sub("", kept)
            kept = kept.strip()
            line = line[: found.start()] + (f" [{kept}]" if kept else "")
        lines.append(line)
    return "\n".join(lines)


_LINK_MARK_RE = re.compile(r"\[([^\]\n]+)\]\((https?:(?:[^()\s]|\([^()\s]*\))*)\)")
_BOLD_RE = re.compile(r"(?<![A-Za-z0-9*/])\*\*(?=\S)([^\n]+?)(?<=\S)\*\*(?![A-Za-z0-9*/])")
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+(?=[^\W\d])|(?<=[\u3002\uff01\uff1f])(?=.)")


def _plain_line(line: str) -> str:
    line = re.sub(r"^#+\s+", "", line.strip())
    line = re.sub(r"^[*-]\s+", "\u2022 ", line)
    if len(line) > 1 and line.startswith("|") and line.endswith("|"):
        cells = [cell.strip() for cell in line[1:-1].split("|")]
        if all(re.fullmatch(r":?-+:?", cell) for cell in cells):
            return ""
        values = ", ".join(cell or "-" for cell in cells[1:])
        line = ": ".join(part for part in (cells[0], values) if part)
    return line


def _split_result(text: str) -> Tuple[str, str]:
    """The sentence for the card's title, and the rest of the reply under it."""
    plain = _LINK_MARK_RE.sub(r"\1 (\2)", text)
    plain = _BOLD_RE.sub(r"\1", plain)
    plain = re.sub(r"`([^`\n]+)`", r"\1", plain).strip()
    title, _, rest = plain.partition("\n")
    title = _plain_line(title)
    lines = [line for line in map(_plain_line, rest.split("\n")) if line]
    if len(title) > MAX_TITLE_CHARS:
        first, *others = _SENTENCE_END_RE.split(title, maxsplit=1)
        if len(first) > MAX_TITLE_CHARS:
            lines.insert(0, title)
            title = first[:MAX_TITLE_CHARS].rsplit(" ", 1)[0].rstrip() + "\u2026"
        else:
            title = first
            lines[:0] = others
    return title, "\n".join(lines)


class TaskRunner:
    def __init__(
        self,
        goal: str,
        *,
        background: bool,
        stepper: Any,
        client_factory: Callable[[], Any],
        on_update: Callable[[TaskUpdate], None],
        max_steps: int = MAX_STEPS,
        max_seconds: float = MAX_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        workbench: Optional[Any] = None,
        clipboard: Optional[Any] = None,
        on_trace: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self._goal = goal
        self._background = bool(background)
        self._stepper = stepper
        self._client_factory = client_factory
        self._on_update = on_update
        self._max_steps = int(max_steps)
        self._max_seconds = float(max_seconds)
        self._clock = clock
        self._workbench = workbench
        self._clipboard = clipboard
        self._on_trace = on_trace
        self._loop = _LoopGuard()
        self._focus_failures = 0
        self._tool_names: List[str] = []
        self._run_id = uuid.uuid4().hex
        self._stop_reason = ""
        self._trace_emitted = False
        self._lock = threading.RLock()
        self._stopped = False
        self._started = False
        self._final_emitted = False
        self._client: Any = None
        self._thread: Optional[threading.Thread] = None
        self._close_thread: Optional[threading.Thread] = None
        self._completed: List[str] = []
        self._calls = 0
        self._launches = 0
        self._windows: Set[int] = set()
        self._seen_window: Any = None
        self._user_window: Optional[Dict[str, int]] = None
        self._pending_label: Optional[str] = None
        self._confirm_event: Optional[threading.Event] = None
        self._confirm_decision: Optional[bool] = None
        self._notes: List[str] = []
        self._reply_event: Optional[threading.Event] = None
        self._since = time.time()
        # Window id to its process and title; Windows can reuse an id for a new window.
        self._known: Dict[int, Tuple[int, str]] = {}
        # Where the last launch opened, as (window, pid).
        self._landed: Optional[Tuple[int, int]] = None
        self._policy: Optional[TaskPolicy] = None
        # Windows the task typed in, newest last. A Save As dialog closes; its document stays.
        self._written: List[int] = []
        self._typed: List[str] = []

    def _invoke_callback(self, update: TaskUpdate) -> None:
        try:
            self._on_update(update)
        except Exception:
            pass

    def _done_steps_locked(self) -> Tuple[Tuple[str, bool], ...]:
        return tuple((label, True) for label in self._completed)

    def _active_steps_locked(self) -> Tuple[Tuple[str, bool], ...]:
        steps = [(label, True) for label in self._completed]
        if self._pending_label is not None:
            if steps and steps[-1][0] == self._pending_label:
                steps.pop()
            steps.append((self._pending_label, False))
        return tuple(steps)

    def _stop_requested(self) -> bool:
        with self._lock:
            return self._stopped or self._final_emitted

    def start(self) -> None:
        with self._lock:
            if self._started or self._stopped:
                return
            self._started = True
            thread = threading.Thread(
                target=self._run,
                name="task-runner",
                daemon=True,
            )
            try:
                thread.start()
            except Exception:
                self._started = False
                raise
            self._thread = thread

    def join(self, timeout: Optional[float] = None) -> None:
        with self._lock:
            thread = self._thread
            closer = self._close_thread
        current = threading.current_thread()
        if timeout is None:
            if thread is not None and thread is not current:
                thread.join()
            if closer is not None and closer is not current:
                closer.join()
            return
        started = time.monotonic()
        if thread is not None and thread is not current:
            thread.join(timeout)
        if closer is not None and closer is not current:
            remaining = timeout - (time.monotonic() - started)
            if remaining > 0:
                closer.join(remaining)

    def approve(self, allowed: bool) -> None:
        with self._lock:
            event = self._confirm_event
            if self._stopped or event is None or event.is_set():
                return
            self._confirm_decision = bool(allowed)
            event.set()

    def add_note(self, text: str) -> bool:
        """The user said more while the task runs. False once the task has ended."""
        note = " ".join(str(text).split())[:MAX_NOTE_CHARS]
        if not note:
            return False
        with self._lock:
            if self._stopped or self._final_emitted:
                return False
            self._notes.append(note)
            self._loop.reset()
            self._completed.append(NOTE_LABEL.format(note))
            if self._reply_event is not None:
                self._reply_event.set()
            elif self._confirm_event is None:
                self._invoke_callback(
                    TaskUpdate("working", TITLE_NOTE, self._active_steps_locked())
                )
        return True

    def resume(self) -> None:
        """The user pressed Continue on a question from the task."""
        with self._lock:
            if self._reply_event is not None:
                self._reply_event.set()

    def _has_notes(self) -> bool:
        with self._lock:
            return bool(self._notes)

    def _take_notes(self) -> str:
        with self._lock:
            notes, self._notes = self._notes, []
        return " ".join(notes)

    @staticmethod
    def _close_quietly(client: Any) -> None:
        # A stop must halt an action already running, such as slow typing.
        kill = getattr(client, "kill", None)
        try:
            kill() if callable(kill) else client.close()
        except Exception:
            pass

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            for event in (self._confirm_event, self._reply_event):
                if event is not None:
                    event.set()
            client = self._client
            self._client = None
            sync_client = None
            if client is not None:
                closer = threading.Thread(
                    target=self._close_quietly,
                    args=(client,),
                    name="task-close",
                    daemon=True,
                )
                try:
                    closer.start()
                except Exception:
                    sync_client = client
                else:
                    self._close_thread = closer
            should_emit = not self._final_emitted
            steps: Tuple[Tuple[str, bool], ...] = ()
            if should_emit:
                self._final_emitted = True
                steps = self._active_steps_locked()
        try:
            self._stepper.cancel()
        except Exception:
            pass
        if self._workbench is not None:
            try:
                self._workbench.kill_running()
            except Exception:
                pass
        if sync_client is not None:
            self._close_quietly(sync_client)
        if should_emit:
            with self._lock:
                self._stop_reason = "stopped"
                self._invoke_callback(
                    TaskUpdate(
                        "stopped", TITLE_STOPPED, steps, "", self._calls, self._launches
                    )
                )
            self._emit_trace()

    def _output(self, title: str, detail: str) -> Tuple[Optional[TaskOutput], str, str]:
        """What the task made, and the reply with a guessed folder, such as
        C:\\Users\\YourName, put right."""
        if self._workbench is not None:
            source_path: Optional[str] = None
            wb_path: Optional[str] = None
            publish = getattr(self._workbench, "publish_output", None)
            try:
                if callable(publish):
                    published = publish(f"{title}\n{detail}")
                    if isinstance(published, tuple) and len(published) == 2:
                        source_path, wb_path = published
                else:
                    wb_path = self._workbench.best_output_file(f"{title}\n{detail}")
                    source_path = wb_path
            except Exception:
                source_path, wb_path = None, None
            if isinstance(wb_path, str) and wb_path:
                if isinstance(source_path, str) and source_path and source_path != wb_path:
                    title = title.replace(source_path, wb_path)
                    detail = detail.replace(source_path, wb_path)
                if wb_path.lower() not in f"{title}\n{detail}".lower():
                    saved_line = f"Saved to {wb_path}"
                    detail = f"{detail}\n{saved_line}".strip() if detail else saved_line
                output = TaskOutput(
                    "file", wb_path, _label("Open", os.path.basename(wb_path), "file")
                )
                return output, title, detail
        saved = saved_file(f"{title}\n{detail}", self._since, self._typed)
        if saved is not None:
            named, path = saved
            output = TaskOutput("file", path, _label("Open", os.path.basename(path), "file"))
            return output, title.replace(named, path), detail.replace(named, path)
        for window in reversed(self._written):
            path = titled_file(window, self._since, self._typed)
            if path is not None:
                return TaskOutput("file", path, _label("Open", os.path.basename(path), "file")), title, detail
        for window in reversed(self._written):
            found = written_window(window)
            if found is not None:
                return found, title, detail
        return None, title, detail

    def _finish_final(
        self,
        state: str,
        title: str,
        detail: str = "",
        *,
        stop_reason: Optional[str] = None,
    ) -> bool:
        output = None
        if state in ("done", "partial") and not self._stop_requested():
            try:
                output, title, detail = self._output(title, detail)
            except Exception:
                output = None
        with self._lock:
            if self._final_emitted or self._stopped:
                return False
            if state in ("done", "partial") and self._notes:
                # The user spoke while this reply was written. The task goes on.
                return False
            self._final_emitted = True
            self._final_state = state
            self._stop_reason = stop_reason or state
            steps = self._active_steps_locked()
            self._invoke_callback(
                TaskUpdate(state, title, steps, detail, self._calls, self._launches, output)
            )
        self._emit_trace()
        return True

    def _emit_trace(self) -> None:
        """One privacy-safe diagnostic dict on final completion. Tool names and
        counts only: never raw text, titles, typed characters, clipboard data or
        screenshots."""
        with self._lock:
            if self._trace_emitted:
                return
            self._trace_emitted = True
            state = getattr(self, "_final_state", "") or self._stop_reason or "stopped"
            report = {
                "run_id": self._run_id,
                "state": state,
                "stop_reason": self._stop_reason or state,
                "calls": int(self._calls),
                "launches": int(self._launches),
                "tools": sorted({str(name) for name in self._tool_names}),
                "target_windows": sorted(
                    int(window) for window in self._windows if isinstance(window, int)
                ),
                "focus_failures": int(self._focus_failures),
                "loop_warnings": int(self._loop.warnings),
                "no_progress_count": int(self._loop.no_progress),
            }
            on_trace = self._on_trace
        if callable(on_trace):
            try:
                on_trace(report)
            except Exception:
                pass

    def _fail(self, title: str, error: Any = None) -> None:
        detail = ""
        if isinstance(error, str):
            detail = error[:200]
        elif error is not None:
            detail = str(error)[:200]
        self._finish_final("failed", title, detail)

    def _begin_step(self, label: str) -> bool:
        with self._lock:
            if self._stopped or self._final_emitted:
                return False
            self._pending_label = label
            steps = self._active_steps_locked()
            self._invoke_callback(TaskUpdate("working", label, steps))
            return not (self._stopped or self._final_emitted)

    def _complete_step(self, label: str) -> None:
        with self._lock:
            if not self._completed or self._completed[-1] != label:
                self._completed.append(label)
            self._pending_label = None

    def _ask_confirmation(
        self,
        title: str,
        action_label: str,
        detail: str,
    ) -> Tuple[Optional[bool], float]:
        event = threading.Event()
        with self._lock:
            if self._stopped or self._final_emitted:
                return None, 0.0
            self._pending_label = action_label
            self._confirm_event = event
            self._confirm_decision = None
            steps = self._active_steps_locked()
            self._invoke_callback(
                TaskUpdate("confirm", title, steps, detail)
            )
        wait_started = self._clock()
        event.wait()
        waited = max(0.0, self._clock() - wait_started)
        with self._lock:
            self._confirm_event = None
            decision = self._confirm_decision
            self._confirm_decision = None
            stopped = self._stopped or self._final_emitted
            if stopped or not decision:
                self._pending_label = None
        if stopped:
            return None, waited
        return bool(decision), waited

    def _wait_for_user(self, question: str) -> Tuple[Optional[str], float]:
        """Show the task's question and wait. Returns what the user said, "" for Continue."""
        event = threading.Event()
        with self._lock:
            if self._stopped or self._final_emitted:
                return None, 0.0
            if self._notes:
                return self._take_notes(), 0.0
            self._pending_label = None
            self._reply_event = event
            self._invoke_callback(
                TaskUpdate("waiting", question, self._active_steps_locked())
            )
        wait_started = self._clock()
        event.wait()
        waited = max(0.0, self._clock() - wait_started)
        with self._lock:
            self._reply_event = None
            if self._stopped or self._final_emitted:
                return None, waited
            self._invoke_callback(
                TaskUpdate("working", TITLE_RESUMED, self._active_steps_locked())
            )
        return self._take_notes(), waited

    def _new_windows(self, launched: bool) -> str:
        """Windows that opened since the last action, which the model has not been told about."""
        deadline = time.monotonic() + (LAUNCH_SETTLE_SECONDS if launched else 0.0)
        fresh: Dict[int, Tuple[int, str]] = {}
        last_change = time.monotonic()
        while True:
            current = top_windows()
            new = {
                window: about
                for window, about in current.items()
                if self._known.get(window, (None, ""))[0] != about[0]
            }
            if new.keys() != fresh.keys():
                fresh, last_change = new, time.monotonic()
            now = time.monotonic()
            if now >= deadline or (fresh and now - last_change >= LAUNCH_QUIET_SECONDS):
                break
            if self._stop_requested():
                return ""
            time.sleep(0.1)
        # A page opened as a tab shows in the title of the window it joined.
        retitled = [
            (window, pid, title)
            for window, (pid, title) in current.items()
            if window not in fresh
            and pid != os.getpid()
            and self._known.get(window, (pid, title)) != (pid, title)
        ]
        self._known.update(current)
        for window in fresh:
            if self._policy is not None:
                self._policy.release(window)
        if launched and retitled and self._policy is not None:
            note_tab = getattr(self._policy, "note_task_tab", None)
            if callable(note_tab):
                for window, _pid, title in retitled:
                    if _may_be_browser(window_program(window)):
                        try:
                            note_tab(window, title)
                        except Exception:
                            pass
        landed = [
            (window, pid, title)
            for window, (pid, title) in fresh.items()
            if not title.startswith(DRIVER_WINDOW_PREFIX)
        ] or retitled
        self._landed = (landed[0][0], landed[0][1]) if launched and landed else None
        text = "".join(
            NEW_WINDOW_TEXT.format(title[:120], pid, window) for window, (pid, title) in fresh.items()
        )
        if launched and not fresh and retitled:
            window, pid, title = retitled[0]
            text += OPENED_IN_TEXT.format(title[:120], pid, window)
        return text

    def _acquire_client(self) -> Any:
        try:
            client = self._client_factory()
        except Exception as exc:
            if self._workbench is not None:
                return None
            if not self._stop_requested():
                self._fail(TITLE_CLIENT_ERROR, exc)
            return None
        if client is None:
            if self._workbench is not None:
                return None
            if not self._stop_requested():
                self._fail(TITLE_CLIENT_ERROR, "no controller")
            return None
        with self._lock:
            stopped = self._stopped or self._final_emitted
            if not stopped:
                self._client = client
        if stopped:
            try:
                client.close()
            except Exception:
                pass
            return None
        return client

    def _keys_in_front(
        self, client: Any, window: int, arguments: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], Optional[str]]:
        """Type and press keys as a keyboard does, in front of the user. Sent behind an
        app's back, typing gets lost (Word, Notepad) and Ctrl+S arrives as a plain s.
        Browsers keep their own routing.

        Returns the arguments to send and, when focusing the target window failed, a
        tool error message. When focus fails the keyboard tool must not be dispatched
        blindly into the wrong window."""
        if _may_be_browser(window_program(window)):
            return arguments, None
        pid = self._known.get(window, (arguments.get("pid"), ""))[0]
        if not isinstance(pid, int):
            return arguments, None
        if front_window() != {"pid": pid, "window_id": window}:
            try:
                failed = client.call(
                    "bring_to_front", {"pid": pid, "window_id": window}
                ).is_error
            except Exception:
                failed = True
            if failed:
                with self._lock:
                    self._focus_failures += 1
                return arguments, (
                    "Could not focus the target window, so the keyboard action was "
                    "not sent. Check the window is open and try again, or call "
                    "get_window_state first."
                )
        return {**arguments, "delivery_mode": "foreground"}, None

    def _track_loop(
        self,
        tool_name: str,
        window_id: Any,
        arguments: Dict[str, Any],
        result: Any,
    ) -> str:
        """Feed one tool result to the loop guard.

        Returns "" for nothing, "note" to warn the model once that its edits are
        not taking effect, or "halt" to stop further writes and wrap up as partial.
        Read-only calls with no writes and no errors never trigger anything."""
        is_error = bool(getattr(result, "is_error", False))
        tracked = isinstance(window_id, int) and not isinstance(window_id, bool)
        if tracked:
            if tool_name == "get_window_state" and not is_error:
                text = getattr(result, "text", "")
                self._loop.observe(window_id, text)
            elif tool_name in WRITE_TOOLS and tool_name != "launch_app" and not is_error:
                signature = self._write_signature(tool_name, window_id, arguments)
                self._loop.note_write(window_id, signature)
        if self._loop.no_progress >= NO_PROGRESS_HALT_AT:
            return "halt"
        if self._loop.errors >= ERROR_HALT_AT:
            return "halt"
        if self._loop.no_progress >= NO_PROGRESS_NOTE_AT and self._loop.warnings == 0:
            self._loop.warnings += 1
            return "note"
        return ""

    @staticmethod
    def _write_signature(
        tool_name: str, window_id: Any, arguments: Dict[str, Any]
    ) -> str:
        """A stable signature of a mutating write, ignoring volatile fields."""
        parts = [str(tool_name), str(window_id)]
        for key in ("text", "value", "keys", "key", "element_token", "x", "y", "name"):
            if key in arguments:
                val = arguments.get(key)
                if key == "element_token" and isinstance(val, str) and ":" in val:
                    val = ":" + val.rsplit(":", 1)[1].strip()
                parts.append(f"{key}={val!r}")
        return "|".join(parts)

    def _keep_in_front(self, client: Any, window: Dict[str, int], launch: bool) -> None:
        """The task's window can take the focus, and the user's typing with it. Give it back.

        Another window in front after a plain action is the user's own choice.
        """
        until = time.monotonic() + (KEEP_FRONT_SECONDS if launch else KEEP_FRONT_ACTION_SECONDS)
        while not self._stop_requested():
            front = front_window()
            if front != window and (launch or (front and front["window_id"] in self._windows)):
                try:
                    if client.call("bring_to_front", window).is_error:
                        return
                except Exception:
                    return
            if time.monotonic() >= until:
                return
            time.sleep(0.05)

    def _wrap_up(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        unanswered: List[Dict[str, str]],
        screenshot: Optional[Dict[str, Any]],
        title: str,
    ) -> bool:
        """Out of steps or time: ask for what the task has so far, and act no more.

        True when the user spoke meanwhile, so the task goes on with a new budget.
        """
        for call in unanswered:
            messages.append(
                {"role": "tool", "tool_call_id": call["id"], "content": NOT_RUN_TEXT}
            )
        if screenshot is not None:
            _remove_older_screenshots(messages)
            messages.append(screenshot)
        messages.append({"role": "user", "content": WRAP_UP_TEXT})
        try:
            content, tool_calls = _validate_reply(
                self._stepper.step(self._goal, self._background, messages, tools)
            )
        except Exception:
            content, tool_calls = None, []
        result, detail = _split_result(content or "")
        wrap_reason = (
            "loop_stopped"
            if title == TITLE_NO_PROGRESS
            else "timeout"
            if title == TITLE_TIMEOUT
            else "max_steps"
        )
        if result and not tool_calls:
            messages.append({"role": "assistant", "content": content})
            if self._finish_final("partial", result, detail, stop_reason=wrap_reason):
                return False
        elif not self._has_notes():
            if title == TITLE_NO_PROGRESS:
                self._finish_final("partial", title, "", stop_reason="loop_stopped")
            else:
                self._fail(title)
            return False
        return not self._stop_requested()

    def _run(self) -> None:
        client: Any = None
        try:
            deadline = self._clock() + self._max_seconds
            client = self._acquire_client()
            if client is None:
                if self._workbench is None:
                    return
                client = None
            if client is not None:
                try:
                    client.start()
                    raw_tools = client.tools()
                except Exception as exc:
                    if self._workbench is not None:
                        try:
                            client.close()
                        except Exception:
                            pass
                        client = None
                        raw_tools = []
                    else:
                        if not self._stop_requested():
                            self._fail(TITLE_CLIENT_ERROR, exc)
                        return
            else:
                raw_tools = []
            if self._stop_requested():
                return
            if self._background:
                self._user_window = front_window()
            self._known = top_windows()
            policy = TaskPolicy(
                self._background,
                self._goal,
                default_browser(),
                named_browsers(self._goal),
                users_browsers=frozenset(
                    window for window in self._known if _may_be_browser(window_program(window))
                ),
            )
            self._policy = policy
            tool_defs = policy.tool_defs(raw_tools) + [ASK_USER_TOOL]
            if self._clipboard is not None or WindowsClipboard is not None:
                tool_defs = tool_defs + [COPY_TO_CLIPBOARD_TOOL]
            if self._workbench is not None:
                tool_defs = tool_defs + list(self._workbench.tool_defs())
            tools = sorted(
                tool_defs,
                key=lambda tool: tool["function"]["name"],
            )
            messages: List[Dict[str, Any]] = []
            if self._workbench is not None:
                messages.append(
                    {
                        "role": "user",
                        "content": self._workbench.context_message(self._goal),
                    }
                )
            used_calls = 0
            warn_at = self._max_steps // 5
            verify_prompted = False
            while True:
                if self._stop_requested():
                    return
                note = self._take_notes()
                if note:
                    messages.append({"role": "user", "content": NOTE_TEXT.format(note)})
                    # A new direction gets the whole budget again.
                    deadline = self._clock() + self._max_seconds
                    used_calls = 0
                    warn_at = self._max_steps // 5
                if self._clock() > deadline:
                    if not messages:
                        self._fail(TITLE_TIMEOUT)
                        return
                    if self._wrap_up(messages, tools, [], None, TITLE_TIMEOUT):
                        continue
                    return
                left = self._max_steps - used_calls
                if 0 < left <= warn_at:
                    messages.append({"role": "user", "content": LOW_STEPS_TEXT.format(left)})
                    warn_at = 0
                try:
                    reply = self._stepper.step(
                        self._goal,
                        self._background,
                        messages,
                        tools,
                    )
                except Exception as exc:
                    if self._stop_requested():
                        return
                    if verify_prompted and self._calls > 0:
                        self._finish_final("partial", TITLE_UNCONFIRMED, "")
                        return
                    self._fail(TITLE_STEPPER_ERROR, exc)
                    return
                if self._stop_requested():
                    return
                try:
                    content, tool_calls = _validate_reply(reply)
                except ValueError as exc:
                    if verify_prompted and self._calls > 0:
                        self._finish_final("partial", TITLE_UNCONFIRMED, "")
                        return
                    self._fail(TITLE_STEPPER_ERROR, exc)
                    return
                assistant: Dict[str, Any] = {"role": "assistant"}
                if content is not None:
                    assistant["content"] = content
                if tool_calls:
                    assistant["tool_calls"] = [
                        {
                            "id": call["id"],
                            "type": "function",
                            "function": {
                                "name": call["name"],
                                "arguments": call["arguments"],
                            },
                        }
                        for call in tool_calls
                    ]
                messages.append(assistant)
                if not tool_calls:
                    if self._calls > 0 and _is_bare_done(content):
                        if not verify_prompted:
                            verify_prompted = True
                            messages.append(
                                {"role": "user", "content": VERIFY_NOTE_TEXT}
                            )
                            continue
                        if self._finish_final(
                            "partial",
                            TITLE_UNCONFIRMED,
                            "",
                            stop_reason="unconfirmed_partial",
                        ):
                            return
                        continue
                    if (
                        self._calls > 0
                        and used_calls >= self._max_steps
                        and _admits_incomplete(content)
                    ):
                        title, detail = _split_result(content or "")
                        if self._finish_final(
                            "partial",
                            title or TITLE_UNCONFIRMED,
                            detail,
                            stop_reason="incomplete_partial",
                        ):
                            return
                        continue
                    title, detail = _split_result(content or "")
                    if self._finish_final("done", title or TITLE_DONE, detail):
                        return
                    continue
                screenshot: Optional[Dict[str, Any]] = None
                pending_loop_note = False
                for index, call in enumerate(tool_calls):
                    if self._stop_requested():
                        return
                    if self._has_notes():
                        messages.extend(
                            {"role": "tool", "tool_call_id": skipped["id"], "content": NOTE_SKIP_TEXT}
                            for skipped in tool_calls[index:]
                        )
                        break
                    if call["name"] == ASK_USER:
                        question = (_parse_tool_arguments(call["arguments"]) or {}).get("question")
                        if not isinstance(question, str) or not question.strip():
                            question = "Passport needs you to do something before it can go on."
                        answer, waited = self._wait_for_user(" ".join(question.split())[:300])
                        deadline += waited
                        if answer is None:
                            return
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call["id"],
                                "content": ANSWER_TEXT.format(answer) if answer else CONTINUE_TEXT,
                            }
                        )
                        continue
                    over = None
                    if self._clock() > deadline:
                        over = TITLE_TIMEOUT
                    elif used_calls >= self._max_steps:
                        over = TITLE_TOO_MANY_STEPS
                    if over is not None:
                        if not self._wrap_up(messages, tools, tool_calls[index:], screenshot, over):
                            return
                        screenshot = None
                        break
                    used_calls += 1
                    call_id = call["id"]
                    tool_name = call["name"]
                    arguments = _parse_tool_arguments(call["arguments"])
                    if arguments is None:
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call_id,
                                "content": "Arguments must be a JSON object.",
                            }
                        )
                        continue
                    if tool_name == COPY_TO_CLIPBOARD:
                        text = arguments.get("text")
                        if not isinstance(text, str) or not text:
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": call_id,
                                    "content": "Pass the text to copy in the text parameter.",
                                }
                            )
                            continue
                        clipboard = self._clipboard
                        if clipboard is None:
                            try:
                                clipboard = WindowsClipboard()
                            except Exception:
                                clipboard = None
                        if clipboard is None:
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": call_id,
                                    "content": "The clipboard is not available on this computer.",
                                }
                            )
                            continue
                        try:
                            clipboard.set_text(text)
                        except Exception:
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": call_id,
                                    "content": "Copying to the clipboard failed.",
                                }
                            )
                            continue
                        self._calls += 1
                        self._tool_names.append(COPY_TO_CLIPBOARD)
                        self._loop.note_success()
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call_id,
                                "content": (
                                    f"Copied {len(text)} characters to the clipboard."
                                ),
                            }
                        )
                        continue
                    if self._workbench is not None and tool_name in WORKBENCH_TOOLS:
                        if self._workbench.needs_script_consent(tool_name):
                            title, detail = self._workbench.consent_prompt()
                            approved, waited = self._ask_confirmation(
                                title,
                                self._workbench.label(tool_name, arguments),
                                detail,
                            )
                            deadline += waited
                            if approved is None:
                                return
                            if not approved:
                                messages.append(
                                    {
                                        "role": "tool",
                                        "tool_call_id": call_id,
                                        "content": DECLINED_TEXT,
                                    }
                                )
                                continue
                            self._workbench.grant_script_consent()
                        action_label = self._workbench.label(tool_name, arguments)
                        if not self._begin_step(action_label):
                            return
                        try:
                            result = self._workbench.execute(tool_name, arguments)
                        except Exception as exc:
                            if self._stop_requested():
                                return
                            self._fail(TITLE_CALL_ERROR, exc)
                            return
                        if self._stop_requested():
                            return
                        self._calls += 1
                        self._complete_step(action_label)
                        result_text = getattr(result, "text", "")
                        if not isinstance(result_text, str):
                            result_text = ""
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call_id,
                                "content": result_text[:MAX_TOOL_TEXT_CHARS],
                            }
                        )
                        result_images = getattr(result, "images", ()) or ()
                        if result_images:
                            parts: List[Dict[str, Any]] = [
                                {
                                    "type": "text",
                                    "text": f"Rendered output from {tool_name}.",
                                }
                            ]
                            for mime, encoded in list(result_images)[:3]:
                                parts.append(
                                    {
                                        "type": "image_url",
                                        "image_url": {
                                            "url": f"data:{mime};base64,{encoded}",
                                        },
                                    }
                                )
                            screenshot = {"role": "user", "content": parts}
                        continue
                    decision = policy.check(tool_name, arguments)
                    action_label = policy.label(tool_name, arguments)
                    if decision.kind == "deny":
                        self._loop.note_error()
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call_id,
                                "content": decision.reason,
                            }
                        )
                        if self._loop.errors >= ERROR_HALT_AT:
                            if not self._wrap_up(
                                messages, tools, tool_calls[index + 1:], screenshot, TITLE_NO_PROGRESS
                            ):
                                return
                            screenshot = None
                            break
                        continue
                    note = ""
                    if decision.kind == "confirm":
                        approved, waited = self._ask_confirmation(
                            decision.label,
                            action_label,
                            decision.reason,
                        )
                        deadline += waited
                        if approved is None:
                            return
                        if not approved:
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": call_id,
                                    "content": DECLINED_TEXT,
                                }
                            )
                            continue
                        note = APPROVED_TEXT
                    if not self._begin_step(action_label):
                        return
                    if self._stop_requested():
                        return
                    try:
                        window_id = decision.arguments.get("window_id")
                        if tool_name == "get_window_state":
                            self._seen_window = window_id
                        elif tool_name in WRITE_TOOLS and tool_name != "launch_app":
                            # An element_token binds to its own snapshot window; only
                            # fall back to the last seen window when still unknown.
                            if window_id is None:
                                resolve = getattr(
                                    policy, "action_window", None
                                )
                                if not callable(resolve):
                                    resolve = getattr(policy, "_action_window", None)
                                if callable(resolve):
                                    window_id = resolve(decision.arguments)
                            if window_id is None:
                                window_id = self._seen_window
                            if isinstance(window_id, int):
                                self._windows.add(window_id)
                        keep = None
                        if self._background and tool_name in WRITE_TOOLS:
                            front = front_window()
                            # A slow window can come forward after the hold has ended.
                            if front and front["window_id"] not in self._windows:
                                self._user_window = front
                            keep = self._user_window
                        arguments = decision.arguments
                        focus_error: Optional[str] = None
                        if tool_name in KEYBOARD_TOOLS and not self._background and isinstance(window_id, int):
                            arguments, focus_error = self._keys_in_front(
                                client, window_id, arguments
                            )
                        if focus_error is not None:
                            self._calls += 1
                            self._tool_names.append(tool_name)
                            self._loop.note_error()
                            self._complete_step(action_label)
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": call_id,
                                    "content": focus_error,
                                }
                            )
                            continue
                        result = client.call(tool_name, arguments)
                        if keep is not None:
                            self._keep_in_front(client, keep, tool_name == "launch_app")
                        if (
                            result.is_error
                            and not self._background
                            and FOREGROUND_HINT in result.text
                            and not self._stop_requested()
                        ):
                            if isinstance(window_id, int) and not _may_be_browser(
                                window_program(window_id)
                            ):
                                pid = self._known.get(window_id, (None, ""))[0]
                                if isinstance(pid, int):
                                    try:
                                        client.call(
                                            "bring_to_front",
                                            {"pid": pid, "window_id": window_id},
                                        )
                                    except Exception:
                                        pass
                            result = client.call(
                                tool_name,
                                {**decision.arguments, "delivery_mode": "foreground"},
                            )
                    except Exception as exc:
                        if self._stop_requested():
                            return
                        self._fail(TITLE_CALL_ERROR, exc)
                        return
                    if self._stop_requested():
                        return
                    self._calls += 1
                    self._launches += tool_name == "launch_app"
                    self._tool_names.append(tool_name)
                    if result.is_error:
                        self._loop.note_error()
                    else:
                        self._loop.note_success()
                    if tool_name in CHANGING_TOOLS and isinstance(window_id, int) and not result.is_error:
                        if window_id in self._written:
                            self._written.remove(window_id)
                        self._written.append(window_id)
                    if tool_name in WRITING_TOOLS and not result.is_error:
                        value = decision.arguments.get("text", decision.arguments.get("value"))
                        if isinstance(value, str):
                            self._typed.append(value[:MAX_PATH_CHARS])
                    if not (result.is_error and tool_name == "launch_app"):
                        policy.record(tool_name, decision.arguments)
                    self._complete_step(action_label)
                    if tool_name == "get_window_state" and not result.is_error:
                        policy.observe(result.text)
                    text = result.text if isinstance(result.text, str) else ""
                    if tool_name == "get_window_state" and not result.is_error:
                        text = _compact_tree(text)
                    loop_halt = self._track_loop(
                        tool_name, window_id, decision.arguments, result
                    )
                    opened = self._new_windows(tool_name == "launch_app" and not result.is_error)
                    if self._landed is not None and not self._background and not self._stop_requested():
                        # The user asked for this app: show it, not just open it behind their work.
                        window, pid = self._landed
                        try:
                            client.call("bring_to_front", {"pid": pid, "window_id": window})
                        except Exception:
                            pass
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": note + text[:MAX_TOOL_TEXT_CHARS] + opened,
                        }
                    )
                    if loop_halt == "halt":
                        if screenshot is not None:
                            _remove_older_screenshots(messages)
                            messages.append(screenshot)
                            screenshot = None
                        if not self._wrap_up(
                            messages, tools, tool_calls[index + 1:], None, TITLE_NO_PROGRESS
                        ):
                            return
                        screenshot = None
                        break
                    if loop_halt == "note":
                        pending_loop_note = True
                    raw_image = result.image
                    if (
                        isinstance(raw_image, (tuple, list))
                        and len(raw_image) == 2
                    ):
                        image = _prepare_image(raw_image[0], raw_image[1])
                        if image is not None:
                            mime, encoded = image
                            screenshot = (
                                {
                                    "role": "user",
                                    "content": [
                                        {
                                            "type": "text",
                                            "text": (
                                                "Screenshot of the window "
                                                f"after {tool_name}."
                                            ),
                                        },
                                        {
                                            "type": "image_url",
                                            "image_url": {
                                                "url": (
                                                    f"data:{mime};base64,"
                                                    f"{encoded}"
                                                ),
                                            },
                                        },
                                    ],
                                }
                            )
                if screenshot is not None:
                    _remove_older_screenshots(messages)
                    messages.append(screenshot)
                if pending_loop_note:
                    messages.append({"role": "user", "content": LOOP_NOTE_TEXT})
        except Exception as exc:
            if not self._stop_requested():
                self._fail(TITLE_UNEXPECTED, exc)
        finally:
            with self._lock:
                owned = client is not None and self._client is client
                if owned:
                    self._client = None
            if owned:
                try:
                    client.close()
                except Exception:
                    pass
