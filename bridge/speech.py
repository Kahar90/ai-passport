"""The speech models, where they are kept, and what the user set for dictation.

Everything is Passport's own: the choices are in ``config.json`` and new models go to the
``models`` folder next to it. Models that Minutes or Handy downloaded are in the Hugging Face
folder that those apps share, and Passport uses them from there.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, List, Optional, Tuple

from . import config, secret

MAX_WORDS = 1000
MAX_WORD_CHARS = 500
CHUNK = 1 << 20
SPARE_BYTES = 500_000_000


@dataclass(frozen=True)
class Model:
    id: str
    name: str
    about: str
    repo: str
    revision: str
    file: str
    size: int
    sha256: str

    @property
    def url(self) -> str:
        return f"https://huggingface.co/{self.repo}/resolve/{self.revision}/{self.file}"


MODELS = (
    Model(
        "qwen3-asr-1.7b", "Qwen3-ASR 1.7B", "Best accuracy, 1.5 GB",
        "handy-computer/Qwen3-ASR-1.7B-gguf", "0e0a596e3959c3f3f2ab7d443a5b6f0f4a4bba6f",
        "Qwen3-ASR-1.7B-Q5_K_M.gguf", 1_517_290_464,
        "034c557fe92ff8fcd9a9c041cbdaad347be0a86a58d3a348f63cf3f0180879d0",
    ),
    Model(
        "qwen3-asr-0.6b", "Qwen3-ASR 0.6B", "For a computer with little memory, 0.9 GB",
        "handy-computer/Qwen3-ASR-0.6B-gguf", "7e7c69a577fa2725dfedbe34b5e999336e30a19b",
        "Qwen3-ASR-0.6B-Q8_0.gguf", 850_423_456,
        "f081b2d5e23bd669d92cc331d722a8a0681943b8e6f34b48996fd5c319b5acd8",
    ),
)


@dataclass(frozen=True)
class SpeechSettings:
    """What the speech engine needs for a dictation."""

    model_path: str
    vocabulary: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Polishing:
    """The AI service that tidies dictated text."""

    address: str = "https://api.deepseek.com"
    model: str = "deepseek-flash"
    key: str = ""


# Models


def models_dir() -> Path:
    return config.app_dir() / "models"


def find(model: Model) -> Optional[Path]:
    """Where this model is on the computer, or None before it is downloaded."""

    shared = Path.home() / ".cache" / "huggingface" / "hub" / ("models--" + model.repo.replace("/", "--"))
    for path in (models_dir() / model.file, *sorted(shared.glob(f"snapshots/*/{model.file}"))):
        try:
            if path.stat().st_size == model.size:
                return path
        except OSError:
            continue
    return None


def chosen() -> Optional[Model]:
    """The model in use: the chosen one, or any that is there when that one is gone."""

    saved = _saved("speech").get("model")
    for model in sorted(MODELS, key=lambda model: model.id != saved):
        if find(model) is not None:
            return model
    return None


on_choice: Callable[[], None] = lambda: None  # the app loads the new model at once


def choose(model: Model) -> None:
    _save("speech", model=model.id)
    on_choice()


def load_settings() -> Optional[SpeechSettings]:
    """What the next dictation uses, or None without a speech model."""

    model = chosen()
    path = find(model) if model is not None else None
    return SpeechSettings(str(path), tuple(words())) if path is not None else None


class Stopped(Exception):
    """The user stopped the download."""


def _fetch(url: str, start: int) -> Any:
    from urllib.request import Request, urlopen

    return urlopen(Request(url, headers={"Range": f"bytes={start}-"} if start else {}), timeout=30)


def download(
    model: Model,
    on_progress: Callable[[int], None],
    stop: threading.Event,
    fetch: Callable[[str, int], Any] = _fetch,
) -> Path:
    """Download and check a model. A download that broke off goes on where it ended."""

    folder = models_dir()
    folder.mkdir(parents=True, exist_ok=True)
    target, part = folder / model.file, folder / (model.file + ".part")
    have = part.stat().st_size if part.exists() else 0
    if shutil.disk_usage(folder).free < model.size - have + SPARE_BYTES:
        raise OSError("disk full")
    digest = hashlib.sha256()
    with open(part, "ab+") as writer:
        writer.seek(0)
        while block := writer.read(CHUNK):
            digest.update(block)
        on_progress(have)
        if have < model.size:
            with fetch(model.url, have) as answer:
                if have and answer.status != 206:  # the server sends all of it again
                    writer.truncate(0)
                    digest, have = hashlib.sha256(), 0
                while block := answer.read(CHUNK):
                    if stop.is_set():
                        raise Stopped
                    writer.write(block)
                    digest.update(block)
                    have += len(block)
                    on_progress(have)
    if have < model.size:
        raise OSError("the connection broke off")
    if digest.hexdigest() != model.sha256:
        part.unlink()
        raise ValueError("the download is damaged")
    os.replace(part, target)
    return target


class Downloads:
    """The one download that runs, for every window that shows it."""

    def __init__(self, download: Callable[..., Path] = download) -> None:
        self._download = download
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.model: Optional[Model] = None
        self.done = 0
        self.error = ""

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, model: Model) -> None:
        if self.running:
            return
        self._stop = threading.Event()
        self.model, self.done, self.error = model, 0, ""
        self._thread = threading.Thread(target=self._run, args=(model, self._stop),
                                        name="passport-model", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self, model: Model, stop: threading.Event) -> None:
        def progress(done: int) -> None:
            self.done = done

        try:
            self._download(model, progress, stop)
            choose(model)
            print("speech_model downloaded", flush=True)
        except Stopped:
            pass
        except Exception as exc:
            print(f"speech_model {type(exc).__name__}", flush=True)
            self.error = (
                "There is not enough room on the disk." if str(exc) == "disk full"
                else "The download was damaged. Start it again." if isinstance(exc, ValueError)
                else "The download stopped. Check the internet connection and start it again."
            )


downloads = Downloads()


# The user's own spellings


def clean_words(raw: Any) -> List[str]:
    """Every usable word once, in the user's order."""

    words = (word.strip() for word in raw if isinstance(word, str)) if isinstance(raw, (list, tuple)) else ()
    return list(dict.fromkeys(w for w in words if w and len(w) <= MAX_WORD_CHARS and "\x00" not in w))[:MAX_WORDS]


