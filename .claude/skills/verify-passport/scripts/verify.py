"""Launch and drive a private copy of Passport on a hidden desktop.

    .venv\\Scripts\\python.exe .claude\\skills\\verify-passport\\scripts\\verify.py COMMAND [--run NAME]

Run it with no command for the list. State lives in build/verify/NAME/state and is
deleted by `stop`; proof lives in build/verify/NAME/evidence and is kept.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import wave
from ctypes import wintypes
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
RUNS = REPO / "build" / "verify"
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32.OpenProcess.restype = wintypes.HANDLE
user32.CreateDesktopW.restype = wintypes.HANDLE


class Problem(Exception):
    pass


class Startup(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("reserved", wintypes.LPWSTR), ("desktop", wintypes.LPWSTR),
                ("title", wintypes.LPWSTR), ("numbers", wintypes.DWORD * 8), ("show", wintypes.WORD),
                ("cb2", wintypes.WORD), ("reserved2", ctypes.c_void_p), ("handles", wintypes.HANDLE * 3)]


class Started(ctypes.Structure):
    _fields_ = [("process", wintypes.HANDLE), ("thread", wintypes.HANDLE),
                ("pid", wintypes.DWORD), ("tid", wintypes.DWORD)]


class Run:
    def __init__(self, name: str) -> None:
        if not re.fullmatch(r"[a-z0-9-]{1,24}", name):
            raise Problem("a run name is 1 to 24 of a-z, 0-9 and -")
        self.name = name
        self.root = RUNS / name
        self.state = self.root / "state"
        self.evidence = self.root / "evidence"
        self.log = self.state / "Local" / "Passport" / "bridge.log"

    def read(self, name: str) -> dict:
        try:
            return json.loads((self.state / name).read_text("utf-8"))
        except (OSError, ValueError):
            return {}

    def alive(self) -> bool:
        host = self.read("host.json")
        return bool(host) and created(host["pid"]) == host["created"]

    def ask(self, do: str, **fields):
        host = self.read("host.json")
        if not self.alive():
            raise Problem(f"run {self.name!r} is not running; use start")
        with socket.create_connection(("127.0.0.1", host["port"]), timeout=90) as link:
            request = {"token": self.read("run-config.json")["token"], "do": do, **fields}
            link.sendall(json.dumps(request).encode() + b"\n")
            answer = json.loads(link.makefile("rb").readline() or b'{"error": "no answer"}')
        if "error" in answer:
            raise Problem(answer["error"])
        return answer["ok"]


def created(pid: int):
    """When this process started, or None once it has ended."""
    handle = kernel32.OpenProcess(0x1000 | 0x100000, False, pid)
    if not handle:
        return None
    try:
        if kernel32.WaitForSingleObject(wintypes.HANDLE(handle), 0) == 0:
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        kernel32.GetProcessTimes(wintypes.HANDLE(handle), *[ctypes.byref(t) for t in times])
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    finally:
        kernel32.CloseHandle(wintypes.HANDLE(handle))


def private_env(run: Run) -> dict:
    """The user's environment with the app's folders and commands moved into the run."""
    windows = os.environ["SystemRoot"]
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("HERMES_", "DEEPSEEK_", "OPENAI_", "ANTHROPIC_", "DSH_", "PYTHON"))}
    env.update({
        "LOCALAPPDATA": str(run.state / "Local"), "APPDATA": str(run.state / "Roaming"),
        "TEMP": str(run.state / "tmp"), "TMP": str(run.state / "tmp"),
        "PATH": ";".join([str(run.state / "bin"), rf"{windows}\System32", windows,
                          rf"{windows}\System32\WindowsPowerShell\v1.0"]),
        "COMPUTERNAME": "VERIFY-PC",
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


def engine_exe():
    for candidate in (os.environ.get("PASSPORT_ENGINE"), REPO / "engine/dist/passport-engine.exe",
                      Path(os.environ["LOCALAPPDATA"]) / "Programs/Passport/DictationEngine/passport-engine.exe"):
        if candidate and Path(candidate).is_file():
            return str(candidate)
    return None


def launch(run: Run, extra: list) -> Started:
    """Start the host on the run's hidden desktop, where no window reaches the user."""
    desktop = "passport-verify-" + run.name
    if not user32.CreateDesktopW(desktop, None, None, 0, 0x10000000, None):
        raise ctypes.WinError(ctypes.get_last_error())
    env = run.read("env.json")
    block = ctypes.create_unicode_buffer("".join(f"{k}={v}\0" for k, v in sorted(env.items())) + "\0")
    line = ctypes.create_unicode_buffer(subprocess.list2cmdline(
        [sys.executable, str(HERE / "tray_host.py"), str(run.state), *extra]))
    startup, started = Startup(), Started()
    startup.cb, startup.desktop = ctypes.sizeof(startup), "WinSta0\\" + desktop
    if not kernel32.CreateProcessW(None, line, None, None, False, 0x08000000 | 0x400, block,
                                   str(REPO), ctypes.byref(startup), ctypes.byref(started)):
        raise ctypes.WinError(ctypes.get_last_error())
    return started


