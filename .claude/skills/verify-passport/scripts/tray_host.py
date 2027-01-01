"""Runs the real passport.main() with stand-ins for everything outside the app.

Started by verify.py, never by hand: `python tray_host.py STATE_DIR [passport args]`.
Nothing in bridge/ or passport.py is changed. Before main() runs, this file swaps
the places where Passport touches the world (Bluetooth, clipboard, SendInput,
global hotkeys, browser, screen capture, single-instance names) and opens a
loopback control port that reads the windows and sends them Tk events.
"""
from __future__ import annotations

import ctypes
import http.server
import json
import os
import queue
import re
import socketserver
import sys
import threading
import time
import unicodedata
import uuid
from ctypes import wintypes
from pathlib import Path

STATE = Path(sys.argv[1]).resolve()
RUN = json.loads((STATE / "run-config.json").read_text("utf-8"))
REPO = Path(RUN["repo"])
sys.path.insert(0, str(REPO))
sys.stdout = sys.stderr = open(STATE / "host.log", "a", encoding="utf-8", buffering=1)

import tkinter as tk  # noqa: E402

import passport  # noqa: E402
from bridge import (  # noqa: E402
    ask_panel, ble, cli, direct, focus, office_com, onboarding, pairing, passport_mcp, polish, protocol,
    single_instance, speech,
)
from bridge import copy_selection, keyboard as bridge_keyboard, pc_mic, vocabulary  # noqa: E402
from bridge import keys as bridge_keys  # noqa: E402
from bridge import ui as bridge_ui  # noqa: E402

PASSPORT_NAME = "Passport Minutes"
PASSPORT_ADDRESS = "02:00:00:00:00:01"
PAIRING_CODE = "482913"
WM_HOTKEY = 0x0312
HOLDER: dict = {"ui": None, "icon": None, "hotkeys": {}}


