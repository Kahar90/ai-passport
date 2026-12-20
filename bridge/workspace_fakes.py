"""In-memory fakes for the workspace window: a store and a previewer.

These implement the protocols in ``workspace_contract`` without any disk I/O
for history. ``FakePreviewer`` writes slide-like PNGs to a temp dir so the
window can show real images. Nothing here touches user data.
"""

from __future__ import annotations

import hashlib
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw

from .workspace_contract import (
    Artifact,
    ArtifactVersion,
    Comparison,
    Preview,
    PreviewUnit,
    SearchHit,
    TaskRecord,
    Thread,
    Turn,
    UnitChange,
    UnitRef,
    new_id,
)


def _now() -> float:
    return time.time()


class MemoryStore:
    """A ``WorkspaceStore`` that keeps everything in Python dicts.

    Off-record threads are kept in memory like the rest, which is exactly the
    contract: they never reach disk. The fake never writes anything.
    """

    def __init__(self) -> None:
        self._threads: Dict[str, Thread] = {}
        self._turns: Dict[str, List[Turn]] = {}
        self._tasks: Dict[str, List[TaskRecord]] = {}
        self._artifacts: Dict[str, Artifact] = {}
        self._versions: Dict[str, List[ArtifactVersion]] = {}
        self._seq: Dict[str, int] = {}

    # -- threads ---------------------------------------------------------
    def create_thread(
        self, title: str, scope_id: str, off_record: bool = False
    ) -> Thread:
        thread = Thread(
            id=new_id(),
            title=title,
            scope_id=scope_id,
            created_at=_now(),
            updated_at=_now(),
            off_record=off_record,
            deleted=False,
        )
        self._threads[thread.id] = thread
        self._turns.setdefault(thread.id, [])
        self._tasks.setdefault(thread.id, [])
        self._seq[thread.id] = 0
        return thread

    def get_thread(self, thread_id: str) -> Optional[Thread]:
        return self._threads.get(thread_id)

    def rename_thread(self, thread_id: str, title: str) -> None:
        thread = self._threads.get(thread_id)
        if thread is None:
            return
        self._threads[thread_id] = Thread(
            id=thread.id,
            title=title,
            scope_id=thread.scope_id,
            created_at=thread.created_at,
            updated_at=_now(),
            off_record=thread.off_record,
            deleted=thread.deleted,
        )

    def recent_threads(
        self, limit: int = 50, include_deleted: bool = False
    ) -> Sequence[Thread]:
        items = [
            t
            for t in self._threads.values()
            if include_deleted or not t.deleted
        ]
        items.sort(key=lambda t: t.updated_at, reverse=True)
        return items[:limit]

    def search(self, query: str, limit: int = 30) -> Sequence[SearchHit]:
        needle = (query or "").strip().lower()
        if not needle:
            return []
        hits: List[SearchHit] = []
        for thread in self._threads.values():
            if thread.deleted:
                continue
            if needle in thread.title.lower():
                hits.append(
                    SearchHit(
                        thread_id=thread.id,
                        thread_title=thread.title,
                        snippet=thread.title,
                        updated_at=thread.updated_at,
                    )
                )
                continue
            for turn in self._turns.get(thread.id, []):
                if needle in turn.text.lower():
                    idx = turn.text.lower().find(needle)
                    start = max(0, idx - 20)
                    snippet = turn.text[start : idx + len(needle) + 20]
                    hits.append(
                        SearchHit(
                            thread_id=thread.id,
                            thread_title=thread.title,
                            snippet=snippet.strip(),
                            turn_id=turn.id,
                            updated_at=thread.updated_at,
                        )
                    )
                    break
        hits.sort(key=lambda h: h.updated_at, reverse=True)
        return hits[:limit]

    def delete_thread(self, thread_id: str) -> None:
        thread = self._threads.get(thread_id)
        if thread is None:
            return
        self._threads[thread_id] = Thread(
            id=thread.id,
            title=thread.title,
            scope_id=thread.scope_id,
            created_at=thread.created_at,
            updated_at=thread.updated_at,
            off_record=thread.off_record,
            deleted=True,
        )

    def restore_thread(self, thread_id: str) -> None:
        thread = self._threads.get(thread_id)
        if thread is None:
            return
        self._threads[thread_id] = Thread(
            id=thread.id,
            title=thread.title,
            scope_id=thread.scope_id,
            created_at=thread.created_at,
            updated_at=thread.updated_at,
            off_record=thread.off_record,
            deleted=False,
        )

    def purge_thread(self, thread_id: str) -> None:
        self._threads.pop(thread_id, None)
        self._turns.pop(thread_id, None)
        self._tasks.pop(thread_id, None)
        self._seq.pop(thread_id, None)
        for aid in [a.id for a in self._artifacts.values() if a.thread_id == thread_id]:
            self._artifacts.pop(aid, None)
            self._versions.pop(aid, None)

    # -- turns -----------------------------------------------------------
    def add_turn(
        self,
        thread_id: str,
        role: str,
        kind: str,
        text: str,
        *,
        input: str = "keyboard",
        task_id: Optional[str] = None,
        target_unit: Optional[str] = None,
        artifact_id: Optional[str] = None,
    ) -> Turn:
        seq = self._seq.get(thread_id, 0) + 1
        self._seq[thread_id] = seq
        turn = Turn(
            id=new_id(),
            thread_id=thread_id,
            seq=seq,
            role=role,
            kind=kind,
            text=text,
            created_at=_now(),
            input=input,
            task_id=task_id,
            target_unit=target_unit,
            artifact_id=artifact_id,
        )
        self._turns.setdefault(thread_id, []).append(turn)
        return turn

    def update_turn_text(self, turn_id: str, text: str) -> None:
        for thread_id, turns in self._turns.items():
            for i, turn in enumerate(turns):
                if turn.id == turn_id:
                    turns[i] = Turn(
                        id=turn.id,
                        thread_id=turn.thread_id,
                        seq=turn.seq,
                        role=turn.role,
                        kind=turn.kind,
                        text=text,
                        created_at=turn.created_at,
                        input=turn.input,
                        task_id=turn.task_id,
                        target_unit=turn.target_unit,
                        artifact_id=turn.artifact_id,
                    )
                    return

    def turns(self, thread_id: str) -> Sequence[Turn]:
        return list(self._turns.get(thread_id, []))

    # -- tasks -----------------------------------------------------------
    def save_task(self, task: TaskRecord) -> None:
        tasks = self._tasks.setdefault(task.thread_id, [])
        for i, existing in enumerate(tasks):
            if existing.id == task.id:
                tasks[i] = task
                return
        tasks.append(task)

    def tasks(self, thread_id: str) -> Sequence[TaskRecord]:
        return list(self._tasks.get(thread_id, []))

    # -- artifacts -------------------------------------------------------
    def add_artifact(
        self,
        thread_id: str,
        source_path: str,
        *,
        origin: str = "original",
        task_id: Optional[str] = None,
        note: str = "",
    ) -> Tuple[Artifact, ArtifactVersion]:
        path = Path(source_path)
        kind = _kind_from_name(path.name)
        artifact = Artifact(
            id=new_id(),
            thread_id=thread_id,
            name=path.name,
            kind=kind,
            source_path=str(path),
            created_at=_now(),
        )
        self._artifacts[artifact.id] = artifact
        version = ArtifactVersion(
            id=new_id(),
            artifact_id=artifact.id,
            number=1,
            path=str(path),
            origin=origin,
            created_at=_now(),
            task_id=task_id,
            note=note,
            size=_safe_size(path),
            sha256="",
        )
        self._versions.setdefault(artifact.id, []).append(version)
        return artifact, version

    def add_version(
        self,
        artifact_id: str,
        file_path: str,
        *,
        origin: str = "task",
        task_id: Optional[str] = None,
        note: str = "",
    ) -> ArtifactVersion:
        versions = self._versions.setdefault(artifact_id, [])
        number = (versions[-1].number + 1) if versions else 1
        path = Path(file_path)
        version = ArtifactVersion(
            id=new_id(),
            artifact_id=artifact_id,
            number=number,
            path=str(path),
            origin=origin,
            created_at=_now(),
            task_id=task_id,
            note=note,
            size=_safe_size(path),
            sha256="",
        )
        versions.append(version)
        return version

    def artifacts(self, thread_id: str) -> Sequence[Artifact]:
        return [a for a in self._artifacts.values() if a.thread_id == thread_id]

    def versions(self, artifact_id: str) -> Sequence[ArtifactVersion]:
        return list(self._versions.get(artifact_id, []))

    def close(self) -> None:
        pass