def second_start(run: Run, *extra: str) -> int:
    """Start the app again the way a user would; returns its exit code."""
    started = launch(run, ["--second", *extra])
    if kernel32.WaitForSingleObject(wintypes.HANDLE(started.process), 20000) != 0:
        raise Problem("the second start did not end within 20 s")
    code = wintypes.DWORD()
    kernel32.GetExitCodeProcess(wintypes.HANDLE(started.process), ctypes.byref(code))
    return code.value


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True).stdout.strip()


def newest_source() -> float:
    return max(p.stat().st_mtime for p in [REPO / "passport.py", *(REPO / "bridge").glob("*.py")])


def until(check, timeout: float, what: str):
    end = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() > end:
            raise Problem(f"timed out after {timeout:g} s waiting for {what}")
        time.sleep(0.1)


def cmd_start(run: Run, args) -> str:
    if run.alive():
        raise Problem(f"run {run.name!r} is already running; stop it or pass another --run")
    engine = engine_exe()
    if engine is None:
        raise Problem("no speech engine: run engine\\build.ps1, or install Passport")
    if run.state.exists():
        shutil.rmtree(run.state)
    for folder in ("Local/Passport", "tmp", "bin", "hermes-stub"):
        (run.state / folder).mkdir(parents=True)
    run.evidence.mkdir(parents=True, exist_ok=True)
    if args.hermes == "stub":
        (run.state / "bin" / "hermes.cmd").write_text(
            f'@"{sys.executable}" "{HERE / "hermes_stub.py"}" "{run.state}" %*\r\n', "utf-8")
    if args.hermes == "real":
        real = Path(os.environ["LOCALAPPDATA"]) / "hermes/bin/hermes.exe"
        if not real.is_file():
            raise Problem("Hermes is not installed for this user")
        with socket.socket() as probe:  # Hermes calls Passport's tools at one fixed address
            if probe.connect_ex(("127.0.0.1", 47821)) == 0:
                raise Problem("the installed Passport is running; quit it first and start it again afterwards")
        (run.state / "bin" / "hermes.cmd").write_text(
            f'@set "LOCALAPPDATA={os.environ["LOCALAPPDATA"]}"\r\n@set "TEMP={os.environ["TEMP"]}"\r\n'
            f'@set "TMP={os.environ["TEMP"]}"\r\n@"{real}" %*\r\n', "utf-8")
    if args.settings or not args.first_run:
        (run.state / "Local/Passport/config.json").write_text(args.settings or json.dumps(
            {"name": "Verify PC", "mode": "direct", "polish": False, "edit": False}), "utf-8")
    mode = args.passport or ("off" if args.first_run else "on")
    (run.state / "run-config.json").write_text(json.dumps({
        "repo": str(REPO), "token": secrets.token_hex(16), "hermes": args.hermes,
        "profile": str(Path(os.environ["LOCALAPPDATA"]) / "hermes"),
        "models": str(Path.home() / ".cache/huggingface/hub"),
        "passport": mode, "scale": args.scale, "instance": "Local\\PassportVerify-" + run.name,
        "head": git("rev-parse", "--short", "HEAD"),
        "dirty": bool(git("status", "--porcelain", "--", "bridge", "passport.py")),
        "source_time": newest_source()}), "utf-8")
    env = private_env(run)
    env["PASSPORT_ENGINE"] = engine
    if args.no_model:  # the speech models are in the user's folder
        env["USERPROFILE"] = str(run.state / "home")
    (run.state / "env.json").write_text(json.dumps(env), "utf-8")
    started = launch(run, [])

    def ready():
        if created(started.pid) is None:
            raise Problem("the app ended while it was starting")
        if not run.alive():
            return False
        try:
            screen, hotkeys = run.ask("tree"), run.ask("status")["hotkeys"]
        except Problem:  # the windows are not up yet
            return False
        text = log_text(run)
        if args.first_run:
            return 'window "Set up Passport"' in screen
        if args.hermes == "stub" and not (run.state / "hermes-stub/config.json").exists():
            return False
        if mode == "on":
            return "event connected" in text and "HELLO" in cmd_sent(run, argparse.Namespace(what="passport"))
        return hotkeys.get("companion")

    try:
        until(ready, 45, "the app to be usable")
    except Problem as exc:
        cmd_stop(run, args)
        raise Problem(f"{exc}\n{(run.evidence / 'host.log').read_text('utf-8')[-2000:]}")
    return "ready\n" + cmd_doctor(run, args)