def record(log: str, /, **fields) -> None:
    line = json.dumps({"t": time.strftime("%H:%M:%S"), **fields}, ensure_ascii=False)
    with open(STATE / f"{log}.jsonl", "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def on_tk(work, timeout: float = 20.0):
    """Run work on the Tk thread and return its result."""
    ui = HOLDER["ui"]
    if ui is None:
        raise RuntimeError("the app has no window system yet")
    done: queue.Queue = queue.Queue()

    def run() -> None:
        try:
            done.put((True, work()))
        except Exception as exc:
            done.put((False, exc))

    ui.post(run)
    ok, value = done.get(timeout=timeout)
    if not ok:
        raise value
    return value


# -- the document a user would be typing in ------------------------------------

class Document:
    """A plain text window that stands in for the app in front (Notepad, Word)."""

    def __init__(self, root) -> None:
        self.top = tk.Toplevel(root)
        self.top.title("Document (stand-in)")
        self.top.geometry("560x200+40+40")
        self.text = tk.Text(self.top, font=("Segoe UI", 12), wrap="word", undo=True)
        self.text.pack(fill="both", expand=True)
        self.top.update_idletasks()
        self.hwnd = int(self.top.wm_frame(), 16)

    def content(self) -> str:
        return self.text.get("1.0", "end-1c")

    def set(self, value: str, select: bool) -> None:
        self.text.delete("1.0", "end")
        self.text.insert("1.0", value)
        if select:
            self.text.tag_add("sel", "1.0", "end-1c")

    def selected(self) -> str:
        try:
            return self.text.get("sel.first", "sel.last")
        except tk.TclError:
            return ""

    def put(self, value: str) -> None:
        try:
            self.text.delete("sel.first", "sel.last")
        except tk.TclError:
            pass
        self.text.insert("insert", value)


def document() -> Document:
    if HOLDER.get("document") is None:
        raise RuntimeError("the document window is not ready")
    return HOLDER["document"]


def panel_in_front() -> bool:
    """Whether the Ask panel has the keyboard. Then a paste goes there, as in real life."""
    panel = HOLDER.get("panel")
    return bool(HOLDER.get("panel_front") and panel is not None and panel.wrapper)


def to_document(*_window) -> bool:
    HOLDER["panel_front"] = False
    return True


class StandInPaster:
    """Replaces clipboard + Ctrl+V: the text lands at the document's cursor."""

    def __init__(self, _key_sink) -> None:
        pass

    def paste(self, text: str) -> None:
        if panel_in_front():
            on_tk(lambda: HOLDER["panel"]._entry.paste_text(text))
            record("paste", chars=len(text), text=text, into="Ask panel")
            return
        on_tk(lambda: document().put(text))
        after = {"after_ms": round((time.monotonic() - HOLDER.pop("released")) * 1000)} if "released" in HOLDER else {}
        record("paste", chars=len(text), text=text, **after)


class StandInClipboard:
    def set_text(self, text: str) -> None:
        record("clipboard", text=text)


class StandInFocus:
    def current(self) -> int:
        if panel_in_front():
            return HOLDER["panel"].wrapper
        doc = HOLDER.get("document")
        return doc.hwnd if doc is not None else 0

    def clock(self) -> int:
        return int(time.monotonic() * 1000)

    def untouched_since(self, moment: int) -> bool:
        """Only what the run does to the document counts, not the real keyboard."""
        return HOLDER.get("touched", 0) <= moment


class StandInLastApp:
    """The app before the tray menu is always the stand-in document."""

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def bring_back(self) -> bool:
        return True


class StandInSelection:
    def capture(self):
        from bridge.selection import SelectionSnapshot

        if panel_in_front():
            return SelectionSnapshot()
        text = on_tk(lambda: document().selected())
        return SelectionSnapshot(text=text or None, editable=bool(text))

    def replace(self, snapshot, text: str) -> bool:
        def work() -> bool:
            if panel_in_front() or document().selected() != snapshot.text:
                return False
            document().put(text)
            return True

        done = on_tk(work)
        record("replace", ok=done, text=text)
        return done


class BlockedKeySink:
    def down(self, vk: int) -> None:
        raise RuntimeError("key injection is blocked in verification")

    up = down

    def release_tracked(self) -> list:
        return []


# -- the Passport, at the Bluetooth packet level -------------------------------

class StandInPassport:
    def __init__(self) -> None:
        self.mode = RUN["passport"]  # on, off or pairing
        self.link = None
        self.session = int(time.time()) % 60000 + 1
        self.frames: list = []

    def advertised(self) -> list:
        if self.mode == "off":
            return []
        advertisement = ble.PassportAdvertisement(self.mode == "pairing", None)
        return [ble.DeviceInfo(PASSPORT_NAME, PASSPORT_ADDRESS, -40, advertisement)]

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        link = self.link
        if mode != "on" and link is not None:
            self.link = None
            link.on_disconnect()

    def received(self, data: bytes) -> None:
        packet = protocol.decode_packet(data)
        name = next(k[5:] for k, v in vars(protocol).items()
                    if k.startswith("TYPE_") and v == packet.type)
        fields = {"packet": name, "session": packet.session, "sequence": packet.sequence}
        if name == "STATUS":
            code, value = protocol.decode_status_sequence(packet.sequence)
            fields = {"packet": name, "session": packet.session, "value": value, "status": next(
                k[7:] for k, v in vars(protocol).items()
                if k.startswith("STATUS_") and v == code)}
        elif name == "HELLO":
            fields["name"] = packet.payload.decode("utf-8")
        record("passport", **fields)
        if name == "RESEND" and packet.session == self.session:
            if packet.sequence < len(self.frames):
                self.send(protocol.TYPE_AUDIO, packet.sequence, self.frames[packet.sequence])

    def send(self, kind: int, sequence: int, payload: bytes = b"") -> None:
        link = self.link
        if link is None:
            raise RuntimeError("the stand-in Passport is not connected")
        link.on_packet(protocol.encode_packet(
            protocol.Packet(kind, self.session, sequence, payload)))

    def talk(self, wav: str, button: str, cancel: bool, lose: int = 0, cut: int = 0,
             fast: bool = False) -> int:
        """Hold ▲ or ▼, speak the WAV in real time, then let go or cancel.

        lose: every Nth audio packet is lost in the air the first time.
        cut: the link drops after this many packets. fast: don't wait in real time.
        """
        self.frames = opus_frames(wav)
        self.session = self.session % 65535 + 1
        self.send(protocol.TYPE_START if button == "up" else protocol.TYPE_EDIT_START, 0)
        begin = time.monotonic()
        for number, frame in enumerate(self.frames):
            if fast:
                time.sleep(0.001)
            else:
                time.sleep(max(0.0, begin + number * 0.06 - time.monotonic()))
            if cut and number == cut:
                self.set_mode("off")
                return number
            if not lose or number % lose != lose - 1:
                self.send(protocol.TYPE_AUDIO, number, frame)
        if cancel:
            self.send(protocol.TYPE_CANCEL, 0)
        else:
            self.send(protocol.TYPE_END, len(self.frames))
        return len(self.frames)


PASSPORT = StandInPassport()


def opus_frames(wav: str) -> list:
    import av

    encoder = av.CodecContext.create("libopus", "w")
    encoder.sample_rate = 16000
    encoder.layout = "mono"
    encoder.format = "s16"
    encoder.bit_rate = 14000
    encoder.options = {"frame_duration": "60", "vbr": "off", "application": "voip"}
    encoder.open()
    resampler = av.AudioResampler(format="s16", layout="mono", rate=16000, frame_size=960, threads=1)
    packets = []
    with av.open(wav) as source:
        for frame in source.decode(audio=0):
            for piece in resampler.resample(frame):
                packets += [bytes(p) for p in encoder.encode(piece)]
    packets += [bytes(p) for p in encoder.encode(None)]
    too_big = [len(p) for p in packets if not 0 < len(p) <= protocol.MAX_AUDIO_BYTES]
    if too_big:
        raise RuntimeError(f"Opus frames over the packet limit: {too_big[:3]}")
    return packets


class StandInTransport:
    """Same methods as ble.BleakTransport."""

    def __init__(self, *_args, **_kwargs) -> None:
        self.on_packet = self.on_disconnect = None

    async def connect(self, _address, on_packet, on_disconnect) -> int:
        if PASSPORT.mode != "on":
            raise TimeoutError("the stand-in Passport is off")
        self.on_packet, self.on_disconnect = on_packet, on_disconnect
        PASSPORT.link = self
        return 247

    async def send(self, data: bytes) -> None:
        PASSPORT.received(bytes(data))

    async def disconnect(self) -> None:
        if PASSPORT.link is self:
            PASSPORT.link = None

    @property
    def connected(self) -> bool:
        return PASSPORT.link is self


async def discover_devices(*_args, **_kwargs) -> list:
    return PASSPORT.advertised()


async def scan_for_pairing(*_args, **_kwargs) -> list:
    if PASSPORT.mode != "pairing":
        return []
    return [pairing.PairingDevice(PASSPORT_NAME, PASSPORT_ADDRESS, -40)]


async def pair(_address, get_code):
    import asyncio

    record("passport", packet="PAIRING", shows=PAIRING_CODE)
    code = await asyncio.to_thread(get_code)
    if code != PAIRING_CODE:
        return pairing.PairOutcome.REJECTED
    PASSPORT.mode = "on"
    return pairing.PairOutcome.PAIRED


# -- Hermes, at the gateway socket ---------------------------------------------

class StandInHermes:
    def __init__(self) -> None:
        self.home = STATE / "hermes-stub"
        self.reply = None
        self.tool = None
        self.raw: list = []
        self.delay = 0.05
        self.fail = None  # (how, after this many words), for the next answer only
        self.approved = threading.Event()
        self.sockets: set = set()
        self.chat = ""  # of the last question

    def start(self) -> None:
        from websockets.sync.server import serve

        ticket = uuid.uuid4().hex
        proto = "hermes-gateway-v1"
        server = serve(self.handle, "127.0.0.1", 0, subprotocols=[proto], compression=None,
                       max_size=16 * 1024 * 1024)
        port = server.socket.getsockname()[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "ready.json").write_text(json.dumps({
            "state": "ready", "protocol": proto, "client_code_sha": "stub",
            "url": f"ws://127.0.0.1:{port}/api/ws", "ticket": ticket,
            "protocols": [proto, "hermes-gateway-ticket." + ticket],
            "endpoint": {"runtime_protocol": 1, "code_sha": "stub",
                         "api_origin": f"http://127.0.0.1:{port}"},
        }), "utf-8")

    def restart(self) -> None:
        """Hermes Desktop was closed and opened again: new port, old sockets gone."""
        old = list(self.sockets)
        self.start()
        for socket in old:
            socket.close()

    def set_offline(self, offline: bool) -> None:
        flag = self.home / "offline"
        if offline:
            flag.touch()
            for socket in list(self.sockets):
                socket.close()
        else:
            flag.unlink(missing_ok=True)

    def call_tool(self, name: str, text: str) -> str:
        """Call Passport's own MCP server at the address Passport registered."""
        import urllib.request

        config = json.loads((self.home / "config.json").read_text("utf-8"))
        key = {"replace_selection": "text", "draw_to_explain": "topic"}.get(name, "goal")
        arguments = {key: text}
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments}}
        request = urllib.request.Request(
            config["mcp_servers.passport.url"], json.dumps(body).encode(),
            {"Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=10) as answer:
            return answer.read().decode()

    def handle(self, socket) -> None:
        """Read on this thread and answer on another, so a stop can interrupt an answer."""
        inbox: queue.Queue = queue.Queue()
        stop = threading.Event()
        threading.Thread(target=self.serve_turns, args=(socket, inbox, stop), daemon=True).start()
        try:
            for raw in socket:
                message = json.loads(raw)
                if message.get("method") == "prompt.cancel":
                    record("hermes", method="prompt.cancel")
                    stop.set()
                    socket.send(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {"status": "terminal"}}))
                    continue
                inbox.put(message)
        except Exception as exc:
            print(f"hermes stub: {type(exc).__name__}: {exc}", flush=True)
        finally:
            stop.set()
            inbox.put(None)

    def say_busy(self) -> None:
        """Hermes tells everyone in a chat when a question runs there."""
        for socket in list(self.sockets):
            try:
                socket.send(json.dumps({"jsonrpc": "2.0", "method": "event", "params": {
                    "type": "session.info", "session_id": self.chat,
                    "payload": {"running": True, "pending": []}}}))
            except Exception:
                pass

    def serve_turns(self, socket, inbox, stop) -> None:
        self.sockets.add(socket)
        images = 0
        try:
            for message in iter(inbox.get, None):
                method, params = message.get("method"), message.get("params") or {}
                session = params.get("session_id")

                def answer(result) -> None:
                    socket.send(json.dumps(
                        {"jsonrpc": "2.0", "id": message.get("id"), "result": result}))

                def event(kind: str, **payload) -> None:
                    socket.send(json.dumps({"jsonrpc": "2.0", "method": "event", "params": {
                        "type": kind, "session_id": session, "payload": payload}}))

                if method == "session.create":
                    chat = "stub-" + uuid.uuid4().hex[:8]
                    record("hermes", method=method, chat=chat)
                    answer({"session_id": chat, "stored_session_id": chat,
                            "info": {"model": "stand-in"}})
                elif method == "session.resume":
                    record("hermes", method=method, chat=session)
                    if self.fail is not None and self.fail[0] == "gone":
                        self.fail = None
                        socket.send(json.dumps({"jsonrpc": "2.0", "id": message.get("id"),
                                                "error": {"code": 404, "message": "no such session"}}))
                        continue
                    busy = self.fail is not None and self.fail[0] == "busy"
                    if busy:
                        self.fail = None
                    answer({"session_id": session, "running": busy,
                            "info": {"model": "stand-in"}})
                elif method == "image.attach_bytes":
                    images += 1
                    answer({})
                elif method == "prompt.submit" and self.fail is not None and self.fail[0] == "gone":
                    # The chat was deleted. Passport tries to open it again, and that fails too.
                    record("hermes", method=method, chat=session, refused=True)
                    socket.send(json.dumps({"jsonrpc": "2.0", "id": message.get("id"),
                                            "error": {"code": 404, "message": "no such session"}}))
                elif method == "prompt.submit":
                    self.chat = session
                    text = params.get("text", "")
                    rules = "THE CANVAS" in params.get("api_text", "")
                    level = (params.get("model_override") or {}).get("reasoning")
                    record("hermes", method=method, chat=session, images=images, text=text,
                           **({"thinking": level} if level else {}),
                           **({"drawing_rules": True} if rules else {}))
                    images = 0
                    stop.clear()
                    answer({"admission_id": uuid.uuid4().hex, "status": "accepted"})
                    tool, self.tool = self.tool, None
                    if rules and tool and tool[0] == "draw_to_explain":
                        tool = None  # the rules came with the question
                    if tool:
                        event("tool.start", name=tool[0])
                        record("hermes", method="tool", name=tool[0],
                               result=self.call_tool(*tool))
                    if tool and tool[0] == "draw_to_explain":
                        # Hermes has the rules now. Passport asks for the drawing next.
                        event("message.delta", text="OK")
                        event("message.complete", text="OK")
                        continue
                    reply, self.reply = self.reply, None
                    if reply is None:
                        reply = "Stand-in Hermes got: " + text.splitlines()[0]
                    fail, self.fail = self.fail, None
                    words = re.findall(r"\S+\s*", reply)
                    raw, self.raw = self.raw, []
                    for frame in raw:
                        socket.send(frame.replace("{session}", session))
                        if stop.wait(self.delay):
                            break
                    for word in words[:fail[1]] if fail else words:
                        event("message.delta", text=word)
                        if stop.wait(self.delay):
                            break
                    if fail and fail[0] == "approval":
                        event("approval.request", name="terminal")
                        while not (self.approved.wait(0.05) or stop.is_set()):
                            pass
                        self.approved.clear()
                        for word in words[fail[1]:]:
                            event("message.delta", text=word)
                            if stop.wait(self.delay):
                                break
                    if fail and fail[0] == "hang":  # deaf never ends, not even when stopped
                        stop.wait()
                    if stop.is_set() and not (fail and fail[0] == "deaf"):
                        event("message.complete", text="", status="interrupted")
                        continue
                    if fail and fail[0] == "stopped":  # someone pressed Stop in Hermes
                        event("message.complete", text="", status="interrupted")
                        continue
                    if fail and fail[0] == "error":
                        event("error", message="stand-in failure")
                        continue
                    if fail and fail[0] == "drop":
                        socket.close()
                        return
                    if fail and fail[0] == "deaf":
                        continue
                    event("message.complete", text=reply, status="completed")
                else:
                    record("hermes", method=method)
                    answer({})
        except Exception as exc:
            print(f"hermes stub: {type(exc).__name__}: {exc}", flush=True)
        finally:
            self.sockets.discard(socket)


