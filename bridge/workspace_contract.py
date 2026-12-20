"""The data contract for the Passport workspace: threads, turns, tasks, artifacts, versions.

Every other workspace module builds on these types. The store (workspace_store.py)
saves them, the previewer (doc_preview.py) renders artifact versions, and the window
(workspace_window.py) shows them. Keep this module free of I/O and UI imports.

Privacy rules that every implementation keeps:
- A thread with ``off_record=True`` is never written to disk. It lives in memory only
  and disappears when Passport quits or the thread is closed.
- Logs (bridge.log) get event names and counts only, never titles, text or paths.
- Deleting a thread removes Passport's own copies (version files under the store
  folder) and its rows. It never deletes or changes the user's original documents.
- A thread's follow-up context is built only from that thread's own turns.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol, Sequence, Tuple

# -- enums as plain strings (stable, stored in SQLite) ------------------------

TURN_ROLES = ("user", "assistant", "system")
# How a user turn arrived.
TURN_INPUTS = ("keyboard", "voice")
# What answered a turn: an Ask (question) or a Task (computer use / file work).
TURN_KINDS = ("ask", "task")
TASK_STATES = (
    "starting", "working", "waiting", "confirm", "done", "partial", "failed", "stopped",
)
FINAL_TASK_STATES = ("done", "partial", "failed", "stopped")
# Where an artifact version came from.
VERSION_ORIGINS = ("original", "task", "user")
# Units a preview splits a document into, which the user can select to direct an edit.
UNIT_KINDS = ("slide", "sheet", "section", "page", "image", "text")


def new_id() -> str:
    return uuid.uuid4().hex


# -- records ------------------------------------------------------------------


@dataclass(frozen=True)
class Thread:
    id: str
    title: str
    scope_id: str  # "personal", "work", ... or "temporary" for off the record
    created_at: float  # time.time()
    updated_at: float
    off_record: bool = False
    deleted: bool = False  # soft-deleted, in Recently deleted until purged


@dataclass(frozen=True)
class Turn:
    id: str
    thread_id: str
    seq: int  # 1, 2, 3 ... within the thread
    role: str  # TURN_ROLES
    kind: str  # TURN_KINDS
    text: str
    created_at: float
    input: str = "keyboard"  # TURN_INPUTS, user turns only
    task_id: Optional[str] = None  # set on turns that started or reported a task
    target_unit: Optional[str] = None  # UnitRef.key the user pointed at, e.g. "slide:3"
    artifact_id: Optional[str] = None  # artifact the turn was about


@dataclass(frozen=True)
class TaskStep:
    label: str
    done: bool


@dataclass(frozen=True)
class TaskRecord:
    id: str
    thread_id: str
    goal: str
    state: str  # TASK_STATES
    title: str
    started_at: float
    ended_at: Optional[float] = None
    detail: str = ""
    steps: Tuple[TaskStep, ...] = ()
    needs_approval: bool = False  # state == "confirm": show Allow / Stop


@dataclass(frozen=True)
class Artifact:
    """A document a thread works on: the user's original or a file a task made."""

    id: str
    thread_id: str
    name: str  # display name, e.g. "Q3 review.pptx"
    kind: str  # "pptx", "xlsx", "docx", "pdf", "image", "text", "other"
    source_path: str  # where the user's file lives; never modified by Passport
    created_at: float


@dataclass(frozen=True)
class ArtifactVersion:
    id: str
    artifact_id: str
    number: int  # 1 = the original, 2, 3 ... after each edit
    path: str  # Passport's own copy under the store folder (read-only snapshot)
    origin: str  # VERSION_ORIGINS
    created_at: float
    task_id: Optional[str] = None
    note: str = ""  # short label, e.g. "Restyled slide 3"
    size: int = 0
    sha256: str = ""


@dataclass(frozen=True)
class SearchHit:
    thread_id: str
    thread_title: str
    snippet: str  # short excerpt around the match
    turn_id: Optional[str] = None
    updated_at: float = 0.0


# -- preview model --------------------------------------------------------------