def cmd_doctor(run: Run, _args) -> str:
    config, host = run.read("run-config.json"), run.read("host.json")
    rows = [("process", run.alive(), f"pid {host.get('pid', 'none')}")]
    if run.alive():
        status = run.ask("status")
        version = re.search(r'__version__ = "([^"]+)"', (REPO / "bridge/__init__.py").read_text("utf-8"))
        rows += [
            ("this checkout", Path(status["passport_file"]).parent == REPO, status["passport_file"]),
            ("version", bool(version) and status["version"] == version[1], status["version"]),
            ("source unchanged since start", newest_source() == config["source_time"],
             f"{config['head']}{' + uncommitted edits' if config['dirty'] else ''}"),
            ("private settings folder", status["localappdata"] == str(run.state / "Local"), status["localappdata"]),
            ("private Hermes", str(run.state / "bin") == status["path"].split(";")[0], config["hermes"]
             + (" (offline)" if status["hermes_offline"] else "")),
            ("hotkeys", status["hotkeys"].get("ask") and status["hotkeys"].get("companion"),
             json.dumps(status["hotkeys"])),
        ]
        note = f"\nstand-in Passport: {status['passport']}, connected: {status['connected']}\nstand-in AI service: {status['ai_service']}, key good-key\nwindows: {status['windows']}"
    else:
        note = ""
    text = "\n".join(f"{'ok  ' if ok else 'FAIL'} {name}: {detail}" for name, ok, detail in rows) + note
    if not all(ok for _n, ok, _d in rows):
        raise Problem(text)
    return text


def log_text(run: Run) -> str:
    try:
        return run.log.read_text("utf-8", "replace")
    except OSError:
        return ""


def cmd_log(run: Run, args) -> str:
    return "\n".join(log_text(run).splitlines()[-args.lines:])


def cmd_sent(run: Run, args) -> str:
    try:
        return (run.state / f"{args.what}.jsonl").read_text("utf-8").strip()
    except OSError:
        return f"nothing recorded in {args.what}"


def cmd_wait(run: Run, args) -> str:
    if args.log:
        until(lambda: re.search(args.log, log_text(run)), args.timeout, f"log line {args.log!r}")
        return next(line for line in reversed(log_text(run).splitlines()) if re.search(args.log, line))
    if args.gone:
        until(lambda: args.text not in run.ask("tree"), args.timeout, f"{args.text!r} to go away")
        return f"gone: {args.text}"
    until(lambda: args.text in run.ask("tree"), args.timeout, f"{args.text!r} on screen")
    return run.ask("tree")