def words() -> List[str]:
    return clean_words(_saved("speech").get("words"))


def save_words(new: Iterable[str]) -> None:
    _save("speech", words=clean_words(list(new)))


# Polishing


def polishing() -> Polishing:
    saved = _saved("polishing")
    values = {name: saved[name].strip() for name in ("address", "model")
              if isinstance(saved.get(name), str) and saved[name].strip()}
    return Polishing(**values, key=secret.unlock(saved.get("key")))


def save_polishing(new: Polishing) -> None:
    _save("polishing", address=new.address.strip(), model=new.model.strip(),
          key=secret.lock(new.key.strip()) if new.key.strip() else "")


def _saved(section: str) -> dict:
    value = config.read_raw().get(section)
    return value if isinstance(value, dict) else {}


def _save(section: str, **changes: Any) -> None:
    config.change_key(section, lambda old: {**(old if isinstance(old, dict) else {}), **changes})


# From Minutes


def minutes_store() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(base) / "com.local.minutes" / "settings_store.json"


def take_over_from_minutes() -> bool:
    """Copy what the user had set in Minutes, once. Passport used those settings up to 0.20."""

    raw = config.read_raw()
    if not raw or "speech" in raw:
        return False
    try:
        old = json.loads(minutes_store().read_text("utf-8"))["settings"]
        provider = old.get("post_process_provider_id")
        service = next((p for p in old.get("post_process_providers") or () if p.get("id") == provider), {})
        key = (old.get("post_process_api_keys") or {}).get(provider)
        name = (old.get("post_process_models") or {}).get(provider)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False
    if key and service.get("base_url") and service.get("api_format", "openai") == "openai":
        save_polishing(Polishing(service["base_url"], name or "", key))
    selected = str(old.get("selected_model") or "").replace("\\", "/").rsplit("/", 1)[-1]
    model = next((model for model in MODELS if model.file == selected), MODELS[0])
    _save("speech", model=model.id, words=clean_words(old.get("custom_words")))
    return True
