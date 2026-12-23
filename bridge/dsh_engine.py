"""Passport's task engine: DeepSeek Harness over ACP, with native computer use.

It runs the official DeepSeek Harness ACP profile over stdio and attaches its
native cua-mcp server through a small authenticated elicitation relay. Raw
model/tool data is never logged or used as progress text.
"""

from __future__ import annotations

import hmac
import json
import os
import queue
import re
import secrets
import shutil
import struct
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from bridge import sandbox_office
from bridge.dsh_profile import (
    APP_AS_NODE,
    ELICIT_NONCE_ENV,
    ELICIT_PORT_ENV,
    is_allowed,
    prepare_acp_profile,
    prepare_app_as_node,
    prepare_profile,
    remember_allowed,
)
from bridge.task_session import (
    MAX_NOTE_CHARS,
    NOTE_LABEL,
    NOTE_TEXT,
    TITLE_NOTE,
    TaskOutput,
    TaskUpdate,
    _label,
    _split_result,
)


CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200

REQUEST_TIMEOUT = 30.0
PROMPT_TIMEOUT = 600.0
CONFIRM_TIMEOUT = 300.0
# DeepSeek Harness gives up on a desktop call after 60 seconds, so a question that such a
# call waits for must end sooner. Otherwise its card blocks every later question.
APP_CONFIRM_TIMEOUT = 50.0
CLOSE_TIMEOUT = 5.0
CANCEL_TIMEOUT = 10.0
WRAP_UP_TIMEOUT = 45.0
HELP_TIMEOUT = 1800.0
MAX_STEP_CHARS = 80
MAX_CONFIRM_CHARS = 1200
MAX_HTTP_BODY = 64 * 1024

ALLOW_FOR_SESSION = "Allow for this session"
ALLOW_ALWAYS = "Always allow"
ELICITATION_NONCE_HEADER = "X-Passport-Nonce"

TITLE_DSH_STARTING = "Starting DeepSeek Harness"
TITLE_THINKING = "Thinking"
TITLE_CARRYING_ON = "Carrying on"
TITLE_DSH_STOPPED = "Nothing else will run."
TITLE_DSH_DONE = "Done"
TITLE_DSH_FAILED = "DeepSeek Harness couldn't finish"
TITLE_DSH_TIMEOUT = "Took too long"
TITLE_DSH_DENIED = "Not allowed"
TITLE_DSH_CANCELLED = "Task cancelled"
TITLE_DSH_UNCONFIRMED = "Couldn't confirm what changed"
TITLE_DSH_UNAVAILABLE = "DeepSeek Harness is not available"
DSH_DENIED_DETAIL = "The action was not allowed, so the task stopped."
DSH_UNANSWERED_DETAIL = "Nobody answered the question, so the task stopped. Ask again to go on."
DSH_CANCELLED_DETAIL = "The DeepSeek Harness task was cancelled before it finished."
DSH_FAILED_DETAIL = "DeepSeek Harness stopped before finishing."
DSH_TIMEOUT_DETAIL = "DeepSeek Harness did not finish in time."
DSH_UNCONFIRMED_DETAIL = "DeepSeek Harness finished without saying what it did."
DSH_UNAVAILABLE_DETAIL = "The DeepSeek Harness runtime could not be started."
TITLE_DSH_SIGN_IN = "Sign in to DeepSeek Harness first"
DSH_SIGN_IN_DETAIL = (
    "Open the DeepSeek Harness app and sign in, or add your DeepSeek API key there. "
    "Then ask again."
)
# How DeepSeek Harness says that it has no key, and that nobody is signed in.
_SIGNED_OUT_RE = re.compile(r"no API key for provider|Sign in to DeepSeek", re.IGNORECASE)
ACCOUNT_PROVIDER = "deepseek-account"
# How much the model thinks before every step. Work with files and the web is as good without.
# It has to be right from the start: DeepSeek refuses to begin with it in the middle of a task.
QUICK_EFFORT = "off"
EFFORT = "low"
# DeepSeek Harness otherwise has DeepSeek answer a whole question for each web search.
SEARCH_ENV = {"DSH_WEB_SEARCH_PROVIDER": "deepseek-search-api"}
TITLE_DSH_PERMISSION = "Allow this action?"
DSH_PERMISSION_DETAIL = "DeepSeek Harness didn't say what this action does."
DSH_PERMISSION_NOTE = "This allows one action, this time only."
APP_REMEMBERED_NOTE = (
    "If you allow it, Passport won't ask again. "
    "To reset this, open Advanced in the tray menu."
)
_APP_QUESTION_RE = re.compile(r"Allow computer use to .+ and control (.+)\?")
HELP_MARK = "NEED_USER:"
DSH_HELP_TEXT = (
    "Ask the user for help when something blocks the way that is theirs to handle: a "
    "sign-in, a CAPTCHA, a verification code, a company or security notice, terms to "
    "accept, a paywall, or a Windows permission window. Do not accept it for them, and do "
    "not go around it with a web search, a page fetch, a script or another site. Leave that "
    "window open, use no more tools, and reply with one line only: "
    f"{HELP_MARK} then what blocks you and what the user should do, in one or two short "
    "sentences. Leave out how to continue, because the user has a button for that. The user "
    "clears it and you carry on from there. "
    "Close ordinary cookie banners yourself by rejecting them."
)
DSH_CONTINUE_TEXT = (
    "The user pressed Continue, so what blocked you should be cleared. Look at the screen "
    "again and carry on with the task."
)
DSH_NO_HELP_DETAIL = "Nobody answered, so the task stopped. Ask again to go on."
DSH_WRAP_UP_TEXT = (
    "Time is up. Use no more tools. Reply now with what you found or finished so far, "
    "then say what is left to do."
)
DSH_PROMPT_PREFIX = (
    "For public web information, docs, prices and APIs that do not need the user's "
    "logged-in browser, use web_search and web_fetch first. Use the desktop MCP server's "
    "native computer-use tools (cua_run_code) for desktop apps and logged-in browser pages. "
    "Get a reference of the current screen first; use one dedicated working browser tab and "
    "respect preexisting tabs. Batch related observations and actions into one cua_run_code "
    "program instead of one small action per turn, and prefer getAccessibilityTree over "
    "screenshots when text suffices. Each program costs the user a wait of seconds, so when you "
    "know the next steps, write one program that finds each control by its name in a fresh tree, "
    "acts, waits for the change and prints what the window shows at the end. After an action, "
    "poll briefly (150-250 ms) for the UI change instead of a multi-second fixed sleep. "
    "The user must allow each app you look at, so leave apps alone that the request does not "
    "need. Open a program with cua.getApp, which starts it when it is not running. Never open a "
    "program, a file or a page from the shell or a script: windows cannot start there, and the "
    "user gets an error message. Do not control the mouse, the keyboard or other windows from "
    "there either. Do not save, submit, or "
    "change anything the user did not request, and keep to every limit the user sets. "
    "Never send, post, buy, pay, delete, accept terms, or install software or packages "
    "unless the user asked for exactly that. If an action is denied, do not "
    "switch to alternate tools; stop and report. Verify results before reporting. "
    "For Notepad, use setValue and read back the text to verify. "
    "Never look at or control Passport's own windows. "
    "On Windows, typing, pasting, key presses and clicks can report dispatched:true "
    "without reaching the app. After you type, read the field back from the "
    "accessibility tree. If the text did not arrive, try once more with a click on the "
    "field first; if it still did not arrive, stop and say the app did not accept the "
    "input, instead of trying other input methods. "
    "Start the final reply with the answer itself in one short sentence."
)

DSH_RULES_TEXT = (
    "This is the computer-use skill, complete and up to date. You have read it now, so do not "
    "load it again.\n<skill name=\"computer-use\">\n{}\n</skill>"
)
DSH_BACKGROUND_TEXT = (
    "The user keeps working on this computer meanwhile. Do not bring windows to the "
    "front or move the focus unless there is no other way."
)
DSH_DOCUMENT_TEXT = (
    "The active document matters only when the request is about it. Work on documents "
    "with Python scripts, not by clicking. Put finished files directly in "
    "the working folder, and scripts and other scratch files in its scratch subfolder. "
    "When the request is only about files or documents, leave the screen alone: do not "
    "look at windows or ask to use apps. "
    "Do what was asked and nothing more: no extra charts, sheets or restyling. "
    "Check the finished file once, by reading it back with Python, and fix real defects. "
    "Word and Excel can't run here, so a file can't be turned into a PDF or a picture: do "
    "not try, and do not look for another program that can. To fit a page, keep a document "
    "clearly shorter than the page. Store the result of each formula next to the formula, "
    "with XlsxWriter's value argument for instance. Only PowerPoint can run here, and it "
    "can export slides to check them. Script files (.ps1) are blocked, so use Python or a "
    "command. Nothing can be installed. "
    "Then reply with a short summary and the full path of the finished file."
)

UNSAFE_ENV_NAMES = frozenset(
    {
        "DSH_CUA_CONSENT",
        "DSH_CUA_WORKSPACE",
        "DSH_PERMISSION_MODE",
        "DSH_TOOLS_MODE",
        "DSH_SYSTEM_PROMPT",
    }
)