HERMES = StandInHermes()


# -- hotkeys -------------------------------------------------------------------

class SpareHotkey(passport.AskHotkey):
    """The real hotkey thread on a chord nobody types.

    Hotkeys are shared by the whole sign-in session, hidden desktop included, so
    the real chords (and a bare Esc) would be taken from the user's own Passport.
    """

    NAMES = {passport.HOTKEY_ID: "ask", passport.ESCAPE_HOTKEY_ID: "escape"}
    # Ctrl+Alt+Shift, Ctrl+Alt, Ctrl+Shift, Alt+Shift: with F13 to F24, enough for 16 runs.
    CHORDS = (0x4007, 0x4003, 0x4006, 0x4005)

    def __init__(self, on_trigger, hotkey_id=passport.HOTKEY_ID, modifiers=0, vk=0) -> None:
        super().__init__(on_trigger, hotkey_id)
        HOLDER["hotkeys"][self.NAMES[hotkey_id]] = self

    def start(self) -> None:
        for modifiers in self.CHORDS:
            for vk in range(0x7C, 0x88):  # F13 to F24
                self._modifiers, self._vk = modifiers, vk
                super().start()
                if self.registered:
                    return
                self.stop()

    def fire(self) -> None:
        if not self.registered:
            raise RuntimeError("this hotkey is not registered right now")
        ctypes.windll.user32.PostThreadMessageW(
            int(self._thread_id), WM_HOTKEY, self._hotkey_id, 0)