def _safe_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _kind_from_name(name: str) -> str:
    suffix = Path(name).suffix.lower().lstrip(".")
    if suffix in ("pptx", "ppt"):
        return "pptx"
    if suffix in ("xlsx", "xls", "csv"):
        return "xlsx"
    if suffix in ("docx", "doc"):
        return "docx"
    if suffix == "pdf":
        return "pdf"
    if suffix in ("png", "jpg", "jpeg", "gif", "bmp", "webp"):
        return "image"
    if suffix in ("txt", "md"):
        return "text"
    return "other"


SLIDE_TITLES = (
    "Q3 at a glance",
    "Revenue by region",
    "What changed",
    "Next quarter",
    "Thank you",
)
SHEET_ROWS = (
    ("Region", "Q2", "Q3", "Change"),
    ("North", "1.2M", "1.5M", "+25%"),
    ("South", "0.9M", "1.1M", "+22%"),
    ("East", "0.7M", "0.8M", "+14%"),
    ("West", "0.6M", "0.7M", "+17%"),
)
DOC_SECTIONS = (
    ("Summary", "Revenue grew across every region this quarter, led by the North."),
    ("Highlights", "Three new enterprise accounts closed in September."),
    ("Risks", "Supply costs remain volatile into the next quarter."),
)


class FakePreviewer:
    """A ``Previewer`` that renders synthetic slides, sheets and documents."""

    def __init__(self, workdir: Optional[str] = None) -> None:
        self._dir = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix="ws-fake-"))
        self._dir.mkdir(parents=True, exist_ok=True)
        self._cache: Dict[str, str] = {}

    # -- protocol --------------------------------------------------------
    def preview(self, path: str, *, max_units: int = 60) -> Preview:
        kind = _kind_from_name(Path(path).name)
        if kind == "pptx":
            return self._slides(path, max_units)
        if kind == "xlsx":
            return self._sheet(path)
        if kind == "docx":
            return self._doc(path)
        if kind == "image":
            return self._image(path)
        return Preview(path=path, kind=kind, fallback="Open in app")

    def compare(self, left_path: str, right_path: str) -> Comparison:
        left = self.preview(left_path)
        right = self.preview(right_path)
        if left_path != right_path and left.kind == "pptx" and right.kind == "pptx":
            return self._slides_compare(left, right)
        changes: List[UnitChange] = []
        right_by_key = {u.ref.key: u for u in right.units}
        for unit in left.units:
            other = right_by_key.get(unit.ref.key)
            if other is None:
                changes.append(UnitChange(unit.ref, "removed", unit.text, ""))
            elif other.text != unit.text:
                changes.append(UnitChange(unit.ref, "changed", unit.text, other.text))
            else:
                changes.append(UnitChange(unit.ref, "same", unit.text, other.text))
        left_keys = {u.ref.key for u in left.units}
        for unit in right.units:
            if unit.ref.key not in left_keys:
                changes.append(UnitChange(unit.ref, "added", "", unit.text))
        return Comparison(left=left, right=right, changes=tuple(changes))

    def _slides_compare(self, left: Preview, right: Preview) -> Comparison:
        """Two deck versions: slide 2 is restyled, and the newer deck adds a slide."""
        before_text = "Revenue by region\nQ2 revenue grew 12% across the North."
        after_text = "Revenue by region\nQ3 revenue grew 25% across the North, led by two new accounts."
        left_units = list(left.units)
        changes: List[UnitChange] = []
        for unit in left_units:
            if unit.ref.index == 2:
                changes.append(UnitChange(unit.ref, "changed", before_text, after_text))
            else:
                changes.append(UnitChange(unit.ref, "same", unit.text, unit.text))
        added_ref = UnitRef(kind="slide", index=len(left_units) + 1, title="Appendix: sources")
        changes.append(UnitChange(
            added_ref, "added", "",
            "Appendix: sources\nData from the regional finance teams, September close.",
        ))
        return Comparison(left=left, right=right, changes=tuple(changes))

    # -- builders --------------------------------------------------------
    def _slides(self, path: str, max_units: int) -> Preview:
        units: List[PreviewUnit] = []
        count = min(len(SLIDE_TITLES), max_units)
        for i in range(count):
            title = SLIDE_TITLES[i]
            image_path = self._slide_png(path, i + 1, title)
            units.append(
                PreviewUnit(
                    ref=UnitRef(kind="slide", index=i + 1, title=title),
                    text=f"{title}\nRevenue grew across every region this quarter.",
                    image_path=image_path,
                )
            )
        return Preview(path=path, kind="pptx", units=tuple(units))

    def _slide_png(self, path: str, index: int, title: str) -> str:
        key = f"{path}#{index}#{title}"
        if key in self._cache:
            return self._cache[key]
        width, height = 640, 360
        image = Image.new("RGB", (width, height), (255, 255, 255))
        draw = ImageDraw.Draw(image)
        draw.rectangle([0, 0, width, 6], fill=(23, 56, 255))
        draw.text((40, 40), title, fill=(14, 15, 18))
        draw.text((40, 90), "Q3 review", fill=(91, 96, 112))
        bar_x = 40
        heights = (90, 140, 110, 170, 130)
        for h in heights:
            draw.rectangle([bar_x, 300 - h, bar_x + 60, 300], fill=(23, 56, 255))
            bar_x += 90
        draw.line([40, 300, width - 40, 300], fill=(230, 232, 238), width=2)
        out = self._dir / f"slide-{hashlib.sha1(key.encode()).hexdigest()[:10]}.png"
        image.save(out)
        self._cache[key] = str(out)
        return str(out)

    def _sheet(self, path: str) -> Preview:
        units = (
            PreviewUnit(
                ref=UnitRef(kind="sheet", index=1, title="Revenue"),
                rows=SHEET_ROWS,
                text="Revenue by region",
            ),
            PreviewUnit(
                ref=UnitRef(kind="sheet", index=2, title="Costs"),
                rows=SHEET_ROWS,
                text="Costs by region",
            ),
        )
        return Preview(path=path, kind="xlsx", units=units)

    def _doc(self, path: str) -> Preview:
        units = tuple(
            PreviewUnit(
                ref=UnitRef(kind="section", index=i + 1, title=title),
                text=body,
            )
            for i, (title, body) in enumerate(DOC_SECTIONS)
        )
        return Preview(path=path, kind="docx", units=units)

    def _image(self, path: str) -> Preview:
        return Preview(
            path=path,
            kind="image",
            units=(
                PreviewUnit(
                    ref=UnitRef(kind="image", index=1, title=Path(path).name),
                    image_path=path,
                ),
            ),
        )