_RELAY_JS_TEMPLATE = r"""
const{spawn}=require('node:child_process');
const http=require('node:http');
const[command,...args]=process.argv.slice(1);
const port=__PORT__;
const nonce=__NONCE__;
const child=spawn(command,args,{stdio:['pipe','pipe','inherit'],windowsHide:true});
function writeChild(raw){try{child.stdin.write(raw)}catch(e){}}
function labelsOf(msg){
  const params=msg&&typeof msg==='object'&&msg.params&&typeof msg.params==='object'?msg.params:{};
  const schema=params.requestedSchema&&typeof params.requestedSchema==='object'?params.requestedSchema:{};
  const props=schema.properties&&typeof schema.properties==='object'?schema.properties:{};
  const dec=props.decision&&typeof props.decision==='object'?props.decision:{};
  const en=Array.isArray(dec.enum)?dec.enum.filter(x=>typeof x==='string'):[];
  return {params,schema,labels:en};
}
function ask(raw,msg){
  const info=labelsOf(msg);
  const params=info.params;
  const body=JSON.stringify({
    message:typeof params.message==='string'?params.message:'',
    requestedSchema:info.schema
  });
  const wait=res=>{
    let data='';res.setEncoding('utf8');
    res.on('data',c=>data+=c);
    res.on('end',()=>{
      let result={action:'decline'};
      try{
        const obj=JSON.parse(data);
        if(obj&&obj.action==='accept'&&obj.content&&info.labels.includes(obj.content.decision)){
          result={action:'accept',content:{decision:obj.content.decision}};
        }
      }catch(e){}
      writeChild(JSON.stringify({jsonrpc:'2.0',id:msg.id,result:result})+'\n');
    });
  };
  const req=http.request({
    host:'127.0.0.1',port:port,path:'/elicit',method:'POST',
    headers:{'Content-Type':'application/json','Content-Length':Buffer.byteLength(body),
      '__NONCE_HEADER__':nonce}
  },wait);
  req.on('error',()=>{writeChild(JSON.stringify({jsonrpc:'2.0',id:msg.id,result:{action:'decline'}})+'\n')});
  req.setTimeout(600000,()=>{try{req.destroy()}catch(e){};writeChild(JSON.stringify({jsonrpc:'2.0',id:msg.id,result:{action:'decline'}})+'\n')});
  req.end(body);
}
function outLine(line){
  if(!line.trim())return;
  let msg=null;try{msg=JSON.parse(line)}catch(e){}
  if(msg&&typeof msg==='object'&&msg.method==='elicitation/create'&&Object.prototype.hasOwnProperty.call(msg,'id')&&msg.id!==undefined){
    ask(line,msg);return;
  }
  try{process.stdout.write(line.endsWith('\n')?line:line+'\n')}catch(e){}
}
function inLine(line){
  if(!line.trim())return;
  let msg=null;try{msg=JSON.parse(line)}catch(e){}
  if(msg&&typeof msg==='object'&&msg.method==='initialize'){
    if(!msg.params||typeof msg.params!=='object')msg.params={};
    if(!msg.params.capabilities||typeof msg.params.capabilities!=='object')msg.params.capabilities={};
    msg.params.capabilities.elicitation={form:{}};
    writeChild(JSON.stringify(msg)+'\n');return;
  }
  writeChild(line.endsWith('\n')?line:line+'\n');
}
let ob='';child.stdout.setEncoding('utf8');
child.stdout.on('data',c=>{ob+=c;let i;while((i=ob.indexOf('\n'))>=0){outLine(ob.slice(0,i));ob=ob.slice(i+1);}});
child.stdout.on('end',()=>{if(ob)outLine(ob);});
let ib='';process.stdin.setEncoding('utf8');
process.stdin.on('data',c=>{ib+=c;let i;while((i=ib.indexOf('\n'))>=0){inLine(ib.slice(0,i));ib=ib.slice(i+1);}});
process.stdin.on('end',()=>{if(ib)inLine(ib);try{child.stdin.end()}catch(e){}});
process.stdin.on('error',()=>{});
process.stdout.on('error',()=>{});
child.on('exit',code=>{try{process.exit(code||0)}catch(e){}});
"""


@dataclass(frozen=True)
class DshRuntime:
    """Absolute paths for the bundled Node runtime and the dsh CLI entry.

    ``app`` is the desktop app's program. It is set when only that program can read the CLI,
    which then sits inside the app's archive.
    """

    node: str
    bin_path: str
    dsh_cmd: str = ""
    animator: str = ""
    app: str = ""

    def command(self, profile: str) -> Tuple[List[str], Dict[str, str]]:
        """The command that runs a profile, and what to add to its environment."""
        if not self.app:
            return [self.node, self.bin_path, "--profile", profile], {}
        command = [self.app, "--expose-internals", "-r", prepare_app_as_node()]
        return [*command, self.bin_path, "--profile", profile], {APP_AS_NODE: "1"}


def dsh_workspace() -> Path:
    """A dedicated stable per-user workspace outside the Passport repository."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    path = Path(base) / "Passport" / "dsh-workspace"
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def save_material(text: str, name: str = "selection") -> Path:
    """Put text that a task works with in a file, so that its request stays short.

    The text can be private, so what earlier tasks left is cleared after a day."""

    folder = dsh_workspace() / "material"
    folder.mkdir(exist_ok=True)
    for old in folder.iterdir():
        try:
            if time.time() - old.stat().st_mtime > 86400:
                old.unlink()
        except OSError:
            pass
    head = text.splitlines()[:5]
    table = len(head) > 1 and all("\t" in line for line in head)
    path = folder / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}-{name}.{'tsv' if table else 'txt'}"
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _resolve_dsh_cmd(preferred: Optional[str] = None) -> Optional[str]:
    candidates: List[Optional[str]] = [preferred, shutil.which("dsh")]
    localappdata = os.environ.get("LOCALAPPDATA")
    if localappdata:
        candidates.append(
            os.path.join(
                localappdata,
                "Programs",
                "DeepSeek Harness",
                "resources",
                "runtime",
                "cli",
                "bin",
                "dsh.cmd",
            )
        )
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        try:
            if os.path.isfile(candidate):
                return os.path.abspath(candidate)
        except OSError:
            continue
    return None


def _find_animator(localappdata: str) -> str:
    """The desktop app's program that draws the glow and the moving pointer, if it has one."""
    path = os.path.join(
        localappdata,
        "Programs",
        "DeepSeek Harness",
        "resources",
        "app.asar.unpacked",
        "dsh",
        "node_modules",
        "@deepseek-ai",
        "dsh-cua-animations",
        "native",
        "bin",
        "win32-x64",
        "dsh-cua-animator.exe",
    )
    return os.path.abspath(path) if os.path.isfile(path) else ""


_APP_CLI = os.path.join(
    "dsh", "node_modules", "@deepseek-ai", "dsh-desktop-host", "lib", "cli.js"
)


def find_dsh_runtime(
    preferred_cmd: Optional[str] = None,
    localappdata: Optional[str] = None,
) -> Optional[DshRuntime]:
    """Resolve bundled Node with the npm CLI, or with the one inside the desktop app."""
    base = localappdata or os.environ.get("LOCALAPPDATA")
    if not base:
        return None
    node = os.path.join(
        base,
        "Programs",
        "DeepSeek Harness",
        "resources",
        "runtime",
        "primary-runtime",
        "dependencies",
        "node",
        "bin",
        "node.exe",
    )
    try:
        if not os.path.isfile(node):
            return None
    except OSError:
        return None
    cmd = _resolve_dsh_cmd(preferred_cmd) or ""
    candidates: List[str] = []
    current = os.path.dirname(cmd)
    for _ in range(5 if cmd else 0):
        candidates.append(
            os.path.join(
                current, "node_modules", "@deepseek-ai", "dsh", "lib", "bin.js"
            )
        )
        candidates.append(
            os.path.join(current, "@deepseek-ai", "dsh", "lib", "bin.js")
        )
        parent = os.path.dirname(current)
        if not parent or parent == current:
            break
        current = parent
    for candidate in candidates:
        try:
            if os.path.isfile(candidate):
                return DshRuntime(
                    node=os.path.abspath(node),
                    bin_path=os.path.abspath(candidate),
                    dsh_cmd=cmd,
                    animator=_find_animator(base),
                )
        except OSError:
            continue
    home = os.path.abspath(os.path.join(base, "Programs", "DeepSeek Harness"))
    app = os.path.join(home, "DeepSeek Harness.exe")
    archive = os.path.join(home, "resources", "app.asar")
    if not (os.path.isfile(app) and os.path.isfile(archive)):
        return None
    return DshRuntime(
        node=os.path.abspath(node),
        bin_path=os.path.join(archive, _APP_CLI),
        dsh_cmd=cmd,
        animator=_find_animator(base),
        app=app,
    )


_RULES_FILE = ("dsh", "node_modules", "@deepseek-ai", "dsh-cua", "assets", "computer-use.md")
_RULES_LIMIT = 60_000


def _read_packed(archive: str, parts: Sequence[str]) -> str:
    """One text file out of the desktop app's archive (asar: a list of files, then the files)."""
    with open(archive, "rb") as file:
        _, header, _, size = struct.unpack("<4I", file.read(16))
        entry = json.loads(file.read(size))
        for part in parts:
            entry = entry["files"][part]
        if entry["size"] > _RULES_LIMIT:
            raise ValueError("too long")
        file.seek(8 + header + int(entry["offset"]))
        return file.read(entry["size"]).decode("utf-8")