def speech(run: Run, args) -> str:
    """A recording of what the user says."""
    wav = run.state / "tmp" / "speech.wav"
    if args.wav:
        shutil.copyfile(args.wav, wav)
    elif args.silence:
        with wave.open(str(wav), "wb") as sound:
            sound.setparams((1, 2, 16000, 0, "NONE", ""))
            sound.writeframes(bytes(2 * 16000 * 2))
    elif not args.text:
        raise Problem("this needs text, --wav or --silence")
    else:
        script = ("Add-Type -AssemblyName System.Speech;"
                  "$f=New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000,'Sixteen','Mono');"
                  "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
                  "$s.SetOutputToWaveFile($env:VERIFY_WAV,$f);$s.Speak($env:VERIFY_TEXT);$s.Dispose()")
        subprocess.run(["powershell", "-NoProfile", "-Command", script], check=True, timeout=60,
                       env={**os.environ, "VERIFY_WAV": str(wav), "VERIFY_TEXT": args.text})
    return str(wav)


def cmd_hold(run: Run, args) -> str:
    return run.ask("hold", key=args.key, wav=speech(run, args), hands_free=args.hands_free,
                   cancel=args.cancel)


def cmd_speak(run: Run, args) -> str:
    return run.ask("speak", wav=speech(run, args), button=args.button, cancel=args.cancel,
                   lose=args.lose, cut=args.cut, fast=args.fast)


def cmd_shot(run: Run, args) -> str:
    tree = run.evidence / f"{args.name}.tree.txt"
    tree.write_text(run.ask("tree") + "\n", "utf-8")
    return "\n".join([str(tree), *run.ask("shot", folder=str(run.evidence), name=args.name)])


def cmd_drawing(run: Run, args) -> str:
    path = str(run.evidence / f"{args.name}.png") if args.name else None
    return json.dumps(run.ask("drawing", path=path, act=args.act, text=args.text), indent=1)


def cmd_settings(run: Run, _args) -> str:
    path = run.state / "Local/Passport/config.json"
    return path.read_text("utf-8") if path.exists() else "no settings saved"


def cmd_open(run: Run, _args) -> str:
    if not run.alive():
        raise Problem("not running")
    return f"second start exited with {second_start(run)}"


def cmd_stop(run: Run, _args) -> str:
    """Quit through the app's own --quit, then keep the proof and drop the state."""
    result = "was not running"
    if run.alive():
        pid = run.read("host.json")["pid"]
        try:
            second_start(run, "--quit")
            until(lambda: not run.alive(), 15, "a clean quit")
            result = "quit cleanly"
        except Problem as exc:
            if run.alive():
                handle = kernel32.OpenProcess(0x1, False, pid)
                kernel32.TerminateProcess(wintypes.HANDLE(handle), 1)
                until(lambda: not run.alive(), 10, "the process to end")
            result = f"FORCED ({exc})"
    if run.state.exists():
        run.evidence.mkdir(parents=True, exist_ok=True)
        kept = [run.log, run.state / "host.log", *run.state.glob("*.jsonl"),
                run.state / "Local/Passport/config.json", run.state / "Local/Passport/run.json"]
        for path in kept:
            if path.exists():
                shutil.copyfile(path, run.evidence / path.name)
        for attempt in range(20):
            shutil.rmtree(run.state, ignore_errors=True)
            if not run.state.exists():
                break
            time.sleep(0.25)
        else:
            result += f"; could not remove {run.state}"
    return f"{result}\nproof kept in {run.evidence}"


def simple(do: str, *names: str):
    return lambda run, args: run.ask(do, **{n: getattr(args, n) for n in names})


def cmd_document(run: Run, args) -> str:
    return json.dumps(run.ask("document", text=args.text, select=args.select), ensure_ascii=False)