# -- this PC's keyboard and microphone ------------------------------------------

class SpareKeyboard(bridge_keyboard.Keyboard):
    """The real key rules on their own thread. Its keys come from verify.py, not from Windows."""

    TAKEN = ((0x400C, 0x86),)  # Windows itself has the Copilot key

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.held: set = set()
        HOLDER["keyboard"] = self

    def _register(self, _key_id, modifiers, vk) -> bool:
        return (modifiers, vk) not in self.TAKEN  # never takes a shortcut from the user's own Passport

    def _set_hook(self, on) -> bool:
        return on

    def _unregister(self, _key_id) -> None:
        pass

    def _is_down(self, vk) -> bool:
        return vk in self.held

    def _pc_locked(self) -> bool:
        return False

    def _press_nothing(self) -> None:
        record("keys", pressed="the key that keeps Start closed")

    def press(self, key: str, down: bool) -> None:
        """key: dictate, ask, escape, a letter, or codes like 91+16+134. Returns when the rules
        have seen it."""
        done = threading.Event()

        def work() -> None:
            if key == "dictate":
                self.together([min(part) for part in self._chord.parts], down)
            elif key == "ask":
                for vk in (0xA2, 0xA4, 0x20) if down else (0x20, 0xA4, 0xA2):
                    self.one(vk, down)
            elif key.replace("+", "").isdigit():
                self.together([int(code) for code in key.split("+")], down)
            else:
                self.one(0x1B if key == "escape" else ord(key.upper()), down)
            self.call(done.set)  # after what the hook put in line

        self.call(work)
        if not done.wait(5):
            raise RuntimeError("the keyboard thread doesn't answer")

    def together(self, codes: list, down: bool) -> None:
        for vk in codes if down else codes[::-1]:
            self.one(vk, down)

    def one(self, vk: int, down: bool) -> None:
        if self._hook and self.on_hooked(vk, down):
            return
        self.held.add(vk) if down else self.held.discard(vk)
        if down and vk == 0x20 and {0xA2, 0xA4} <= self.held:
            if self._hotkeys.get(bridge_keyboard.ASK_ID):
                self.on_hotkey(bridge_keyboard.ASK_ID)
            return
        self.on_key(vk, down)


class StandInStream:
    """The sound of a quiet room, 20 ms at a time, and of a recording while one plays."""

    def __init__(self, callback) -> None:
        if HOLDER.get("no_mic"):
            raise OSError("no microphone")
        self.running = True
        threading.Thread(target=self.play, args=(callback,), daemon=True).start()

    def play(self, callback) -> None:
        import random

        begin, block = time.monotonic(), 0
        while self.running:
            waiting = HOLDER.setdefault("speech", bytearray())
            if HOLDER.get("muted"):
                sound = bytes(640)
            elif waiting:
                sound = bytes(waiting[:640]).ljust(640, b"\0")
                del waiting[:640]
            else:
                sound = b"".join(random.randint(-40, 40).to_bytes(2, "little", signed=True) for _ in range(320))
            callback(sound, 320, None, None)
            block += 1
            time.sleep(max(0.0, begin + block * 0.02 - time.monotonic()))

    def stop(self) -> None:
        self.running = False

    close = stop


def pcm(wav: str) -> bytes:
    import av

    resampler = av.AudioResampler(format="s16", layout="mono", rate=16000, threads=1)
    with av.open(wav) as source:
        pieces = [piece for frame in source.decode(audio=0) for piece in resampler.resample(frame)]
    return b"".join(bytes(piece.planes[0])[:piece.samples * 2] for piece in pieces)


def hold(request: dict) -> str:
    """Hold the key, talk when Passport listens, let go. Hands-free: two taps, and one to end."""
    board, key = HOLDER["keyboard"], request["key"]
    sound = pcm(request["wav"])
    HOLDER["speech"] = bytearray()
    if request.get("hands_free"):
        for down in (True, False, True, False):
            board.press(key, down)
            time.sleep(0.08)
    else:
        board.press(key, True)
    time.sleep(0.15)  # nobody talks in the same instant
    HOLDER["speech"] = bytearray(sound)
    until = time.monotonic() + len(sound) / 32000 + 3
    while HOLDER["speech"] and time.monotonic() < until:
        time.sleep(0.02)
    heard = len(sound) - len(HOLDER["speech"])
    if request.get("cancel"):
        board.press("escape", True)
        board.press("escape", False)
    if request.get("hands_free"):
        board.press(key, True)
        time.sleep(0.05)
    board.press(key, False)
    HOLDER["released"] = time.monotonic()
    return f"held {key}; the microphone gave {heard // 32} of {len(sound) // 32} ms"


# -- reading and driving the windows -------------------------------------------