def screen_rules(runtime: Any) -> str:
    """The rules that every task that looks at the screen has to read first, or "".

    DeepSeek Harness makes the model ask for them, which costs a trip to DeepSeek.
    """
    app = getattr(runtime, "app", "")
    if not app:
        return ""
    archive = os.path.join(os.path.dirname(app), "resources", "app.asar")
    try:
        return _read_packed(archive, _RULES_FILE).strip()
    except (OSError, ValueError, KeyError, TypeError, struct.error):
        return ""


_FILES_OR_WEB = re.compile(
    r"\b(?:files?|folders?|csv|markdown|txt|pdf|json|xlsx|docx|pptx|spreadsheet|workbook|presentation|slides|"
    r"(?:search|look\w*|find|check) (?:\S+ ){0,3}?(?:web|internet|online)|web ?search|research|berkas|cari di internet)\b"
    r"|\.(?:csv|md|txt|pdf|json|xlsx|docx|pptx|png|jpe?g)\b", re.I)
# Anything that may need a look at the screen, or that can't be taken back.
_SCREEN_OR_OTHERS = re.compile(
    r"\b(?:open(?:ed)?|launch|start|close|click|press|tap|type|select(?:ed)?|scroll|drag|apps?|applications?|programs?|"
    r"windows?|screen\w*|buttons?|menus?|tabs?|browser|chrome|edge|firefox|websites?|pages?|sites?|log ?in|sign|accounts?|"
    r"settings?|notepad|paint|calculator|word|excel|powerpoint|outlook|teams|whatsapp|discord|slack|spotify|e?mails?|"
    r"send|messages?|play|post|publish|upload|book|buy|order|pay|cart|forms?|fill|delete|remove|install|uninstall|"
    r"current|active|this|these|here|buka|klik|tekan|ketik|kirim|hapus|layar|jendela|aplikasi|ini)\b", re.I)


def only_files_or_web(goal: str) -> bool:
    """True when the words ask for work with files or the web, and surely nothing else."""
    return bool(_FILES_OR_WEB.search(goal)) and not _SCREEN_OR_OTHERS.search(goal)


def task_brief(
    goal: str, workbench: Any = None, background: bool = False, rules: str = ""
) -> str:
    """The user's request with what Passport knows about files, skills and focus."""
    parts = [DSH_PROMPT_PREFIX, DSH_HELP_TEXT]
    if rules:
        parts.insert(0, DSH_RULES_TEXT.format(rules))
    if background:
        parts.append(DSH_BACKGROUND_TEXT)
    if workbench is not None:
        lines = [
            "For files and Office documents:",
            *workbench.document_lines(),
            DSH_DOCUMENT_TEXT,
        ]
        if workbench.python_exe:
            lines.append("Python with the Office libraries: %s" % workbench.python_exe)
        if workbench.drawio_exe:
            lines.append(
                "draw.io: %s. It can't start from the shell without the user's permission, so "
                "use it only when the user wants a picture file." % workbench.drawio_exe
            )
        skill = workbench.selected_skill()
        if skill:
            lines.append("Follow this skill for this request: %s" % skill)
        skills = workbench.skill_lines()
        if skills:
            lines.append(
                "Skills are in: %s\\<name>\\SKILL.md. Read that file before you use one."
                % workbench.skills_dir
            )
            lines.extend(skills)
        parts.append("\n".join(lines))
    parts.append(f"The user's request:\n{goal}")
    return "\n\n".join(parts)


def build_relay_js(port: int, nonce: str) -> str:
    """Compact Node -e relay that adds form elicitation to cua-mcp."""
    return (
        _RELAY_JS_TEMPLATE.replace("__PORT__", str(int(port)))
        .replace("__NONCE__", json.dumps(str(nonce)))
        .replace("__NONCE_HEADER__", ELICITATION_NONCE_HEADER)
        .strip()
    )


def _labels_from_schema(schema: Any) -> List[str]:
    if not isinstance(schema, dict):
        return []
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return []
    decision = properties.get("decision")
    if not isinstance(decision, dict):
        return []
    enum = decision.get("enum")
    if not isinstance(enum, list):
        return []
    return [item for item in enum if isinstance(item, str)]