def cmd_hermes(run: Run, args) -> str:
    if args.set in ("offline", "online"):
        return run.ask("hermes", offline=args.set == "offline")
    if args.set == "restart":
        return run.ask("hermes", restart=True)
    if args.set == "approve":
        return run.ask("hermes", approve=True)
    if args.set == "fail":
        return run.ask("hermes", fail=args.text, after=args.after)
    if args.set == "starting":
        return run.ask("hermes", starting=args.text)
    if args.set == "delay":
        return run.ask("hermes", delay=args.text)
    if not args.text:
        raise Problem("this needs text")
    if args.set == "raw":
        return run.ask("hermes", raw=args.text)
    if args.set == "reply":
        return run.ask("hermes", reply=args.text)
    return run.ask("hermes", tool=[args.set, args.text])


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--run", default="default", help="run name; two names can run side by side")
    commands = top.add_subparsers(dest="command", required=True)

    def add(name, call, text):
        one = commands.add_parser(name, parents=[shared], help=text)
        one.set_defaults(call=call)
        return one

    one = add("start", cmd_start, "start a private Passport and wait until it is usable")
    one.add_argument("--first-run", action="store_true", help="no saved settings: opens Set up Passport")
    one.add_argument("--passport", choices=("on", "off", "pairing"), help="default on; off with --first-run")
    one.add_argument("--hermes", choices=("stub", "absent", "real"), default="stub",
                     help="real: the user's own Hermes, which costs money and keeps the chats")
    one.add_argument("--no-model", action="store_true", help="the computer has no speech model yet")
    one.add_argument("--settings", metavar="TEXT", help="write this into config.json instead, broken or not")
    one.add_argument("--scale", type=int, metavar="PERCENT", help="Windows display scale, such as 100, 150 or 200")
    add("doctor", cmd_doctor, "read-only: is this run worth driving?")
    add("tree", simple("tree"), "every visible window and its texts, buttons and boxes")
    one = add("click", simple("click", "text", "window", "below"), "click a button or switch by its text")
    one.add_argument("text")
    one.add_argument("--window", default="")
    one.add_argument("--below", default="", help="the first such button after the label with this text")
    one = add("type", simple("type", "text", "window", "clear", "paste", "below"), "type into the visible text box")
    one.add_argument("text")
    one.add_argument("--window", default="")
    one.add_argument("--clear", action="store_true", help="empty the box first")
    one.add_argument("--below", default="", metavar="LABEL", help="the box under this label, in a window with more than one")
    one.add_argument("--paste", action="store_true", help="put it in at once, as Ctrl+V does")
    one = add("scroll", simple("scroll", "notches", "window"), "turn the mouse wheel over the newest answer")
    one.add_argument("notches", type=int, help="down; start with - for up")
    one.add_argument("--window", default="Ask panel")
    one = add("key", simple("key", "key", "window"), "press Return, Escape, space...")
    one.add_argument("key")
    one.add_argument("--window", default="")
    add("click-away", simple("click-away"), "press the mouse in another app")
    one = add("hotkey", simple("hotkey", "key"), "fire a global shortcut")
    one.add_argument("key", choices=("ask", "companion", "escape"),
                     help="ask: Ctrl+Alt+/   companion: Ctrl+Alt+Space   escape: Esc while the panel is open")
    one = add("menu", simple("menu", "path"), "print the tray menu, or choose an item by its path")
    one.add_argument("path", nargs="*")
    one = add("document", cmd_document, "read or fill the document in front")
    one.add_argument("text", nargs="?")
    one.add_argument("--select", action="store_true", help="select the new text")
    one = add("speak", cmd_speak, "hold a Passport button, speak, let go")
    one.add_argument("text", nargs="?", default="")
    one.add_argument("--button", choices=("up", "down"), default="up", help="up: dictation, down: request")
    one.add_argument("--wav", help="a recording to use instead of the Windows voice")
    one.add_argument("--silence", action="store_true", help="two seconds of nothing")
    one.add_argument("--cancel", action="store_true", help="cancel on the Passport instead of letting go")
    one.add_argument("--lose", type=int, default=0, metavar="N", help="lose every Nth audio packet once")
    one.add_argument("--cut", type=int, default=0, metavar="N", help="drop the Bluetooth link after N packets")
    one.add_argument("--fast", action="store_true", help="send a long recording faster than real time")
    one = add("hold", cmd_hold, "hold a key on this PC's keyboard, speak into its microphone, let go")
    one.add_argument("key", choices=("dictate", "ask"), help="dictate: Right Ctrl   ask: Ctrl+Alt+Space")
    one.add_argument("text", nargs="?", default="")
    one.add_argument("--wav", help="a recording to use instead of the Windows voice")
    one.add_argument("--silence", action="store_true", help="two seconds of nothing")
    one.add_argument("--hands-free", action="store_true", help="tap twice, talk, tap once")
    one.add_argument("--cancel", action="store_true", help="press Esc instead of letting go")
    one = add("tap", simple("tap", "key", "times"), "tap a key on this PC's keyboard")
    one.add_argument("key", help="dictate, ask, escape or a letter")
    one.add_argument("--times", type=int, default=1)
    one = add("mic", simple("mic", "mode"), "switch this PC's microphone")
    one.add_argument("mode", choices=("on", "muted", "gone"))
    one = add("passport", simple("passport", "mode"), "switch the stand-in Passport")
    one.add_argument("mode", choices=("on", "off", "pairing"))
    one = add("packet", simple("packet", "hex"), "send these bytes from the Passport as they are")
    one.add_argument("hex")
    one = add("drawing", cmd_drawing, "how far the drawing on the screen is; with a name, a picture of it")
    one.add_argument("name", nargs="?")
    one.add_argument("--act", choices=("replay", "save", "close", "figurePart"), help="press one of its buttons")
    one.add_argument("--text", help="the part, for figurePart")
    one = add("hermes", cmd_hermes, "script the stand-in Hermes")
    one.add_argument("set", choices=("offline", "online", "reply", "raw", "replace_selection", "do_on_computer", "show_me_how",
                                    "draw_to_explain",
                                    "fail", "delay", "restart", "starting", "approve"))
    one.add_argument("text", nargs="?", help="fail: error, drop, hang, deaf, busy, gone, stopped or approval; delay: seconds per word; starting: seconds until Hermes is up")
    one.add_argument("--after", type=int, default=0, help="fail after this many words")
    one = add("sent", cmd_sent, "what left the app: passport, hermes, paste, replace, clipboard, opened, notifications, polish")
    one.add_argument("what", choices=("passport", "hermes", "paste", "replace", "clipboard", "opened", "notifications", "polish"))
    one = add("wait", cmd_wait, "wait for a text on screen or a log line")
    one.add_argument("text", nargs="?", default="")
    one.add_argument("--log", help="regular expression to find in bridge.log")
    one.add_argument("--gone", action="store_true")
    one.add_argument("--timeout", type=float, default=10)
    one = add("shot", cmd_shot, "save a picture of every window plus the tree to evidence")
    one.add_argument("name")
    one = add("log", cmd_log, "the end of bridge.log")
    one.add_argument("--lines", type=int, default=20)
    add("settings", cmd_settings, "the saved config.json")
    add("open", cmd_open, "start Passport a second time, which shows its window")
    add("stop", cmd_stop, "quit the run, keep the evidence, delete the state")
    return top


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    args = parser().parse_args()
    run = None
    try:
        run = Run(args.run)
        output, code = str(args.call(run, args)), 0
    except (Problem, OSError, subprocess.SubprocessError) as exc:
        output, code = f"error: {exc}", 1
    print(output)
    if run is not None and run.root.exists():
        run.evidence.mkdir(exist_ok=True)
        with open(run.evidence / "actions.log", "a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} $ {subprocess.list2cmdline(sys.argv[1:])}\n"
                         f"{output}\nexit {code}\n\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