KEYSYMS = {" ": "space", "\n": "Return", "\t": "Tab"}
ASCII_NAMES = {
    "!": "exclam", '"': "quotedbl", "#": "numbersign", "$": "dollar", "%": "percent",
    "&": "ampersand", "'": "apostrophe", "(": "parenleft", ")": "parenright",
    "*": "asterisk", "+": "plus", ",": "comma", "-": "minus", ".": "period", "/": "slash",
    ":": "colon", ";": "semicolon", "<": "less", "=": "equal", ">": "greater",
    "?": "question", "@": "at", "[": "bracketleft", "\\": "backslash", "]": "bracketright",
    "^": "asciicircum", "_": "underscore", "`": "grave", "{": "braceleft", "|": "bar",
    "}": "braceright", "~": "asciitilde",
}


def windows() -> list:
    root = HOLDER["ui"].root
    found = []

    def walk(widget) -> None:
        for child in widget.winfo_children():
            if isinstance(child, tk.Toplevel) and child.winfo_viewable() and child.winfo_width() > 1:
                found.append(child)
            walk(child)

    walk(root)
    return found


def window_name(top) -> str:
    controller_panel = getattr(HOLDER.get("panel"), "_top", None)
    if top is controller_panel:
        return "Ask panel"
    overlay = getattr(HOLDER["ui"], "_overlay", None)
    if overlay is not None and top is getattr(overlay, "_top", None):
        return "Dictation pill"
    title = top.title()
    root_title = HOLDER["ui"].root.title()
    return title if title and title != root_title else "untitled " + top.winfo_name()


def clickable(widget) -> bool:
    return any(widget.bind(name) for name in ("<Button-1>", "<ButtonPress-1>"))


ICON_NAMES = {glyph: f"icon:{name}" for glyphs in (ask_panel.SYMBOL_GLYPHS, ask_panel.ICON_GLYPHS)
              for name, glyph in glyphs.items()}


def describe(widget):
    """(kind, text, note) for a widget a user can read or use, else None."""
    from bridge.ask_box import AskBox
    from bridge.kit import Button, Switch

    if isinstance(widget, Button):
        return "button", widget.text, ""
    if isinstance(widget, Switch):
        on = next((v for v in vars(widget).values() if isinstance(v, tk.BooleanVar)), None)
        text = next((c.cget("text") for c in widget.winfo_children() if isinstance(c, tk.Label)), "")
        return "switch", text, "on" if on is not None and on.get() else "off"
    if isinstance(widget, tk.Entry):
        note = "disabled" if str(widget.cget("state")) != "normal" else (
            "focused" if widget.focus_get() is widget else "")
        return "textbox", str(widget.cget("show")) * len(widget.get()) or widget.get(), note
    if isinstance(widget, tk.Text):
        text, normal = widget.get("1.0", "end-1c"), widget.cget("state") == "normal"
        if isinstance(widget, AskBox):
            return "textbox", text, "disabled" if not normal else (
                "focused" if widget.focus_get() is widget else "")
        return "textbox" if normal else "text", text, ""
    if isinstance(widget, tk.Label):
        text = str(widget.cget("text")).strip()
        text = ICON_NAMES.get(text, text)
        return ("button" if clickable(widget) else "label", text, "") if text else None
    if isinstance(widget, tk.Canvas):
        text = " ".join(widget.itemcget(i, "text") for i in widget.find_all()
                        if widget.type(i) == "text" and widget.itemcget(i, "state") != "hidden").strip()
        return ("button" if clickable(widget) else "drawing", text, "") if text else None
    return None


def items(top) -> list:
    from bridge.kit import Switch

    found = []

    def walk(widget) -> None:
        children = [c for c in widget.winfo_children()
                    if not isinstance(c, tk.Toplevel) and c.winfo_ismapped()]
        for child in sorted(children, key=lambda c: (c.winfo_rooty(), c.winfo_rootx())):
            told = describe(child)
            if told:
                found.append((child, *told))
            if not isinstance(child, Switch):
                walk(child)

    walk(top)
    return found


def tree() -> str:
    lines = []
    for top in windows():
        lines.append(f'window "{window_name(top)}" {top.winfo_width()}x{top.winfo_height()}')
        for _widget, kind, text, note in items(top):
            lines.append(f"  {kind} {json.dumps(text, ensure_ascii=False)}" + (f" ({note})" if note else ""))
    return "\n".join(lines) or "no visible windows"


def find(text: str, window: str = "", kinds=("button", "switch")):
    every = [(w, k, t, top) for top in windows() if not window or window in window_name(top)
             for w, k, t, _n in items(top) if k in kinds]
    hits = [e for e in every if e[2] == text] or [e for e in every if text and text in e[2]]
    if len(hits) != 1:
        seen = [e[2] for e in every]
        raise RuntimeError(f"{len(hits)} matches for {text!r}; visible: {seen}")
    return hits[0][0]


def click(text: str, window: str, below: str = "") -> str:
    from bridge.kit import Switch

    widget = under(below, "button", text) if below else find(text, window)
    if isinstance(widget, Switch):
        widget = next(c for c in widget.winfo_children() if isinstance(c, tk.Label))
    x, y = widget.winfo_width() // 2, widget.winfo_height() // 2
    for name in ("<Enter>", "<ButtonPress-1>", "<ButtonRelease-1>"):
        if widget.winfo_exists():
            widget.event_generate(name, x=x, y=y)
    return f"clicked {text!r}"


def under(label: str, kind: str, name: str = ""):
    """The first button or text box that comes after the label with this text."""
    for top in windows():
        shown = [(w, k, t) for w, k, t, _n in items(top)]
        for at, (_w, _k, text) in enumerate(shown):
            if text.startswith(label):
                return next(w for w, k, t in shown[at:] if k == kind and name in t)
    raise RuntimeError(f"nothing says {label!r}")


def text_target(window: str, below: str = ""):
    if below:
        return under(below, "textbox")
    boxes = [(w, top) for top in windows() if not window or window in window_name(top)
             if window or top is not document().top
             for w, k, _t, _n in items(top) if k == "textbox"]
    if len(boxes) != 1:
        raise RuntimeError(f"{len(boxes)} text boxes visible; pass --window")
    return boxes[0][0]