class ElicitationServer:
    """Authenticated loopback endpoint for one run's MCP elicitation questions."""

    def __init__(
        self,
        ask: Callable[[str, List[str]], Optional[bool]],
        on_denied: Optional[Callable[[], None]] = None,
    ) -> None:
        self._ask = ask
        self._on_denied = on_denied
        self.nonce = secrets.token_urlsafe(32)
        self.port: Optional[int] = None
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        self._lock = threading.Lock()

    @property
    def url(self) -> str:
        if self.port is None:
            raise RuntimeError("elicitation server is not started")
        return f"http://127.0.0.1:{self.port}/elicit"

    def start(self) -> None:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return None

            def _reply(self, status: int, payload: Dict[str, Any]) -> None:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, OSError, ValueError):
                    pass

            def do_POST(self) -> None:
                # Read the body before any refusal: with unread bytes left in the
                # socket, Windows resets the connection and the answer is lost.
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    length = 0
                try:
                    raw = self.rfile.read(max(0, min(length, MAX_HTTP_BODY + 1)))
                except OSError:
                    return
                if self.path.rstrip("/") != "/elicit":
                    self._reply(404, {"action": "decline"})
                    return
                try:
                    peer = self.client_address[0]
                except Exception:
                    peer = ""
                if peer not in ("127.0.0.1", "::1"):
                    self._reply(403, {"action": "decline"})
                    return
                supplied = self.headers.get(ELICITATION_NONCE_HEADER)
                if not isinstance(supplied, str) or not hmac.compare_digest(
                    supplied, owner.nonce
                ):
                    self._reply(403, {"action": "decline"})
                    return
                if owner._closed:
                    self._reply(503, {"action": "decline"})
                    return
                if length <= 0 or length > MAX_HTTP_BODY:
                    self._reply(400, {"action": "decline"})
                    return
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError, OSError):
                    self._reply(400, {"action": "decline"})
                    return
                if not isinstance(payload, dict):
                    self._reply(400, {"action": "decline"})
                    return
                message = payload.get("message")
                if not isinstance(message, str):
                    message = ""
                labels = _labels_from_schema(payload.get("requestedSchema"))
                try:
                    decision = owner._ask(message, labels)
                except Exception:
                    decision = False
                allow = next(
                    (label for label in (ALLOW_ALWAYS, ALLOW_FOR_SESSION) if label in labels),
                    None,
                )
                if decision is True and allow is not None:
                    self._reply(200, {"action": "accept", "content": {"decision": allow}})
                    return
                self._reply(200, {"action": "decline"})
                if decision is not None:
                    callback = owner._on_denied
                    if callable(callback):
                        try:
                            callback()
                        except Exception:
                            pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        server.allow_reuse_address = True
        server.timeout = 0.05

        def serve() -> None:
            while not self._closed:
                try:
                    server.handle_request()
                except Exception:
                    break

        thread = threading.Thread(
            target=serve,
            name="dsh-elicitation-server",
            daemon=True,
        )
        self._server = server
        self.port = int(server.server_address[1])
        self._thread = thread
        thread.start()

    def stop(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
        if server is not None:
            try:
                server.server_close()
            except Exception:
                pass
        if (
            thread is not None
            and thread is not threading.current_thread()
        ):
            try:
                thread.join(timeout=1.0)
            except Exception:
                pass


def _sanitized_env() -> Dict[str, str]:
    env = dict(os.environ)
    for key in list(env):
        upper = key.upper()
        if upper in UNSAFE_ENV_NAMES or upper.startswith("DSH_CUA_"):
            env.pop(key, None)
    return {**SEARCH_ENV, **env}


def _sanitize_ui_text(value: Any, limit: int = MAX_CONFIRM_CHARS) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = "".join(
        ch if ch.isprintable() or ch in ("\n", "\t") else " " for ch in value
    ).strip()
    if len(cleaned) > limit:
        cleaned = cleaned[: max(0, limit - 1)].rstrip() + "\u2026"
    return cleaned


def _dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _tool_label(update: Dict[str, Any]) -> str:
    """The agent's own one-line description of an action, or a generic label."""
    described = " ".join(
        _sanitize_ui_text(_dict(update.get("rawInput")).get("description")).split()
    )
    if described:
        return _sanitize_ui_text(described, MAX_STEP_CHARS)
    title = str(update.get("title") or "")
    if title.endswith(("skill", "cua_get_api_reference")):
        return "Getting ready"
    if "cua_run_code" in title or title.startswith("mcp__desktop__"):
        return "Using the computer"
    kind = update.get("kind")
    if isinstance(kind, str):
        lowered = kind.strip().lower()
        if lowered in ("execute", "run", "bash", "shell", "command"):
            return "Running a command"
        if lowered in ("read", "read_file"):
            return "Reading a file"
        if lowered in ("edit", "write", "delete", "move", "change"):
            return "Changing a file"
        if lowered in ("search", "grep", "find"):
            return "Searching"
        if lowered in ("fetch", "web"):
            return "Fetching a page"
    return "Using the computer"


def _permission_detail(call: Dict[str, Any]) -> str:
    """What an action does and why it needs permission, in the agent's own words."""
    given = _dict(call.get("rawInput"))
    said = [
        " ".join(_sanitize_ui_text(given.get(name)).split())
        for name in ("description", "justification")
    ]
    said = [text if text.endswith((".", "?", "!")) else text + "." for text in said if text]
    return "\n\n".join((" ".join(said) or DSH_PERMISSION_DETAIL, DSH_PERMISSION_NOTE))


def _account_model(options: Any) -> str:
    """The first model DeepSeek Harness offers through its account. None when signed out."""
    for option in options if isinstance(options, list) else []:
        if _dict(option).get("id") != "model":
            continue
        for group in option.get("options") or []:
            if _dict(group).get("group") == ACCOUNT_PROVIDER:
                for model in group.get("options") or []:
                    return str(_dict(model).get("value") or "")
    return ""


class _AbortRun(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class DshWarmHost:
    """One live initialized ACP subprocess reused across tasks and follow-ups.

    The host owns the process, its reader/drain threads, its elicitation server and the
    runtime/workspace key. A runner borrows the process for one turn and gives it back on a
    clean end_turn; any other ending kills and discards it. An idle timer closes the process
    when it is left unused.
    """

    def __init__(
        self,
        *,
        idle_timeout: float = 300.0,
        close_timeout: float = CLOSE_TIMEOUT,
        request_timeout: float = REQUEST_TIMEOUT,
        clock: Optional[Callable[[], float]] = None,
        popen: Any = None,
    ) -> None:
        self._idle_timeout = float(idle_timeout)
        self._close_timeout = float(close_timeout)
        self._request_timeout = float(request_timeout)
        self._clock = clock if callable(clock) else time.monotonic
        self._popen = popen
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._process: Any = None
        self._reader_thread: Optional[threading.Thread] = None
        self._drain_thread: Optional[threading.Thread] = None
        self._line_queue: "queue.Queue[Any]" = queue.Queue()
        self._elicitation: Optional[ElicitationServer] = None
        self._runtime: Optional[DshRuntime] = None
        self._workspace: Optional[str] = None
        self._profile: Optional[str] = None
        self._initialized = False
        self._active_runner: Optional["DshTaskRunner"] = None
        self._idle_timer: Optional[threading.Timer] = None
        self.use_account_model = False
        self._active_sessions: set = set()
        self._next_id = 0

    def has_session(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._active_sessions

    def remember_session(self, session_id: str) -> None:
        with self._lock:
            self._active_sessions.add(session_id)

    @property
    def running(self) -> bool:
        with self._lock:
            return self._process is not None and self._initialized

    def _matches(self, runtime: DshRuntime, workspace: str) -> bool:
        with self._lock:
            return (
                self._process is not None
                and self._initialized
                and self._runtime == runtime
                and self._workspace == workspace
            )

    def _cancel_idle(self) -> None:
        with self._lock:
            timer = self._idle_timer
            self._idle_timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def _arm_idle(self) -> None:
        self._cancel_idle()
        if self._idle_timeout <= 0:
            return
        timer = threading.Timer(self._idle_timeout, self._on_idle)
        timer.daemon = True
        with self._lock:
            self._idle_timer = timer
        try:
            timer.start()
        except Exception:
            pass

    def _on_idle(self) -> None:
        with self._lock:
            busy = self._active_runner is not None
            self._idle_timer = None
        if busy:
            return
        self.close()

    def _next_request_id(self) -> int:
        with self._lock:
            self._next_id += 1
            return self._next_id

    def _write(self, message: Dict[str, Any]) -> bool:
        process = self._process
        if process is None:
            return False
        line = json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            try:
                process.stdin.write(line)
                process.stdin.flush()
                return True
            except (BrokenPipeError, OSError, ValueError, AttributeError):
                return False

    def _reader(self, stdout: Any) -> None:
        try:
            for line in stdout:
                self._line_queue.put(line)
        except Exception:
            pass
        finally:
            self._line_queue.put(None)

    @staticmethod
    def _drain(stderr: Any) -> None:
        try:
            for _ in stderr:
                pass
        except Exception:
            pass

    def _start_io_threads(self, process: Any) -> None:
        stdout = getattr(process, "stdout", None)
        stderr = getattr(process, "stderr", None)
        if stdout is not None:
            thread = threading.Thread(
                target=self._reader,
                args=(stdout,),
                name="dsh-warm-stdout-reader",
                daemon=True,
            )
            thread.start()
            self._reader_thread = thread
        if stderr is not None:
            thread = threading.Thread(
                target=self._drain,
                args=(stderr,),
                name="dsh-warm-stderr-drain",
                daemon=True,
            )
            thread.start()
            self._drain_thread = thread

    def _kill_tree(self, process: Any) -> None:
        DshTaskRunner._kill_tree_default(process)

    def _close_process(self, process: Any, *, kill: bool) -> bool:
        if process is None:
            return True
        if kill:
            try:
                self._kill_tree(process)
            except Exception:
                pass
            return False
        stdin = getattr(process, "stdin", None)
        if stdin is not None:
            try:
                stdin.close()
            except Exception:
                pass
        try:
            process.wait(timeout=self._close_timeout)
            return True
        except Exception:
            try:
                self._kill_tree(process)
            except Exception:
                pass
            return False

    def _ask(self, message: str, labels: List[str]) -> Optional[bool]:
        with self._lock:
            runner = self._active_runner
        if runner is None:
            return None
        return runner._elicitation_question(message, labels)

    def _on_denied(self) -> None:
        with self._lock:
            runner = self._active_runner
        if runner is None:
            return
        try:
            runner._on_elicitation_denied()
        except Exception:
            pass

    def _start_elicitation(self) -> ElicitationServer:
        server = ElicitationServer(ask=self._ask, on_denied=self._on_denied)
        server.start()
        with self._lock:
            self._elicitation = server
        return server

    def _initialize(self, deadline: float) -> None:
        req_id = self._next_request_id()
        if not self._write(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "initialize",
                "params": {"protocolVersion": 1, "clientCapabilities": {}},
            }
        ):
            raise _AbortRun("failed")
        limit = self._clock() + self._request_timeout
        while True:
            remaining = limit - self._clock()
            if remaining <= 0:
                raise _AbortRun("failed")
            try:
                line = self._line_queue.get(timeout=min(remaining, 0.05))
            except queue.Empty:
                continue
            if line is None:
                raise _AbortRun("failed")
            if isinstance(line, bytes):
                line = line.decode("utf-8", "replace")
            if not isinstance(line, str) or not line.strip():
                continue
            try:
                message = json.loads(line.strip())
            except (ValueError, TypeError):
                continue
            if not isinstance(message, dict):
                continue
            if "method" in message:
                continue
            if message.get("id") != req_id:
                continue
            if "error" in message:
                raise _AbortRun("failed")
            return

    def _spawn(self, runtime: DshRuntime, workspace: str, profile: str, server: ElicitationServer) -> Any:
        cmd, env = runtime.command(profile)
        child_env = {
            **_sanitized_env(),
            **env,
            ELICIT_PORT_ENV: str(server.port or 0),
            ELICIT_NONCE_ENV: server.nonce,
        }
        kwargs: Dict[str, Any] = {
            "cwd": workspace,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "env": child_env,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW
        popen = self._popen if callable(self._popen) else subprocess.Popen
        return popen(cmd, **kwargs)

    def acquire(
        self,
        runtime: DshRuntime,
        workspace: str,
        profile: str,
        runner: "DshTaskRunner",
        deadline: float,
    ) -> Tuple[Any, "queue.Queue[Any]", ElicitationServer]:
        """Return a live initialized process for this runtime/workspace, spawning if needed."""
        self._cancel_idle()
        with self._lock:
            process = self._process
            alive = True
            if process is not None:
                try:
                    alive = process.poll() is None
                except Exception:
                    alive = False
            reuse = (
                process is not None
                and alive
                and self._initialized
                and self._runtime == runtime
                and self._workspace == workspace
                and self._elicitation is not None
            )
        if reuse:
            with self._lock:
                line_queue = self._line_queue
                server = self._elicitation
                self._active_runner = runner
            # Drop any lines left over from the previous turn so they cannot seed this one.
            while True:
                try:
                    line_queue.get_nowait()
                except queue.Empty:
                    break
            return process, line_queue, server
        self._discard()
        server = self._start_elicitation()
        process = self._spawn(runtime, workspace, profile, server)
        with self._lock:
            self._process = process
            self._line_queue = queue.Queue()
            self._elicitation = server
            self._runtime = runtime
            self._workspace = workspace
            self._profile = profile
            self._initialized = False
            self._active_runner = runner
        self._start_io_threads(process)
        self._initialize(deadline)
        with self._lock:
            self._initialized = True
            line_queue = self._line_queue
        return process, line_queue, server

    def release(self, runner: "DshTaskRunner") -> None:
        """The turn ended cleanly: keep the process for the next turn."""
        with self._lock:
            if self._active_runner is runner:
                self._active_runner = None
        self._arm_idle()

    def discard(self, runner: "DshTaskRunner") -> None:
        """The turn ended badly: kill and drop the process, but only if it is still this
        runner's turn. A stopped runner's late finally-side discard must not kill a process
        that a newer runner has already acquired."""
        with self._lock:
            if self._active_runner is not runner:
                return
            self._active_runner = None
        self._discard()

    def _discard(self, *, graceful: bool = False) -> None:
        with self._lock:
            process = self._process
            server = self._elicitation
            reader = self._reader_thread
            drain = self._drain_thread
            self._process = None
            self._elicitation = None
            self._reader_thread = None
            self._drain_thread = None
            self._initialized = False
            self._runtime = None
            self._workspace = None
            self._profile = None
            self._active_sessions.clear()
        if process is not None:
            self._close_process(process, kill=not graceful)
        if server is not None:
            try:
                server.stop()
            except Exception:
                pass
        for thread in (reader, drain):
            if thread is not None and thread is not threading.current_thread():
                try:
                    thread.join(timeout=1.0)
                except Exception:
                    pass

    def close(self) -> None:
        self._cancel_idle()
        with self._lock:
            self._active_runner = None
        self._discard(graceful=True)


class DshTaskRunner:
    """One foreground Passport task run through DeepSeek Harness ACP."""

    def __init__(
        self,
        goal: str,
        *,
        on_update: Callable[[TaskUpdate], None],
        runtime: Optional[DshRuntime] = None,
        resume_session_id: Optional[str] = None,
        background: bool = False,
        workbench: Any = None,
        on_session: Optional[Callable[[str], None]] = None,
        on_session_reset: Optional[Callable[[], None]] = None,
        popen: Any = None,
        workspace: Optional[Any] = None,
        timeout: float = PROMPT_TIMEOUT,
        request_timeout: float = REQUEST_TIMEOUT,
        confirm_timeout: float = CONFIRM_TIMEOUT,
        close_timeout: float = CLOSE_TIMEOUT,
        help_timeout: float = HELP_TIMEOUT,
        clock: Optional[Callable[[], float]] = None,
        host: Optional["DshWarmHost"] = None,
    ) -> None:
        self._goal = str(goal)
        self._on_update = on_update
        self._runtime = runtime
        self._resume_session_id = (
            resume_session_id.strip()
            if isinstance(resume_session_id, str) and resume_session_id.strip()
            else None
        )
        self._background = bool(background)
        self._workbench = workbench
        self._on_session = on_session
        self._on_session_reset = on_session_reset
        self._popen = popen
        self._workspace = workspace
        self._timeout = float(timeout)
        self._request_timeout = float(request_timeout)
        self._confirm_timeout = float(confirm_timeout)
        self._close_timeout = float(close_timeout)
        self._help_timeout = float(help_timeout)
        self._clock = clock if callable(clock) else time.monotonic
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._confirm_lock = threading.Lock()
        self._stopped = False
        self._started = False
        self._final_emitted = False
        self._thread: Optional[threading.Thread] = None
        self._process: Any = None
        self._reader_thread: Optional[threading.Thread] = None
        self._drain_thread: Optional[threading.Thread] = None
        self._line_queue: "queue.Queue[Any]" = queue.Queue()
        self._confirm_event: Optional[threading.Event] = None
        self._confirm_decision: Optional[bool] = None
        self._next_id = 0
        self._session_id = self._resume_session_id
        self._account_model = ""
        self._completed: List[str] = []
        # The actions in progress, so that a permission card can say what it is about.
        self._open_calls: Dict[str, Dict[str, Any]] = {}
        self._active_label: Optional[str] = None
        self._notes: List[str] = []
        self._takes_notes = True
        self._out_of_time = False
        self._confirm_started: Optional[float] = None
        self._confirm_seconds = 0.0
        self._calls = 0
        self._assistant_parts: List[str] = []
        self._denied = False
        self._unanswered = False
        self._reset_notified = False
        self._help_event: Optional[threading.Event] = None
        self._elicitation: Optional[ElicitationServer] = None
        self._host = host if (host is not None and popen is None) else None
        self._warm = False
        self._warm_clean = False

    def _invoke_callback(self, update: TaskUpdate) -> None:
        try:
            self._on_update(update)
        except Exception:
            pass

    @property
    def session_id(self) -> Optional[str]:
        return self._session_id

    def _steps_locked(self) -> Tuple[Tuple[str, bool], ...]:
        steps = [(label, True) for label in self._completed]
        if self._active_label is not None:
            steps.append((self._active_label, False))
        return tuple(steps)

    def _complete_step_locked(self) -> None:
        label, self._active_label = self._active_label, None
        if label is not None and (not self._completed or self._completed[-1] != label):
            self._completed.append(label)

    def _work_clock(self) -> float:
        """Time spent working. It stands still while the user decides on a prompt."""
        with self._lock:
            now = self._clock()
            waiting = 0.0 if self._confirm_started is None else now - self._confirm_started
            return now - self._confirm_seconds - waiting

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
                name="dsh-task-runner",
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
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def approve(self, allowed: bool) -> None:
        with self._lock:
            event = self._confirm_event
            if self._stopped or self._final_emitted or event is None or event.is_set():
                return
            self._confirm_decision = bool(allowed)
            event.set()

    def add_note(self, text: str) -> bool:
        """The user said more while the task runs. False once it stopped listening."""
        note = " ".join(str(text).split())[:MAX_NOTE_CHARS]
        if not note:
            return False
        with self._lock:
            if self._stopped or self._final_emitted or self._denied or not self._takes_notes:
                return False
            self._notes.append(note)
            self._complete_step_locked()
            self._completed.append(NOTE_LABEL.format(note))
            if self._confirm_event is None:
                self._invoke_callback(
                    TaskUpdate("working", TITLE_NOTE, self._steps_locked())
                )
            if self._help_event is not None:
                self._help_event.set()
        return True

    def resume(self) -> None:
        """The user cleared what blocked the task and pressed Continue."""
        with self._lock:
            if self._help_event is not None:
                self._help_event.set()

    def _notify_reset(self) -> None:
        with self._lock:
            if self._reset_notified:
                return
            self._reset_notified = True
            callback = self._on_session_reset
        if callable(callback):
            try:
                callback()
            except Exception:
                pass

    def _notify_session(self, session_id: str) -> None:
        if not isinstance(session_id, str) or not session_id:
            return
        with self._lock:
            if self._stopped or self._final_emitted:
                return
            self._session_id = session_id
            callback = self._on_session
            if callable(callback):
                try:
                    callback(session_id)
                except Exception:
                    pass

    @staticmethod
    def _kill_tree_default(process: Any) -> None:
        pid = getattr(process, "pid", None)
        if os.name == "nt" and isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=CREATE_NO_WINDOW,
                    timeout=5.0,
                    check=False,
                )
            except Exception:
                pass
        try:
            process.terminate()
        except Exception:
            pass
        try:
            process.kill()
        except Exception:
            pass

    def _kill_tree(self, process: Any) -> None:
        self._kill_tree_default(process)

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            event = self._confirm_event
            if event is not None:
                event.set()
            if self._help_event is not None:
                self._help_event.set()
            process = self._process
            should_emit = not self._final_emitted
            if should_emit:
                self._final_emitted = True
                steps = self._steps_locked()
            else:
                steps = self._steps_locked()
            server = self._elicitation
            warm_host = self._host if self._warm else None
        if warm_host is not None:
            try:
                warm_host.discard(self)
            except Exception:
                pass
        else:
            if server is not None:
                try:
                    server.stop()
                except Exception:
                    pass
            if process is not None:
                try:
                    self._kill_tree(process)
                except Exception:
                    pass
        self._notify_reset()
        if should_emit:
            self._invoke_callback(
                TaskUpdate("stopped", TITLE_DSH_STOPPED, steps)
            )

    def _emit_working(self, title: str, steps: Tuple[Tuple[str, bool], ...]) -> None:
        with self._lock:
            if self._stopped or self._final_emitted:
                return
            self._invoke_callback(TaskUpdate("working", title, steps))

    def _emit_starting(self) -> None:
        self._emit_working(
            TITLE_DSH_STARTING,
            ((TITLE_DSH_STARTING, False),),
        )

    def _begin_step(self, label: str) -> None:
        with self._lock:
            if self._stopped or self._final_emitted:
                return
            self._complete_step_locked()
            self._active_label = label
            self._invoke_callback(TaskUpdate("working", label, self._steps_locked()))

    def _emit_resumed(self) -> None:
        """The user allowed an action: show the work again without waiting for news."""
        self._emit_working(self._active_label or TITLE_THINKING, self._steps_locked())

    def _ask_confirmation(
        self, title: str, detail: str, timeout: Optional[float] = None
    ) -> Optional[bool]:
        limit = self._confirm_timeout if timeout is None else timeout
        with self._confirm_lock:
            event = threading.Event()
            with self._lock:
                if self._stopped or self._final_emitted:
                    return None
                if self._denied:
                    return False
                self._confirm_event = event
                self._confirm_decision = None
                self._confirm_started = self._clock()
                self._invoke_callback(
                    TaskUpdate("confirm", title, self._steps_locked(), detail)
                )
            wait_started = self._clock()
            while True:
                if self._stopped or self._final_emitted or self._denied:
                    break
                remaining = limit - (self._clock() - wait_started)
                if remaining <= 0:
                    break
                if event.wait(min(remaining, 0.05)):
                    break
            with self._lock:
                if self._confirm_event is event:
                    self._confirm_event = None
                self._confirm_seconds += self._clock() - self._confirm_started
                self._confirm_started = None
                decision = self._confirm_decision
                self._confirm_decision = None
                stopped = self._stopped or self._final_emitted
                denied = self._denied
            if stopped:
                return None
            if denied:
                return False
            if decision is None:
                self._unanswered = True
                return False
            return bool(decision)

    def _write(self, message: Dict[str, Any]) -> bool:
        process = self._process
        if process is None:
            return False
        line = json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            try:
                process.stdin.write(line)
                process.stdin.flush()
                return True
            except (BrokenPipeError, OSError, ValueError, AttributeError):
                return False

    def _next_request_id(self) -> int:
        if self._warm and self._host is not None:
            return self._host._next_request_id()
        with self._lock:
            self._next_id += 1
            return self._next_id

    def _request(self, method: str, params: Dict[str, Any]) -> int:
        req_id = self._next_request_id()
        if not self._write(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": params,
            }
        ):
            raise _AbortRun("failed")
        return req_id

    def _reader(self, stdout: Any) -> None:
        try:
            for line in stdout:
                self._line_queue.put(line)
        except Exception:
            pass
        finally:
            self._line_queue.put(None)

    @staticmethod
    def _drain(stderr: Any) -> None:
        try:
            for _ in stderr:
                pass
        except Exception:
            pass

    def _start_io_threads(self, process: Any) -> None:
        stdout = getattr(process, "stdout", None)
        stderr = getattr(process, "stderr", None)
        if stdout is not None:
            thread = threading.Thread(
                target=self._reader,
                args=(stdout,),
                name="dsh-stdout-reader",
                daemon=True,
            )
            thread.start()
            self._reader_thread = thread
        if stderr is not None:
            thread = threading.Thread(
                target=self._drain,
                args=(stderr,),
                name="dsh-stderr-drain",
                daemon=True,
            )
            thread.start()
            self._drain_thread = thread

    def _handle_permission(self, message: Dict[str, Any]) -> None:
        params = _dict(message.get("params"))
        options = params.get("options")
        allow_id: Optional[str] = None
        if isinstance(options, list):
            for option in options:
                if not isinstance(option, dict):
                    continue
                option_id = option.get("optionId")
                if not isinstance(option_id, str) or not option_id:
                    continue
                kind = option.get("kind")
                if kind == "allow_once" or (
                    kind is None
                    and option_id.strip().lower() in ("allow-once", "allow_once")
                ):
                    allow_id = option_id
                    break
        request = _dict(params.get("toolCall"))
        call = self._open_calls.get(str(request.get("toolCallId")), {})
        said = {**_dict(call.get("rawInput")), **_dict(request.get("rawInput"))}
        decision = self._ask_confirmation(
            TITLE_DSH_PERMISSION, _permission_detail({"rawInput": said})
        )
        if decision is None:
            if self._stopped or self._final_emitted:
                raise _AbortRun("stopped")
            with self._lock:
                if self._denied:
                    raise _AbortRun("denied")
            raise _AbortRun("stopped")
        if decision is True and allow_id is not None:
            self._write(
                {
                    "jsonrpc": "2.0",
                    "id": message.get("id"),
                    "result": {
                        "outcome": {
                            "outcome": "selected",
                            "optionId": allow_id,
                        }
                    },
                }
            )
            self._emit_resumed()
            return
        self._write(
            {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "result": {"outcome": {"outcome": "cancelled"}},
            }
        )
        with self._lock:
            if self._stopped or self._final_emitted:
                raise _AbortRun("stopped")
            self._denied = True
        raise _AbortRun("denied")

    def _handle_agent_request(
        self, message: Dict[str, Any]
    ) -> None:
        method = message.get("method")
        if method == "session/request_permission":
            self._handle_permission(message)
            return
        self._write(
            {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "error": {"code": -32601, "message": "Method not found"},
            }
        )

    def _handle_update(self, params: Any) -> None:
        if not isinstance(params, dict):
            return
        session_id = params.get("sessionId")
        if isinstance(session_id, str) and session_id != self._session_id:
            return
        update = params.get("update")
        if not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content")
            if isinstance(content, dict):
                text = content.get("text")
                if isinstance(text, str):
                    with self._lock:
                        self._assistant_parts.append(text)
            elif isinstance(content, str):
                with self._lock:
                    self._assistant_parts.append(content)
        elif kind == "agent_thought_chunk":
            with self._lock:
                started = bool(self._completed) or self._active_label is not None
            if not started:
                self._emit_working(TITLE_THINKING, ())
        elif kind == "tool_call":
            with self._lock:
                self._calls += 1
                # Only what is said after the last action is the answer.
                self._assistant_parts = []
            self._open_calls[str(update.get("toolCallId"))] = update
            self._begin_step(_tool_label(update))
        elif kind == "tool_call_update" and update.get("status") in ("completed", "failed"):
            self._open_calls.pop(str(update.get("toolCallId")), None)
            with self._lock:
                self._complete_step_locked()
        elif kind == "tool_call_update" and update.get("rawInput"):
            call = self._open_calls.setdefault(str(update.get("toolCallId")), {})
            call["rawInput"] = {**_dict(call.get("rawInput")), **_dict(update.get("rawInput"))}

    def _cancel_turn(self) -> None:
        self._write(
            {
                "jsonrpc": "2.0",
                "method": "session/cancel",
                "params": {"sessionId": self._session_id},
            }
        )

    def _wait_response(
        self, req_id: int, deadline: float, *, yields_to_notes: bool = False
    ) -> Dict[str, Any]:
        while True:
            with self._lock:
                if self._stopped:
                    raise _AbortRun("stopped")
                if self._denied:
                    raise _AbortRun("denied")
                interrupt = (
                    yields_to_notes and bool(self._notes) and self._confirm_event is None
                )
            if interrupt:
                yields_to_notes = False
                self._cancel_turn()
                deadline = max(deadline, self._work_clock() + CANCEL_TIMEOUT)
            remaining = deadline - self._work_clock()
            if remaining <= 0:
                raise _AbortRun("timeout")
            try:
                line = self._line_queue.get(timeout=min(remaining, 0.05))
            except queue.Empty:
                continue
            if line is None:
                with self._lock:
                    if self._stopped:
                        raise _AbortRun("stopped")
                    if self._denied:
                        raise _AbortRun("denied")
                raise _AbortRun("failed")
            if isinstance(line, bytes):
                line = line.decode("utf-8", "replace")
            if not isinstance(line, str):
                continue
            stripped = line.strip()
            if not stripped:
                continue
            try:
                message = json.loads(stripped)
            except (ValueError, TypeError):
                continue
            if not isinstance(message, dict):
                continue
            if "method" in message:
                if message.get("method") == "session/update":
                    self._handle_update(message.get("params"))
                    continue
                if "id" in message:
                    self._handle_agent_request(message)
                continue
            if message.get("id") != req_id:
                continue
            if "error" in message:
                error = str(_dict(message["error"]).get("message"))
                raise _AbortRun("signed out" if _SIGNED_OUT_RE.search(error) else "failed")
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def _request_wait(
        self, method: str, params: Dict[str, Any], deadline: float
    ) -> Dict[str, Any]:
        req_id = self._request(method, params)
        limit = min(deadline, self._work_clock() + self._request_timeout)
        return self._wait_response(req_id, limit)

    def _initialize(self, deadline: float) -> None:
        self._request_wait(
            "initialize",
            {"protocolVersion": 1, "clientCapabilities": {}},
            deadline,
        )

    def _workspace_path(self) -> str:
        if self._workspace is None:
            path = dsh_workspace()
        else:
            path = Path(self._workspace)
            path.mkdir(parents=True, exist_ok=True)
        return str(Path(path).resolve())

    def _session_params(
        self,
        workspace: str,
        relay_js: str,
        runtime: DshRuntime,
        profile: Optional[str] = None,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"cwd": workspace}
        if profile:
            # Single-process ACP profile: the harness runs computer use in-process, so no
            # relay and no MCP server. The elicitation server is reached through the child env.
            params["mcpServers"] = []
        else:
            command, env = runtime.command(prepare_profile(runtime.animator))
            params["mcpServers"] = [
                {
                    "name": "desktop",
                    "command": runtime.node,
                    "args": ["-e", relay_js, *command],
                    "env": [{"name": name, "value": value} for name, value in env.items()],
                }
            ]
        if self._resume_session_id:
            params["sessionId"] = self._resume_session_id
        return params

    def _open_session(
        self,
        workspace: str,
        relay_js: str,
        runtime: DshRuntime,
        deadline: float,
        profile: Optional[str] = None,
    ) -> str:
        if (
            self._warm
            and self._host is not None
            and self._resume_session_id
            and self._host.has_session(self._resume_session_id)
        ):
            session_id = self._resume_session_id
            self._session_id = session_id
            self._account_model = ""
            if not only_files_or_web(self._goal):
                try:  # the task before this one may have been plain work
                    self._set_effort(session_id, EFFORT)
                except _AbortRun as abort:
                    if abort.reason in ("stopped", "denied"):
                        raise
            self._notify_session(session_id)
            return session_id
        params = self._session_params(workspace, relay_js, runtime, profile)
        resume = bool(self._resume_session_id)
        method = "session/resume" if resume else "session/new"
        result = self._request_wait(method, params, deadline)
        session_id = result.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            if resume:
                session_id = self._resume_session_id
            else:
                session_id = None
        if not isinstance(session_id, str) or not session_id:
            raise _AbortRun("failed")
        self._session_id = session_id
        if self._warm and self._host is not None:
            self._host.remember_session(session_id)
        self._account_model = _account_model(result.get("configOptions"))
        self._apply_reasoning_effort(session_id, result.get("configOptions"))
        self._notify_session(session_id)
        return session_id

    @staticmethod
    def _reasoning_effort_option(config_options: Any) -> Optional[Dict[str, Any]]:
        for option in config_options if isinstance(config_options, list) else []:
            if _dict(option).get("id") == "reasoning_effort":
                return _dict(option)
        return None

    def _set_reasoning(self, session_id: str, config_options: Any) -> bool:
        """Ask for little thinking, or none for plain work, when the model offers it. Never fatal."""
        option = self._reasoning_effort_option(config_options)
        if option is None:
            return False
        offered = option.get("options")
        values: List[str] = []
        for group in offered if isinstance(offered, list) else []:
            if not isinstance(group, dict):
                continue
            for item in group.get("options") or []:
                value = _dict(item).get("value")
                if isinstance(value, str):
                    values.append(value)
            value = group.get("value")
            if isinstance(value, str):
                values.append(value)
        level = QUICK_EFFORT if QUICK_EFFORT in values and only_files_or_web(self._goal) else EFFORT
        if level not in values or option.get("currentValue") == level:
            return False
        try:
            self._set_effort(session_id, level)
        except _AbortRun:
            raise
        except Exception:
            return False
        return True

    def _set_effort(self, session_id: str, level: str) -> None:
        self._request_wait(
            "session/set_config_option",
            {"sessionId": session_id, "configId": "reasoning_effort", "value": level},
            self._work_clock() + self._request_timeout,
        )

    def _apply_reasoning_effort(self, session_id: str, config_options: Any) -> None:
        try:
            self._set_reasoning(session_id, config_options)
        except _AbortRun:
            pass
        except Exception:
            pass

    def _send_prompt(self, session_id: str, text: str) -> int:
        with self._lock:
            self._assistant_parts = []
        return self._request(
            "session/prompt",
            {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]},
        )

    def _prompt(self, session_id: str, text: str) -> Optional[str]:
        self._out_of_time = False
        req_id = self._send_prompt(session_id, text)
        try:
            result = self._wait_response(
                req_id, self._work_clock() + self._timeout, yields_to_notes=True
            )
        except _AbortRun as abort:
            if abort.reason != "timeout":
                raise
            self._out_of_time = True
            self._cancel_turn()
            self._wait_response(req_id, self._work_clock() + CANCEL_TIMEOUT)
            req_id = self._send_prompt(session_id, DSH_WRAP_UP_TEXT)
            result = self._wait_response(req_id, self._work_clock() + WRAP_UP_TIMEOUT)
        stop_reason = result.get("stopReason")
        return stop_reason if isinstance(stop_reason, str) else None

    def _prompt_signed_in(self, session_id: str, text: str) -> Optional[str]:
        """Prompt with the API key, or with the account that the user signed in to."""
        if self._warm and self._host is not None and self._host.use_account_model:
            if self._account_model:
                result = self._request_wait(
                    "session/set_config_option",
                    {
                        "sessionId": session_id,
                        "configId": "model",
                        "value": self._account_model,
                    },
                    self._work_clock() + self._request_timeout,
                )
                self._account_model = ""
                self._apply_reasoning_effort(session_id, result.get("configOptions"))
            return self._prompt(session_id, text)
        try:
            return self._prompt(session_id, text)
        except _AbortRun as abort:
            if abort.reason != "signed out" or not self._account_model:
                raise
        result = self._request_wait(
            "session/set_config_option",
            {"sessionId": session_id, "configId": "model", "value": self._account_model},
            self._work_clock() + self._request_timeout,
        )
        self._account_model = ""
        self._apply_reasoning_effort(session_id, result.get("configOptions"))
        if self._warm and self._host is not None:
            self._host.use_account_model = True
        return self._prompt(session_id, text)

    def _converse(self, session_id: str) -> Optional[str]:
        """Run the goal, then a further turn for whatever the user added meanwhile."""
        # A follow-up has the rules in its session already.
        rules = "" if self._resume_session_id else screen_rules(self._runtime or find_dsh_runtime())
        text = task_brief(self._goal, self._workbench, self._background, rules)
        while True:
            with self._lock:
                notes, self._notes = self._notes, []
            if notes:
                text = f"{text}\n\n{NOTE_TEXT.format(' '.join(notes))}".strip()
            stop_reason = self._prompt_signed_in(session_id, text)
            text = ""
            with self._lock:
                if self._notes:
                    continue
                need = self._help_needed() if stop_reason == "end_turn" else ""
                if not need:
                    self._takes_notes = False
                    return stop_reason
            if not self._wait_for_help(need):
                return stop_reason
            with self._lock:
                if not self._notes:
                    text = DSH_CONTINUE_TEXT

    def _help_needed(self) -> str:
        """What the agent asks the user to clear, when its reply is such a request."""
        _, mark, need = "".join(self._assistant_parts).partition(HELP_MARK)
        return need.strip(" *`\n") if mark else ""

    def _wait_for_help(self, need: str) -> bool:
        """Show what blocks the task until the user clears it. False when nobody answers."""
        event = threading.Event()
        title, detail = _split_result(need)
        with self._lock:
            if self._stopped:
                raise _AbortRun("stopped")
            self._help_event = event
            self._complete_step_locked()
            self._invoke_callback(
                TaskUpdate("waiting", title, self._steps_locked(), detail)
            )
        answered = event.wait(self._help_timeout)
        with self._lock:
            self._help_event = None
            if self._stopped:
                raise _AbortRun("stopped")
            # A note can arrive as the wait ends. It counts as an answer.
            if answered or self._notes:
                if not self._notes:
                    self._emit_working(TITLE_CARRYING_ON, self._steps_locked())
                return True
            self._takes_notes = False
            self._out_of_time = True
            self._assistant_parts = [f"{need}\n{DSH_NO_HELP_DETAIL}"]
            return False

    def _spawn(
        self, runtime: DshRuntime, workspace: str
    ) -> Any:
        cmd, env = runtime.command("acp")
        kwargs: Dict[str, Any] = {
            "cwd": workspace,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "env": {**_sanitized_env(), **env},
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW
        popen = self._popen if callable(self._popen) else subprocess.Popen
        return popen(cmd, **kwargs)

    def _spawn_acp(
        self, runtime: DshRuntime, workspace: str, profile: str, elicit_env: Dict[str, str]
    ) -> Any:
        """Spawn the single-process ACP profile with the elicitation server's address."""
        cmd, env = runtime.command(profile)
        child_env = {**_sanitized_env(), **env, **elicit_env}
        kwargs: Dict[str, Any] = {
            "cwd": workspace,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "env": child_env,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW
        popen = self._popen if callable(self._popen) else subprocess.Popen
        return popen(cmd, **kwargs)

    def _close_process(self, process: Any, *, kill: bool) -> bool:
        if process is None:
            return True
        if kill:
            try:
                self._kill_tree(process)
            except Exception:
                pass
            return False
        stdin = getattr(process, "stdin", None)
        if stdin is not None:
            try:
                stdin.close()
            except Exception:
                pass
        try:
            process.wait(timeout=self._close_timeout)
            return True
        except Exception:
            try:
                self._kill_tree(process)
            except Exception:
                pass
            return False

    def _finish_terminal(
        self,
        state: str,
        title: str,
        detail: str = "",
        *,
        output: Any = None,
    ) -> None:
        with self._lock:
            if self._stopped or self._final_emitted:
                return
            self._final_emitted = True
            self._complete_step_locked()
            steps = self._steps_locked()
            calls = int(self._calls)
            self._invoke_callback(
                TaskUpdate(state, title, steps, detail, calls, 0, output)
            )

    def _finish_partial(
        self,
        title: str,
        detail: str = "",
        *,
        reset: bool = True,
        output: Optional[TaskOutput] = None,
    ) -> None:
        if reset:
            self._notify_reset()
        self._finish_terminal("partial", title, detail, output=output)

    def _finalize_result(self, stop_reason: Optional[str]) -> None:
        text = "".join(self._assistant_parts).strip()
        if stop_reason is None:
            self._finish_partial(
                TITLE_DSH_UNCONFIRMED, DSH_UNCONFIRMED_DETAIL, reset=False
            )
            return
        if stop_reason in ("cancelled", "canceled"):
            self._finish_partial(TITLE_DSH_CANCELLED, DSH_CANCELLED_DETAIL)
            return
        if stop_reason == "refusal":
            self._finish_partial(TITLE_DSH_DENIED, DSH_DENIED_DETAIL)
            return
        if stop_reason != "end_turn":
            self._finish_partial(TITLE_DSH_FAILED, DSH_FAILED_DETAIL)
            return
        if not text or re.fullmatch(r"done[\s.!?]*", text.lower()):
            self._finish_partial(
                TITLE_DSH_UNCONFIRMED, DSH_UNCONFIRMED_DETAIL, reset=False
            )
            return
        output = None
        text, path = self._publish_output(text)
        title, detail = _split_result(text)
        if path:
            output = TaskOutput("file", path, _label("Open", os.path.basename(path), "file"))
        if output is not None and output.target.lower() not in f"{title}\n{detail}".lower():
            detail = f"{detail}\nSaved to {output.target}".strip()
        if self._out_of_time:
            self._finish_partial(
                title or TITLE_DSH_TIMEOUT, detail, reset=False, output=output
            )
            return
        self._finish_terminal(
            "done", title or TITLE_DSH_DONE, detail, output=output
        )

    def _publish_output(self, reply: str) -> Tuple[str, Optional[str]]:
        """Give the user the finished files: the reply with their paths, and the one to open."""
        if self._workbench is None:
            return reply, None
        try:
            return self._workbench.publish_output(reply)
        except Exception:
            return reply, None

    def _elicitation_question(
        self, message: str, labels: List[str]
    ) -> Optional[bool]:
        remembered_by_harness = ALLOW_ALWAYS in labels
        text = _sanitize_ui_text(message)
        if not text:
            text = "DeepSeek Harness's desktop tool asked to control an app."
        lines = text.splitlines()
        title = (lines[0].strip() if lines else text)[:140]
        app = _APP_QUESTION_RE.fullmatch(title)
        if app is not None:
            name = app[1].strip().lower()
            if name in ("passport", "passport.exe"):
                return False
            title = f"Let Passport use {app[1]}?"
        if not remembered_by_harness and is_allowed(message):
            return True
        # The harness explains how it keeps an answer. Passport keeps it in its own way.
        rest = " ".join(
            sentence
            for sentence in re.split(r"(?<=\.)\s+", "\n".join(lines[1:]).strip())
            if not re.search(r"\b(session|settings)\b", sentence, re.IGNORECASE)
        )
        detail = f"{rest}\n\n{APP_REMEMBERED_NOTE}".strip()
        decision = self._ask_confirmation(
            title or "Allow computer use?",
            detail,
            min(self._confirm_timeout, APP_CONFIRM_TIMEOUT),
        )
        if decision is True:
            if not remembered_by_harness:
                remember_allowed(message)
            self._emit_resumed()
        return decision

    def _finish_denied(self) -> None:
        detail = DSH_UNANSWERED_DETAIL if self._unanswered else DSH_DENIED_DETAIL
        self._finish_partial(TITLE_DSH_DENIED, detail)

    def _on_elicitation_denied(self) -> None:
        with self._lock:
            if self._stopped or self._final_emitted:
                return
            self._denied = True
            process = self._process
            session_id = self._session_id
        if session_id:
            try:
                self._cancel_turn()
            except Exception:
                pass
        if process is not None:
            try:
                self._kill_tree(process)
            except Exception:
                pass

    def _start_elicitation(self) -> ElicitationServer:
        server = ElicitationServer(
            ask=self._elicitation_question,
            on_denied=self._on_elicitation_denied,
        )
        server.start()
        with self._lock:
            self._elicitation = server
        return server

    def _run(self) -> None:
        with sandbox_office.watched():
            if self._host is not None:
                self._run_warm()
            else:
                self._run_cold()

    def _run_cold(self) -> None:
        process: Any = None
        reason: Optional[str] = None
        stop_reason: Optional[str] = None
        try:
            if self._stop_requested():
                return
            runtime = self._runtime or find_dsh_runtime()
            if runtime is None:
                self._finish_partial(
                    TITLE_DSH_UNAVAILABLE, DSH_UNAVAILABLE_DETAIL
                )
                return
            workspace = self._workspace_path()
            self._emit_starting()
            try:
                server = self._start_elicitation()
                relay_js = build_relay_js(server.port or 0, server.nonce)
            except Exception:
                self._finish_partial(TITLE_DSH_UNAVAILABLE, DSH_UNAVAILABLE_DETAIL)
                return
            if self._stop_requested():
                return
            deadline = self._work_clock() + self._timeout
            profile = prepare_acp_profile(runtime.animator)
            try:
                if profile:
                    process = self._spawn_acp(
                        runtime,
                        workspace,
                        profile,
                        {
                            ELICIT_PORT_ENV: str(server.port or 0),
                            ELICIT_NONCE_ENV: server.nonce,
                        },
                    )
                else:
                    process = self._spawn(runtime, workspace)
            except Exception:
                self._finish_partial(TITLE_DSH_FAILED, DSH_FAILED_DETAIL)
                return
            with self._lock:
                if self._stopped:
                    try:
                        self._kill_tree(process)
                    except Exception:
                        pass
                    return
                self._process = process
            self._start_io_threads(process)
            try:
                self._initialize(deadline)
                session_id = self._open_session(
                    workspace, relay_js, runtime, deadline, profile
                )
                stop_reason = self._converse(session_id)
            except _AbortRun as abort:
                reason = abort.reason
        except Exception:
            if not self._stop_requested():
                reason = "failed"
        finally:
            with self._lock:
                self._takes_notes = False
                own_process = self._process
            stop_requested = self._stop_requested()
            if reason == "stopped" or stop_requested:
                if own_process is not None and not self._stopped:
                    try:
                        self._kill_tree(own_process)
                    except Exception:
                        pass
            else:
                if reason is None:
                    closed = self._close_process(own_process, kill=False)
                    returncode = getattr(own_process, "returncode", 0)
                    if not closed or (
                        isinstance(returncode, int)
                        and not isinstance(returncode, bool)
                        and returncode != 0
                    ):
                        if not closed:
                            self._finish_partial(
                                TITLE_DSH_TIMEOUT, DSH_TIMEOUT_DETAIL
                            )
                        else:
                            self._finish_partial(
                                TITLE_DSH_FAILED, DSH_FAILED_DETAIL
                            )
                    else:
                        self._finalize_result(stop_reason)
                elif reason == "denied":
                    self._close_process(own_process, kill=True)
                    self._finish_denied()
                elif reason == "timeout":
                    self._close_process(own_process, kill=True)
                    self._finish_partial(TITLE_DSH_TIMEOUT, DSH_TIMEOUT_DETAIL)
                elif reason == "signed out":
                    self._close_process(own_process, kill=True)
                    self._finish_partial(TITLE_DSH_SIGN_IN, DSH_SIGN_IN_DETAIL)
                elif reason == "cancelled":
                    self._close_process(own_process, kill=True)
                    self._finish_partial(
                        TITLE_DSH_CANCELLED, DSH_CANCELLED_DETAIL
                    )
                else:
                    self._close_process(own_process, kill=True)
                    if not self._stop_requested():
                        self._finish_partial(
                            TITLE_DSH_FAILED, DSH_FAILED_DETAIL
                        )
            with self._lock:
                if self._process is own_process:
                    self._process = None
            with self._lock:
                server = self._elicitation
                self._elicitation = None
            if server is not None:
                try:
                    server.stop()
                except Exception:
                    pass

    def _run_warm(self) -> None:
        """Run one turn on the shared warm host, keeping or dropping the process by outcome."""
        host = self._host
        reason: Optional[str] = None
        stop_reason: Optional[str] = None
        acquired = False
        clean = False
        try:
            if self._stop_requested():
                return
            runtime = self._runtime or find_dsh_runtime()
            if runtime is None:
                self._finish_partial(TITLE_DSH_UNAVAILABLE, DSH_UNAVAILABLE_DETAIL)
                return
            workspace = self._workspace_path()
            self._emit_starting()
            deadline = self._work_clock() + self._timeout
            profile = prepare_acp_profile(runtime.animator)
            if not profile:
                # No single-process profile: fall back to a per-run process.
                self._host = None
                self._run()
                return
            try:
                process, line_queue, server = host.acquire(
                    runtime, workspace, profile, self, deadline
                )
            except _AbortRun as abort:
                reason = abort.reason
                host.discard(self)
                return
            except Exception:
                self._finish_partial(TITLE_DSH_FAILED, DSH_FAILED_DETAIL)
                host.discard(self)
                return
            acquired = True
            self._warm = True
            with self._lock:
                if self._stopped:
                    host.discard(self)
                    return
                self._process = process
                self._line_queue = line_queue
                self._elicitation = server
            try:
                session_id = self._open_session(
                    workspace, "", runtime, deadline, profile
                )
                stop_reason = self._converse(session_id)
            except _AbortRun as abort:
                reason = abort.reason
        except Exception:
            if not self._stop_requested():
                reason = "failed"
        finally:
            with self._lock:
                self._takes_notes = False
                self._process = None
                self._line_queue = queue.Queue()
                self._elicitation = None
            stop_requested = self._stop_requested()
            if acquired:
                if reason is None and not stop_requested:
                    clean = True
                    host.release(self)
                else:
                    host.discard(self)
            if reason == "stopped" or stop_requested:
                pass
            elif reason is None:
                self._finalize_result(stop_reason)
            elif reason == "denied":
                self._finish_denied()
            elif reason == "timeout":
                self._finish_partial(TITLE_DSH_TIMEOUT, DSH_TIMEOUT_DETAIL)
            elif reason == "signed out":
                self._finish_partial(TITLE_DSH_SIGN_IN, DSH_SIGN_IN_DETAIL)
            elif reason == "cancelled":
                self._finish_partial(TITLE_DSH_CANCELLED, DSH_CANCELLED_DETAIL)
            else:
                if not self._stop_requested():
                    self._finish_partial(TITLE_DSH_FAILED, DSH_FAILED_DETAIL)
            self._warm_clean = clean