@dataclass(frozen=True)
class UnitRef:
    """One selectable piece of a document: a slide, a sheet, a section, a page."""

    kind: str  # UNIT_KINDS
    index: int  # 1-based
    title: str = ""

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.index}"

    def describe(self) -> str:
        """Words a goal can use, e.g. 'slide 3 ("Revenue")'."""
        base = f"{self.kind} {self.index}"
        return f'{base} ("{self.title}")' if self.title else base


@dataclass(frozen=True)
class PreviewUnit:
    ref: UnitRef
    text: str = ""  # plain text of the unit (titles, bullets, paragraphs)
    image_path: Optional[str] = None  # rendered picture of the unit, when available
    rows: Tuple[Tuple[str, ...], ...] = ()  # cell grid for sheets (first rows/cols)


@dataclass(frozen=True)
class Preview:
    path: str
    kind: str  # same values as Artifact.kind
    units: Tuple[PreviewUnit, ...] = ()
    # Set when no embedded preview is possible; the window shows it with an
    # "Open in <app>" button instead of a blank area.
    fallback: str = ""
    truncated: bool = False


@dataclass(frozen=True)
class UnitChange:
    ref: UnitRef
    change: str  # "added", "removed", "changed", "same"
    before: str = ""
    after: str = ""


@dataclass(frozen=True)
class Comparison:
    left: Preview
    right: Preview
    changes: Tuple[UnitChange, ...] = ()


# -- interfaces -----------------------------------------------------------------


class WorkspaceStore(Protocol):
    """Durable, searchable history. Off-record threads stay in memory only."""

    def create_thread(self, title: str, scope_id: str, off_record: bool = False) -> Thread: ...
    def get_thread(self, thread_id: str) -> Optional[Thread]: ...
    def rename_thread(self, thread_id: str, title: str) -> None: ...
    def recent_threads(self, limit: int = 50, include_deleted: bool = False) -> Sequence[Thread]: ...
    def search(self, query: str, limit: int = 30) -> Sequence[SearchHit]: ...
    def delete_thread(self, thread_id: str) -> None: ...  # soft delete
    def restore_thread(self, thread_id: str) -> None: ...
    def purge_thread(self, thread_id: str) -> None: ...  # rows + Passport copies, never originals
    def add_turn(self, thread_id: str, role: str, kind: str, text: str, *,
                 input: str = "keyboard", task_id: Optional[str] = None,
                 target_unit: Optional[str] = None,
                 artifact_id: Optional[str] = None) -> Turn: ...
    def update_turn_text(self, turn_id: str, text: str) -> None: ...  # streaming final text
    def turns(self, thread_id: str) -> Sequence[Turn]: ...
    def save_task(self, task: TaskRecord) -> None: ...  # insert or replace
    def tasks(self, thread_id: str) -> Sequence[TaskRecord]: ...
    def add_artifact(self, thread_id: str, source_path: str, *, origin: str = "original",
                     task_id: Optional[str] = None, note: str = "") -> Tuple[Artifact, ArtifactVersion]: ...
    def add_version(self, artifact_id: str, file_path: str, *, origin: str = "task",
                    task_id: Optional[str] = None, note: str = "") -> ArtifactVersion: ...
    def artifacts(self, thread_id: str) -> Sequence[Artifact]: ...
    def versions(self, artifact_id: str) -> Sequence[ArtifactVersion]: ...
    def close(self) -> None: ...


class Previewer(Protocol):
    def preview(self, path: str, *, max_units: int = 60) -> Preview: ...
    def compare(self, left_path: str, right_path: str) -> Comparison: ...


# Called on the UI thread by the workspace app when something in a thread changes.
ThreadListener = Callable[[str], None]


@dataclass
class ComposerRequest:
    """What the composer sends: typed or spoken text, aimed at a thread and maybe a unit."""

    thread_id: Optional[str]
    text: str
    input: str = "keyboard"
    artifact_id: Optional[str] = None
    target_unit: Optional[UnitRef] = None
    kind: str = ""  # "" = let the app decide between ask and task
    extra: dict = field(default_factory=dict)