def type_text(text: str, window: str, clear: bool, paste: bool = False, below: str = "") -> str:
    box = text_target(window, below)
    if str(box.cget("state")) != "normal":
        raise RuntimeError("the text box is disabled right now, so a user could not type")
    box.focus_force()
    if clear:
        box.delete(0 if isinstance(box, tk.Entry) else "1.0", "end")
    if paste:  # as Ctrl+V does, without the user's clipboard
        getattr(box, "paste_text", lambda words: box.insert("insert", words))(text)
        return f"pasted {len(text)} characters"
    for char in text:
        if ord(char) > 0xFF:  # no key on this keyboard; insert it as an input method does
            box.insert("insert", char)
            continue
        name = KEYSYMS.get(char) or ASCII_NAMES.get(char)
        if name is None:
            name = char if ord(char) < 128 else f"U{ord(char):04X}"
            if ord(char) >= 128:
                unicodedata.name(char)  # refuses control characters
        box.event_generate("<KeyPress>", keysym=name)
        if box.winfo_exists():
            box.event_generate("<KeyRelease>", keysym=name)
    return f"typed {len(text)} characters"


def scroll(notches: int, window: str) -> str:
    """Turn the mouse wheel over the text: down for more than 0, up for less."""
    top = next(t for t in windows() if window in window_name(t))
    found: list = []

    def walk(widget) -> None:
        if widget.winfo_ismapped():
            if widget.winfo_class() == "Text" and str(widget.cget("state")) == "disabled":
                found.append(widget)
            for child in widget.winfo_children():
                walk(child)

    walk(top)
    if not found:
        raise RuntimeError("no text to scroll")
    for _ in range(abs(notches)):
        found[-1].event_generate("<MouseWheel>", delta=-120 if notches > 0 else 120)
    return f"scrolled {notches}; the text shows {found[-1].yview()}"


def press_key(name: str, window: str) -> str:
    """Press a key where the focus is, or in the one window that --window names."""
    target = HOLDER["ui"].root.focus_get()
    if window or target is None or not target.winfo_viewable():
        tops = [t for t in windows() if (window in window_name(t) if window else t is not document().top)]
        if len(tops) != 1:
            raise RuntimeError(f"{len(tops)} windows visible; pass --window")
        boxes = [w for w, k, _t, _n in items(tops[0]) if k == "textbox"]
        target = boxes[0] if len(boxes) == 1 else tops[0]
    where = window_name(target.winfo_toplevel())
    target.focus_force()
    *held, key = name.split("-")  # Control-Return, Control-Shift-S
    state = sum({"Control": 4, "Shift": 1, "Alt": 0x20000}[one] for one in held)
    target.event_generate("<KeyPress>", keysym=key, state=state)
    if target.winfo_exists():
        target.event_generate("<KeyRelease>", keysym=key, state=state)
    return f"pressed {name} in {where}"


def screenshot(folder: str, name: str) -> tuple:
    """The saved files, and whether a window was caught while it redrew.

    A hidden desktop isn't composed, so each window draws itself for the picture.
    Parts it hasn't drawn yet are pure black, which Passport never uses.
    """
    from PIL import Image

    half_drawn = False

    user32, gdi32 = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
    handle = ctypes.c_void_p
    user32.GetWindowDC.restype = gdi32.CreateCompatibleDC.restype = handle
    gdi32.CreateCompatibleBitmap.restype = handle
    saved = []
    for top in windows():
        top.update_idletasks()
        hwnd, rect = handle(int(top.wm_frame(), 16)), wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        width, height = rect.right - rect.left, rect.bottom - rect.top
        window_dc = handle(user32.GetWindowDC(hwnd))
        memory = handle(gdi32.CreateCompatibleDC(window_dc))
        bitmap = handle(gdi32.CreateCompatibleBitmap(window_dc, width, height))
        gdi32.SelectObject(memory, bitmap)
        size = width * height * 4
        pixels = ctypes.create_string_buffer(size)
        for flags in (2, 0):  # 2 also gets composited windows; layered ones need 0
            user32.PrintWindow(hwnd, memory, flags)
            gdi32.GetBitmapBits(bitmap, ctypes.c_long(size), pixels)
            image = Image.frombuffer("RGBA", (width, height), pixels.raw, "raw", "BGRA", 0, 1).convert("RGB")
            blank = len(image.getcolors(width * height)) < 3
            if not blank:
                break
        black = sum(n for n, color in image.getcolors(width * height) if color == (0, 0, 0))
        half_drawn |= bool(top.overrideredirect()) and black > width * height / 100
        gdi32.DeleteDC(memory)
        gdi32.DeleteObject(bitmap)
        user32.ReleaseDC(hwnd, window_dc)
        slug = re.sub(r"[^a-z0-9]+", "-", window_name(top).lower()).strip("-")
        path = Path(folder) / f"{name}-{slug}.png"
        image.save(path)
        saved.append(str(path) + ("  BLANK: not proof, use the tree" if blank else ""))
    return saved, half_drawn


def drawing(request: dict) -> dict:
    """The drawing on the screen: how far it is, and a picture the page makes of itself."""
    stage = getattr(HOLDER.get("asker"), "_drawing", None)
    if stage is None:
        return {"showing": False, "finished": False}
    act = request.get("act")
    if act:  # as a click on the page's button would
        on_tk(lambda: stage._receive({"type": act, "text": request.get("text")}))
    found = {"showing": stage.showing, "finished": stage.finished, "lines": list(stage._lines),
             "errors": stage._errors, "available": stage.available, "speaks": stage._speaks}
    if request.get("path") and stage._page is not None:
        data = stage._page.picture().result(10)
        Path(request["path"]).write_bytes(data)
        found["picture"] = request["path"]
    return found


# -- speech model and polishing ------------------------------------------------


class StandInService(http.server.BaseHTTPRequestHandler):
    """The AI service for polishing: writes words with a capital and a full stop."""

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        text = request["messages"][-1]["content"]
        good = self.headers["Authorization"] == "Bearer good-key"
        record("polish", text=text, model=request["model"], accepted=good,
               words="Personal vocabulary" in request["messages"][0]["content"])
        answer = "[tidy] " + text[:1].upper() + text[1:]
        data = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": answer}}]}).encode()
        self.send_response(200 if good else 401)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_args) -> None:
        pass


def start_service() -> str:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StandInService)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}"


class StandInDownload:
    """A speech model that comes from the user's own copy, at the speed of a good connection."""

    def __init__(self, url: str, start: int) -> None:
        model = next(m for m in speech.MODELS if m.url == url)
        shared = Path(RUN["models"]) / ("models--" + model.repo.replace("/", "--"))
        found = list(shared.glob(f"snapshots/*/{model.file}"))
        if not found:
            raise OSError("the user has no copy of this model")
        self.file, self.status = open(found[0], "rb"), 206 if start else 200
        self.file.seek(start)
        record("opened", what=url, start=start)

    def read(self, size: int) -> bytes:
        time.sleep(size / 150e6)
        return self.file.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        self.file.close()


# -- tray menu -----------------------------------------------------------------

BLOCKED_MENU = {
    "Add skill\u2026": "it writes to the user's own skills folder",
}


def menu(path: list):
    icon = HOLDER["icon"]
    if icon is None:
        raise RuntimeError("no tray icon yet")
    entries = list(icon.menu.items)
    if not path:
        lines = []

        def show(level, depth) -> None:
            for entry in level:
                if not entry.visible:
                    continue
                mark = "" if entry.checked is None else " [x]" if entry.checked else " [ ]"
                lines.append("  " * depth + entry.text + mark + ("" if entry.enabled else " (disabled)"))
                if entry.submenu is not None:
                    show(entry.submenu.items, depth + 1)

        show(entries, 0)
        return "\n".join(lines)
    for depth, name in enumerate(path):
        if name in BLOCKED_MENU:
            raise RuntimeError(f"{name!r} is blocked: {BLOCKED_MENU[name]}")
        hit = [e for e in entries if e.visible and e.text == name]
        if len(hit) != 1:
            raise RuntimeError(f"no menu item {name!r}; visible: {[e.text for e in entries if e.visible]}")
        if depth + 1 < len(path):
            entries = list(hit[0].submenu.items)
    if not hit[0].enabled:
        raise RuntimeError(f"{path[-1]!r} is disabled")
    hit[0](icon)
    return "chose " + " > ".join(path)


# -- control port --------------------------------------------------------------

def command(request: dict):
    name = request["do"]
    window = request.get("window") or ""
    if name == "status":
        return {"pid": os.getpid(), "passport_file": passport.__file__,
                "version": sys.modules["bridge"].__version__,
                "localappdata": os.environ["LOCALAPPDATA"], "path": os.environ["PATH"],
                "ai_service": HOLDER["service"], "passport": PASSPORT.mode, "connected": PASSPORT.link is not None,
                "hermes_command": passport.hermes_desktop_installed(),
                "hermes_offline": (STATE / "hermes-stub" / "offline").exists(),
                "hotkeys": {**{k: h.registered for k, h in HOLDER["hotkeys"].items()}, "companion": bool(
                    HOLDER.get("keyboard") and HOLDER["keyboard"]._hotkeys.get(bridge_keyboard.ASK_ID))},
                "windows": on_tk(lambda: [window_name(t) for t in windows()])}
    if name == "tree":
        return on_tk(tree)
    if name == "click":
        return on_tk(lambda: click(request["text"], window, request.get("below", "")))
    if name == "type":
        return on_tk(lambda: type_text(request["text"], window, request.get("clear", False), request.get("paste", False),
                                       request.get("below", "")))
    if name == "key":
        return on_tk(lambda: press_key(request["key"], window))
    if name == "scroll":
        return on_tk(lambda: scroll(request["notches"], window))
    if name == "shot":
        for _ in range(6):
            saved, half_drawn = on_tk(lambda: screenshot(request["folder"], request["name"]))
            if not half_drawn:
                break
            time.sleep(0.15)
        return saved
    if name == "drawing":
        return drawing(request)
    if name == "document":
        if request.get("text") is not None:
            on_tk(lambda: document().set(request["text"], request.get("select", False)))
            HOLDER["touched"] = int(time.monotonic() * 1000)
        return on_tk(lambda: {"text": document().content(), "selected": document().selected()})
    if name == "click-away":
        HOLDER["mouse"] = True
        time.sleep(0.2)
        HOLDER["mouse"] = False
        time.sleep(0.2)
        return "pressed the mouse away from every Passport window"
    if name == "menu":
        return menu(request.get("path") or [])
    if name == "hold":
        return hold(request)
    if name == "tap":
        for _ in range(request.get("times") or 1):
            HOLDER["keyboard"].press(request["key"], True)
            time.sleep(0.05)
            HOLDER["keyboard"].press(request["key"], False)
            time.sleep(0.08)
        return "tapped " + request["key"]
    if name == "mic":
        HOLDER["no_mic"], HOLDER["muted"] = request["mode"] == "gone", request["mode"] == "muted"
        return "the microphone is " + request["mode"]
    if name == "hotkey" and request["key"] == "companion":
        return command({"do": "tap", "key": "ask"})
    if name == "hotkey":
        HOLDER["hotkeys"][request["key"]].fire()
        return "fired " + request["key"]
    if name == "speak":
        frames = PASSPORT.talk(request["wav"], request["button"], request["cancel"],
                               request.get("lose") or 0, request.get("cut") or 0,
                               request.get("fast", False))
        return f"sent {frames} audio frames"
    if name == "packet":
        PASSPORT.link.on_packet(bytes.fromhex(request["hex"]))
        return "sent"
    if name == "passport":
        PASSPORT.set_mode(request["mode"])
        return "the stand-in Passport is " + request["mode"]
    if name == "hermes":
        if request.get("offline") is not None:
            HERMES.set_offline(request["offline"])
        if request.get("reply") is not None:
            HERMES.reply = request["reply"]
        if request.get("tool"):
            HERMES.tool = tuple(request["tool"])
        if request.get("raw") is not None:
            HERMES.raw.append(request["raw"])
        if request.get("starting"):  # Hermes was closed; the next contact starts it
            (STATE / "hermes-stub" / "starting").write_text(str(float(request["starting"])), "utf-8")
            HERMES.restart()
        if request.get("restart"):
            HERMES.restart()
        if request.get("approve"):
            HERMES.approved.set()
        if request.get("fail"):
            HERMES.fail = None if request["fail"] == "none" else (request["fail"], int(request.get("after") or 0))
            if request["fail"] == "busy":
                HERMES.say_busy()
        if request.get("delay") is not None:
            HERMES.delay = float(request["delay"])
        return "ok"
    raise RuntimeError(f"unknown command {name}")


class Control(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        request = json.loads(self.rfile.readline())
        if request.get("token") != RUN["token"]:
            return
        try:
            answer = {"ok": command(request)}
        except Exception as exc:
            answer = {"error": str(exc) or type(exc).__name__}
        self.wfile.write(json.dumps(answer).encode() + b"\n")


def start_control() -> None:
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Control)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    times = [wintypes.FILETIME() for _ in range(4)]
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.c_void_p] * 4
    kernel32.GetProcessTimes(kernel32.GetCurrentProcess(), *[ctypes.byref(t) for t in times])
    temp = STATE / "host.json.tmp"
    temp.write_text(json.dumps({
        "pid": os.getpid(), "port": server.server_address[1],
        "created": (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime}), "utf-8")
    os.replace(temp, STATE / "host.json")


def die_together() -> None:
    """Put this process in a job, so the speech workers it starts end with it."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    job = kernel32.CreateJobObjectW(None, None)
    info = (ctypes.c_ubyte * 144)()  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, 64-bit
    ctypes.c_uint32.from_buffer(info, 16).value = 0x2000  # KILL_ON_JOB_CLOSE
    if not kernel32.SetInformationJobObject(job, 9, info, 144) or not (
            kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess())):
        raise ctypes.WinError(ctypes.get_last_error())


def use_scale(percent: int) -> None:
    """Make every window as large as on a display with this scale."""
    create = tk.Tk.__init__

    def scaled(self, *args, **kwargs) -> None:
        create(self, *args, **kwargs)
        self.tk.call("tk", "scaling", percent / 100 * 96 / 72)

    tk.Tk.__init__ = scaled


def install_stand_ins() -> None:
    if RUN.get("scale"):
        use_scale(RUN["scale"])
    import webbrowser

    import pystray
    from PIL import ImageGrab

    single_instance.QUIT_NAME = RUN["instance"] + "Quit"
    single_instance.claim = lambda: single_instance.SingleInstance(RUN["instance"])

    ble.discover_devices = discover_devices
    ble.BleakTransport = StandInTransport
    pairing.scan_for_pairing = scan_for_pairing
    setup_defaults = onboarding.SetupController.__init__.__kwdefaults__
    setup_defaults["pair"] = pair
    speech.download.__defaults__ = (StandInDownload,)
    HOLDER["service"] = start_service()
    real_connect = polish._connect

    def connect(address: str, timeout: float):
        if not address.startswith("http://127.0.0.1:"):
            raise OSError("only the stand-in service can be reached in verification")
        return real_connect(address, timeout)

    polish._connect = connect

    direct.WindowsClipboardPaster = StandInPaster
    direct.WindowsClipboard = StandInClipboard
    direct.WindowsForegroundTracker = StandInFocus
    bridge_keys.WindowsKeySink = BlockedKeySink
    cli._load_selection_adapter = copy_selection.AnySelection = StandInSelection
    vocabulary.LastAppWindow = StandInLastApp

    real_give = focus.give_focus
    # bridge.early and bridge.pc_voice take the second one when they are loaded, after this.
    focus.foreground = bridge_keyboard.foreground = StandInFocus().current
    focus.bring_forward = to_document
    focus.give_focus = lambda window, own: real_give(
        window, own, front=StandInFocus().current, bring_forward=to_document, has_keyboard=lambda _w: True)
    focus.app_name = lambda window: "Notepad" if window else ""

    passport.AskHotkey = SpareHotkey
    bridge_keyboard.Keyboard = SpareKeyboard
    bridge_keyboard._open_raw_keyboard = lambda: 1  # no window, so no real key is ever seen
    pc_mic.open_stream = StandInStream
    pc_mic.available = lambda: not HOLDER.get("no_mic")
    if RUN["hermes"] == "real":
        from bridge import hermes_gateway

        hermes_gateway._default_profile_id = lambda: RUN["profile"]
    else:
        passport_mcp.PassportMcpServer.__init__.__defaults__ = (0, "127.0.0.1")
    # Files the app makes stay with the evidence, out of the user's Documents.
    office_com.results_dir = lambda: STATE.parent / "evidence" / "Passport"
    webbrowser.open = lambda url, *_a, **_k: record("opened", what=url) or True

    def no_screen(*_args, **_kwargs):
        raise OSError("screen capture is blocked in verification")

    ImageGrab.grab = no_screen

    real_ui = bridge_ui.Ui.__init__

    def ui_init(self, *args, **kwargs) -> None:
        real_ui(self, *args, **kwargs)
        HOLDER["ui"] = self
        HOLDER["document"] = Document(self.root)

    bridge_ui.Ui.__init__ = ui_init

    real_controller = passport.AskPanelController.__init__

    def controller_init(self, *args, **kwargs) -> None:
        real_controller(self, *args, **kwargs)
        HOLDER["asker"] = self

    passport.AskPanelController.__init__ = controller_init

    real_panel = ask_panel.AskPanel.__init__

    def panel_init(self, *args, **kwargs) -> None:
        real_panel(self, *args, **kwargs)
        HOLDER["panel"] = self

    ask_panel.AskPanel.__init__ = panel_init
    ask_panel.AskPanel.owns_foreground = lambda self: panel_in_front()

    real_activate = ask_panel._PanelGuard.activate
    real_show = ask_panel._PanelGuard.show_no_activate

    def activate(self, top) -> None:
        real_activate(self, top)
        HOLDER["panel_front"] = True

    def show_no_activate(self, top) -> None:
        real_show(self, top)
        HOLDER["panel_front"] = False

    ask_panel._PanelGuard.activate = activate
    ask_panel._PanelGuard.show_no_activate = show_no_activate
    ask_panel._mouse_buttons_down = lambda: HOLDER.get("mouse", False)
    ask_panel._cursor_pos = lambda: (-30000, -30000)

    real_icon = pystray.Icon.__init__

    def icon_init(self, *args, **kwargs) -> None:
        real_icon(self, *args, **kwargs)
        HOLDER["icon"] = self

    pystray.Icon.__init__ = icon_init
    pystray.Icon.notify = lambda self, message, title=None: record(
        "notifications", title=title, message=message)


if __name__ == "__main__":
    extra = sys.argv[2:]
    install_stand_ins()
    from bridge import early  # after the stand-ins, because it takes the keyboard's class

    if "--second" in extra:  # a second start of the app, or --quit
        extra.remove("--second")
        sys.exit(passport.main(extra, early=early.begin(extra)))
    die_together()
    if RUN["hermes"] == "stub":
        HERMES.start()
    start_control()
    sys.exit(passport.main(extra, early=early.begin(extra)))
