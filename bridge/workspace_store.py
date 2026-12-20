"""Durable, searchable history for the Passport workspace.

This module implements the ``WorkspaceStore`` protocol from
``workspace_contract.py``. It keeps threads, turns, tasks, artifacts and
artifact versions in a single SQLite database under the app folder, with
full-text search over thread titles and turn text.

Privacy rules this module keeps:
- Off-record threads (``off_record=True`` or ``scope_id == "temporary"``) live
  only in memory inside this store object. Their turns, tasks, artifacts and
  versions never touch the database, and their version copies go to a temp
  folder that ``purge_thread`` and ``close`` remove.
- Nothing here prints or logs titles, text or paths.
- ``add_artifact`` copies the user's file and never writes to ``source_path``.
- ``purge_thread`` deletes Passport's own copies only, never the originals.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from . import config
from .workspace_contract import (
    Artifact,
    ArtifactVersion,
    SearchHit,
    TaskRecord,
    TaskStep,
    Thread,
    Turn,
    new_id,
)

SCHEMA_VERSION = 1
SNIPPET_CHARS = 160


class _OffRecord:
    """In-memory state for one off-record thread."""

    def __init__(self, thread: Thread, folder: str) -> None:
        self.thread = thread
        self.folder = folder
        self.turns: List[Turn] = []
        self.tasks: Dict[str, TaskRecord] = {}
        self.artifacts: Dict[str, Artifact] = {}
        self.versions: Dict[str, List[ArtifactVersion]] = {}


def _sha256_of(path: Path) -> Tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def _escape_fts(query: str) -> str:
    """Turn arbitrary user text into a safe FTS5 query string.

    Each whitespace-separated token is wrapped in double quotes with any inner
    double quote doubled, so FTS syntax characters cannot raise.
    """

    tokens = [tok for tok in query.split() if tok]
    if not tokens:
        return ""
    quoted = []
    for tok in tokens:
        escaped = tok.replace('"', '""')
        quoted.append(f'"{escaped}"')
    return " ".join(quoted)


def _snippet(text: str, query: str) -> str:
    """A short excerpt around the first match of any query token."""

    lower = text.lower()
    pos = -1
    for tok in query.split():
        if not tok:
            continue
        found = lower.find(tok.lower())
        if found != -1 and (pos == -1 or found < pos):
            pos = found
    if pos == -1:
        pos = 0
    if len(text) <= SNIPPET_CHARS:
        return text
    half = SNIPPET_CHARS // 2
    start = max(0, pos - half)
    end = min(len(text), start + SNIPPET_CHARS)
    start = max(0, end - SNIPPET_CHARS)
    return text[start:end]


class SqliteWorkspaceStore:
    """A SQLite-backed ``WorkspaceStore`` with an in-memory off-record side."""

    def __init__(
        self,
        root: Optional[Path] = None,
        *,
        clock=time.time,
        use_fts: Optional[bool] = None,
    ) -> None:
        self._root = Path(root) if root is not None else config.app_dir() / "workspace"
        self._root.mkdir(parents=True, exist_ok=True)
        self._versions_root = self._root / "versions"
        self._versions_root.mkdir(parents=True, exist_ok=True)
        self._db_path = self._root / "workspace.db"
        self._clock = clock
        self._lock = threading.RLock()
        self._off: Dict[str, _OffRecord] = {}
        self._temp_folders: List[str] = []

        self._conn = sqlite3.connect(
            str(self._db_path), check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        # Deleted conversations must not linger in free pages of the database file.
        self._conn.execute("PRAGMA secure_delete=ON")
        self._init_schema()

        if use_fts is None:
            self._use_fts = self._detect_fts()
        else:
            self._use_fts = bool(use_fts)
        self._build_search_index()
        self._backfill_search_index()

    # -- schema -------------------------------------------------------------

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)"
            )
            row = cur.execute("SELECT version FROM schema_version").fetchone()
            if row is None:
                cur.execute(
                    "INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,)
                )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS threads (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    off_record INTEGER NOT NULL DEFAULT 0,
                    deleted INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS turns (
                    id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    text TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    input TEXT NOT NULL DEFAULT 'keyboard',
                    task_id TEXT,
                    target_unit TEXT,
                    artifact_id TEXT
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    state TEXT NOT NULL,
                    title TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    ended_at REAL,
                    detail TEXT NOT NULL DEFAULT '',
                    steps TEXT NOT NULL DEFAULT '[]',
                    needs_approval INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS artifacts (
                    id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS versions (
                    id TEXT PRIMARY KEY,
                    artifact_id TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    path TEXT NOT NULL,
                    origin TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    task_id TEXT,
                    note TEXT NOT NULL DEFAULT '',
                    size INTEGER NOT NULL DEFAULT 0,
                    sha256 TEXT NOT NULL DEFAULT ''
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_turns_thread ON turns(thread_id, seq)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_thread ON tasks(thread_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_artifacts_thread ON artifacts(thread_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_versions_artifact ON versions(artifact_id, number)"
            )

    def _detect_fts(self) -> bool:
        try:
            self._conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS _fts_probe USING fts5(x)"
            )
            self._conn.execute("DROP TABLE IF EXISTS _fts_probe")
            return True
        except sqlite3.OperationalError:
            return False

    def _build_search_index(self) -> None:
        if not self._use_fts:
            return
        with self._lock:
            self._conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5("
                "thread_id UNINDEXED, turn_id UNINDEXED, title, body)"
            )

    # -- helpers ------------------------------------------------------------

    def _now(self) -> float:
        return float(self._clock())

    def _is_off_record(self, thread_id: str) -> bool:
        return thread_id in self._off

    def _row_to_thread(self, row: sqlite3.Row) -> Thread:
        return Thread(
            id=row["id"],
            title=row["title"],
            scope_id=row["scope_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            off_record=bool(row["off_record"]),
            deleted=bool(row["deleted"]),
        )

    def _row_to_turn(self, row: sqlite3.Row) -> Turn:
        return Turn(
            id=row["id"],
            thread_id=row["thread_id"],
            seq=row["seq"],
            role=row["role"],
            kind=row["kind"],
            text=row["text"],
            created_at=row["created_at"],
            input=row["input"],
            task_id=row["task_id"],
            target_unit=row["target_unit"],
            artifact_id=row["artifact_id"],
        )

    def _row_to_task(self, row: sqlite3.Row) -> TaskRecord:
        import json

        try:
            raw_steps = json.loads(row["steps"] or "[]")
        except ValueError:
            raw_steps = []
        steps: List[TaskStep] = []
        if isinstance(raw_steps, list):
            for item in raw_steps:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    steps.append(TaskStep(label=str(item[0]), done=bool(item[1])))
                elif isinstance(item, dict):
                    steps.append(
                        TaskStep(label=str(item.get("label", "")), done=bool(item.get("done")))
                    )
        return TaskRecord(
            id=row["id"],
            thread_id=row["thread_id"],
            goal=row["goal"],
            state=row["state"],
            title=row["title"],
            started_at=row["started_at"],
            ended_at=row["ended_at"],
            detail=row["detail"],
            steps=tuple(steps),
            needs_approval=bool(row["needs_approval"]),
        )

    def _row_to_artifact(self, row: sqlite3.Row) -> Artifact:
        return Artifact(
            id=row["id"],
            thread_id=row["thread_id"],
            name=row["name"],
            kind=row["kind"],
            source_path=row["source_path"],
            created_at=row["created_at"],
        )

    def _row_to_version(self, row: sqlite3.Row) -> ArtifactVersion:
        return ArtifactVersion(
            id=row["id"],
            artifact_id=row["artifact_id"],
            number=row["number"],
            path=row["path"],
            origin=row["origin"],
            created_at=row["created_at"],
            task_id=row["task_id"],
            note=row["note"],
            size=row["size"],
            sha256=row["sha256"],
        )

    def _thread_folder(self, thread_id: str) -> Path:
        return self._versions_root / thread_id

    def _artifact_folder(self, thread_id: str, artifact_id: str) -> Path:
        return self._thread_folder(thread_id) / artifact_id

    def _version_path(self, thread_id: str, artifact_id: str, number: int, ext: str) -> Path:
        return self._artifact_folder(thread_id, artifact_id) / f"v{number}{ext}"

    def _index_turn(self, thread: Thread, turn: Turn) -> None:
        if not self._use_fts:
            return
        self._reindex_thread(thread)

    def _reindex_thread(self, thread: Thread) -> None:
        if not self._use_fts:
            return
        self._conn.execute("DELETE FROM search_index WHERE thread_id = ?", (thread.id,))
        rows = self._conn.execute(
            "SELECT id, text FROM turns WHERE thread_id = ? ORDER BY seq", (thread.id,)
        ).fetchall()
        body = "\n".join(str(row["text"]) for row in rows)
        self._conn.execute(
            "INSERT INTO search_index (thread_id, turn_id, title, body) VALUES (?, ?, ?, ?)",
            (thread.id, None, thread.title, body),
        )

    def _backfill_search_index(self) -> None:
        if not self._use_fts:
            return
        rows = self._conn.execute(
            "SELECT * FROM threads WHERE off_record = 0"
        ).fetchall()
        for row in rows:
            self._reindex_thread(self._row_to_thread(row))

    # -- threads ------------------------------------------------------------

    def create_thread(self, title: str, scope_id: str, off_record: bool = False) -> Thread:
        with self._lock:
            now = self._now()
            off = bool(off_record) or scope_id == "temporary"
            thread = Thread(
                id=new_id(),
                title=str(title),
                scope_id=str(scope_id),
                created_at=now,
                updated_at=now,
                off_record=off,
                deleted=False,
            )
            if off:
                folder = tempfile.mkdtemp(prefix="passport-offrecord-")
                self._temp_folders.append(folder)
                self._off[thread.id] = _OffRecord(thread, folder)
                return thread
            self._conn.execute(
                "INSERT INTO threads (id, title, scope_id, created_at, updated_at, off_record, deleted)"
                " VALUES (?, ?, ?, ?, ?, 0, 0)",
                (thread.id, thread.title, thread.scope_id, now, now),
            )
            self._reindex_thread(thread)
            return thread

    def get_thread(self, thread_id: str) -> Optional[Thread]:
        with self._lock:
            off = self._off.get(thread_id)
            if off is not None:
                return off.thread
            row = self._conn.execute(
                "SELECT * FROM threads WHERE id = ?", (thread_id,)
            ).fetchone()
            return self._row_to_thread(row) if row is not None else None

    def rename_thread(self, thread_id: str, title: str) -> None:
        with self._lock:
            off = self._off.get(thread_id)
            if off is not None:
                from dataclasses import replace

                off.thread = replace(off.thread, title=str(title), updated_at=self._now())
                return
            self._conn.execute(
                "UPDATE threads SET title = ?, updated_at = ? WHERE id = ?",
                (str(title), self._now(), thread_id),
            )
            row = self._conn.execute(
                "SELECT * FROM threads WHERE id = ?", (thread_id,)
            ).fetchone()
            if row is not None:
                self._reindex_thread(self._row_to_thread(row))

    def recent_threads(
        self, limit: int = 50, include_deleted: bool = False
    ) -> Sequence[Thread]:
        with self._lock:
            results: List[Thread] = []
            for off in self._off.values():
                if off.thread.deleted and not include_deleted:
                    continue
                results.append(off.thread)
            rows = self._conn.execute(
                "SELECT * FROM threads WHERE off_record = 0"
                + ("" if include_deleted else " AND deleted = 0")
                + " ORDER BY updated_at DESC"
            ).fetchall()
            results.extend(self._row_to_thread(row) for row in rows)
            results.sort(key=lambda t: t.updated_at, reverse=True)
            if limit is not None and limit >= 0:
                results = results[:limit]
            return results

    def search(self, query: str, limit: int = 30) -> Sequence[SearchHit]:
        query = str(query)
        if not query.strip():
            return []
        with self._lock:
            hits: List[SearchHit] = []
            if self._use_fts:
                hits = self._search_fts(query, limit)
            else:
                hits = self._search_like(query, limit)
            hits.sort(key=lambda h: h.updated_at, reverse=True)
            return hits[:limit]

    def _search_fts(self, query: str, limit: int) -> List[SearchHit]:
        match = _escape_fts(query)
        if not match:
            return []
        try:
            rows = self._conn.execute(
                "SELECT thread_id, turn_id, title, body FROM search_index"
                " WHERE search_index MATCH ? ORDER BY rowid",
                (match,),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        return self._rows_to_hits(rows, query, limit)

    def _search_like(self, query: str, limit: int) -> List[SearchHit]:
        tokens = [tok for tok in query.split() if tok]
        if not tokens:
            return []
        threads = self._conn.execute(
            "SELECT * FROM threads WHERE deleted = 0 AND off_record = 0"
        ).fetchall()
        hits: List[SearchHit] = []
        for trow in threads:
            thread = self._row_to_thread(trow)
            turn_rows = self._conn.execute(
                "SELECT id, text FROM turns WHERE thread_id = ? ORDER BY seq",
                (thread.id,),
            ).fetchall()
            body = "\n".join(str(r["text"]) for r in turn_rows)
            haystack = (thread.title + "\n" + body).lower()
            if not all(tok.lower() in haystack for tok in tokens):
                continue
            if body and any(tok.lower() in body.lower() for tok in tokens):
                snippet = _snippet(body, query)
                turn_id = next(
                    (r["id"] for r in turn_rows if any(tok.lower() in str(r["text"]).lower() for tok in tokens)),
                    None,
                )
            else:
                snippet = _snippet(thread.title, query)
                turn_id = None
            hits.append(
                SearchHit(
                    thread_id=thread.id,
                    thread_title=thread.title,
                    snippet=snippet,
                    turn_id=turn_id,
                    updated_at=thread.updated_at,
                )
            )
        return hits

    def _rows_to_hits(self, rows, query: str, limit: int) -> List[SearchHit]:
        hits: List[SearchHit] = []
        seen_threads = set()
        for row in rows:
            thread_id = row["thread_id"]
            if thread_id in seen_threads:
                continue
            trow = self._conn.execute(
                "SELECT * FROM threads WHERE id = ? AND deleted = 0 AND off_record = 0",
                (thread_id,),
            ).fetchone()
            if trow is None:
                continue
            seen_threads.add(thread_id)
            thread = self._row_to_thread(trow)
            body = row["body"] or ""
            title = row["title"] or thread.title
            if body and any(tok.lower() in body.lower() for tok in query.split() if tok):
                snippet = _snippet(body, query)
            else:
                snippet = _snippet(title, query)
            hits.append(
                SearchHit(
                    thread_id=thread_id,
                    thread_title=thread.title,
                    snippet=snippet,
                    turn_id=row["turn_id"],
                    updated_at=thread.updated_at,
                )
            )
        return hits

    def delete_thread(self, thread_id: str) -> None:
        with self._lock:
            off = self._off.get(thread_id)
            if off is not None:
                from dataclasses import replace

                off.thread = replace(off.thread, deleted=True)
                return
            self._conn.execute(
                "UPDATE threads SET deleted = 1, updated_at = ? WHERE id = ?",
                (self._now(), thread_id),
            )
            if self._use_fts:
                self._conn.execute(
                    "DELETE FROM search_index WHERE thread_id = ?", (thread_id,)
                )

    def restore_thread(self, thread_id: str) -> None:
        with self._lock:
            off = self._off.get(thread_id)
            if off is not None:
                from dataclasses import replace

                off.thread = replace(off.thread, deleted=False)
                return
            self._conn.execute(
                "UPDATE threads SET deleted = 0, updated_at = ? WHERE id = ?",
                (self._now(), thread_id),
            )
            row = self._conn.execute(
                "SELECT * FROM threads WHERE id = ?", (thread_id,)
            ).fetchone()
            if row is not None:
                self._reindex_thread(self._row_to_thread(row))

    def purge_thread(self, thread_id: str) -> None:
        with self._lock:
            off = self._off.get(thread_id)
            if off is not None:
                self._purge_off_record(thread_id, off)
                return
            self._conn.execute("DELETE FROM turns WHERE thread_id = ?", (thread_id,))
            self._conn.execute("DELETE FROM tasks WHERE thread_id = ?", (thread_id,))
            art_rows = self._conn.execute(
                "SELECT id FROM artifacts WHERE thread_id = ?", (thread_id,)
            ).fetchall()
            for art in art_rows:
                self._conn.execute(
                    "DELETE FROM versions WHERE artifact_id = ?", (art["id"],)
                )
            self._conn.execute("DELETE FROM artifacts WHERE thread_id = ?", (thread_id,))
            self._conn.execute("DELETE FROM threads WHERE id = ?", (thread_id,))
            if self._use_fts:
                self._conn.execute(
                    "DELETE FROM search_index WHERE thread_id = ?", (thread_id,)
                )
            self._remove_thread_folder(thread_id)

    def _remove_thread_folder(self, thread_id: str) -> None:
        folder = self._thread_folder(thread_id)
        try:
            resolved = folder.resolve()
            root_resolved = self._versions_root.resolve()
        except OSError:
            return
        if root_resolved == resolved or root_resolved not in resolved.parents:
            return
        if not folder.exists():
            return
        for dirpath, _dirnames, filenames in os.walk(folder):
            for name in filenames:
                target = Path(dirpath) / name
                try:
                    os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
                except OSError:
                    pass
        shutil.rmtree(folder, ignore_errors=True)

    def _purge_off_record(self, thread_id: str, off: _OffRecord) -> None:
        folder = Path(off.folder)
        try:
            resolved = folder.resolve()
            root_resolved = self._versions_root.resolve()
        except OSError:
            resolved = folder
            root_resolved = self._versions_root
        for dirpath, _dirnames, filenames in os.walk(folder):
            for name in filenames:
                try:
                    os.chmod(Path(dirpath) / name, stat.S_IWRITE | stat.S_IREAD)
                except OSError:
                    pass
        shutil.rmtree(folder, ignore_errors=True)
        if off.folder in self._temp_folders:
            self._temp_folders.remove(off.folder)
        self._off.pop(thread_id, None)

    # -- turns --------------------------------------------------------------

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
        with self._lock:
            now = self._now()
            off = self._off.get(thread_id)
            if off is not None:
                seq = len(off.turns) + 1
                turn = Turn(
                    id=new_id(),
                    thread_id=thread_id,
                    seq=seq,
                    role=str(role),
                    kind=str(kind),
                    text=str(text),
                    created_at=now,
                    input=str(input),
                    task_id=task_id,
                    target_unit=target_unit,
                    artifact_id=artifact_id,
                )
                off.turns.append(turn)
                return turn
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM turns WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            seq = int(row["m"]) + 1
            turn = Turn(
                id=new_id(),
                thread_id=thread_id,
                seq=seq,
                role=str(role),
                kind=str(kind),
                text=str(text),
                created_at=now,
                input=str(input),
                task_id=task_id,
                target_unit=target_unit,
                artifact_id=artifact_id,
            )
            self._conn.execute(
                "INSERT INTO turns (id, thread_id, seq, role, kind, text, created_at, input,"
                " task_id, target_unit, artifact_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    turn.id,
                    turn.thread_id,
                    turn.seq,
                    turn.role,
                    turn.kind,
                    turn.text,
                    turn.created_at,
                    turn.input,
                    turn.task_id,
                    turn.target_unit,
                    turn.artifact_id,
                ),
            )
            self._conn.execute(
                "UPDATE threads SET updated_at = ? WHERE id = ?", (now, thread_id)
            )
            trow = self._conn.execute(
                "SELECT * FROM threads WHERE id = ?", (thread_id,)
            ).fetchone()
            if trow is not None:
                self._index_turn(self._row_to_thread(trow), turn)
            return turn

    def update_turn_text(self, turn_id: str, text: str) -> None:
        with self._lock:
            for off in self._off.values():
                for idx, turn in enumerate(off.turns):
                    if turn.id == turn_id:
                        from dataclasses import replace

                        off.turns[idx] = replace(turn, text=str(text))
                        return
            row = self._conn.execute(
                "SELECT thread_id FROM turns WHERE id = ?", (turn_id,)
            ).fetchone()
            if row is None:
                return
            self._conn.execute(
                "UPDATE turns SET text = ? WHERE id = ?", (str(text), turn_id)
            )
            trow = self._conn.execute(
                "SELECT * FROM threads WHERE id = ?", (row["thread_id"],)
            ).fetchone()
            if trow is not None:
                self._reindex_thread(self._row_to_thread(trow))

    def turns(self, thread_id: str) -> Sequence[Turn]:
        with self._lock:
            off = self._off.get(thread_id)
            if off is not None:
                return list(off.turns)
            rows = self._conn.execute(
                "SELECT * FROM turns WHERE thread_id = ? ORDER BY seq", (thread_id,)
            ).fetchall()
            return [self._row_to_turn(row) for row in rows]

    # -- tasks --------------------------------------------------------------

    def save_task(self, task: TaskRecord) -> None:
        import json

        with self._lock:
            off = self._off.get(task.thread_id)
            steps_json = json.dumps([[s.label, bool(s.done)] for s in task.steps])
            if off is not None:
                off.tasks[task.id] = task
                return
            self._conn.execute(
                "INSERT OR REPLACE INTO tasks (id, thread_id, goal, state, title, started_at,"
                " ended_at, detail, steps, needs_approval) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task.id,
                    task.thread_id,
                    task.goal,
                    task.state,
                    task.title,
                    task.started_at,
                    task.ended_at,
                    task.detail,
                    steps_json,
                    1 if task.needs_approval else 0,
                ),
            )
            self._conn.execute(
                "UPDATE threads SET updated_at = ? WHERE id = ?",
                (self._now(), task.thread_id),
            )

    def tasks(self, thread_id: str) -> Sequence[TaskRecord]:
        with self._lock:
            off = self._off.get(thread_id)
            if off is not None:
                return list(off.tasks.values())
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE thread_id = ? ORDER BY started_at", (thread_id,)
            ).fetchall()
            return [self._row_to_task(row) for row in rows]

    # -- artifacts and versions --------------------------------------------

    def _copy_snapshot(self, source: Path, dest: Path) -> Tuple[int, str]:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
        size, digest = _sha256_of(dest)
        try:
            os.chmod(dest, stat.S_IREAD)
        except OSError:
            pass
        return size, digest

    def _off_artifact_folder(self, off: _OffRecord, artifact_id: str) -> Path:
        return Path(off.folder) / artifact_id

    def add_artifact(
        self,
        thread_id: str,
        source_path: str,
        *,
        origin: str = "original",
        task_id: Optional[str] = None,
        note: str = "",
    ) -> Tuple[Artifact, ArtifactVersion]:
        source = Path(source_path)
        if not source.is_file():
            raise FileNotFoundError(str(source_path))
        with self._lock:
            now = self._now()
            artifact_id = new_id()
            name = source.name
            kind = _kind_of(name)
            off = self._off.get(thread_id)
            if off is not None:
                artifact = Artifact(
                    id=artifact_id,
                    thread_id=thread_id,
                    name=name,
                    kind=kind,
                    source_path=str(source_path),
                    created_at=now,
                )
                dest = self._off_artifact_folder(off, artifact_id) / f"v1{source.suffix}"
                size, digest = self._copy_snapshot(source, dest)
                version = ArtifactVersion(
                    id=new_id(),
                    artifact_id=artifact_id,
                    number=1,
                    path=str(dest),
                    origin="original" if origin == "original" else origin,
                    created_at=now,
                    task_id=task_id,
                    note=note,
                    size=size,
                    sha256=digest,
                )
                off.artifacts[artifact_id] = artifact
                off.versions[artifact_id] = [version]
                return artifact, version
            artifact = Artifact(
                id=artifact_id,
                thread_id=thread_id,
                name=name,
                kind=kind,
                source_path=str(source_path),
                created_at=now,
            )
            dest = self._version_path(thread_id, artifact_id, 1, source.suffix)
            size, digest = self._copy_snapshot(source, dest)
            version = ArtifactVersion(
                id=new_id(),
                artifact_id=artifact_id,
                number=1,
                path=str(dest),
                origin="original" if origin == "original" else origin,
                created_at=now,
                task_id=task_id,
                note=note,
                size=size,
                sha256=digest,
            )
            self._conn.execute(
                "INSERT INTO artifacts (id, thread_id, name, kind, source_path, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (artifact.id, thread_id, name, kind, str(source_path), now),
            )
            self._conn.execute(
                "INSERT INTO versions (id, artifact_id, number, path, origin, created_at,"
                " task_id, note, size, sha256) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    version.id,
                    artifact_id,
                    version.number,
                    version.path,
                    version.origin,
                    version.created_at,
                    version.task_id,
                    version.note,
                    version.size,
                    version.sha256,
                ),
            )
            self._conn.execute(
                "UPDATE threads SET updated_at = ? WHERE id = ?", (now, thread_id)
            )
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
        source = Path(file_path)
        if not source.is_file():
            raise FileNotFoundError(str(file_path))
        with self._lock:
            now = self._now()
            for off in self._off.values():
                if artifact_id in off.artifacts:
                    existing = off.versions.get(artifact_id, [])
                    number = (existing[-1].number if existing else 0) + 1
                    dest = self._off_artifact_folder(off, artifact_id) / f"v{number}{source.suffix}"
                    size, digest = self._copy_snapshot(source, dest)
                    version = ArtifactVersion(
                        id=new_id(),
                        artifact_id=artifact_id,
                        number=number,
                        path=str(dest),
                        origin=origin,
                        created_at=now,
                        task_id=task_id,
                        note=note,
                        size=size,
                        sha256=digest,
                    )
                    off.versions.setdefault(artifact_id, []).append(version)
                    return version
            arow = self._conn.execute(
                "SELECT thread_id FROM artifacts WHERE id = ?", (artifact_id,)
            ).fetchone()
            if arow is None:
                raise KeyError(str(artifact_id))
            thread_id = arow["thread_id"]
            row = self._conn.execute(
                "SELECT COALESCE(MAX(number), 0) AS m FROM versions WHERE artifact_id = ?",
                (artifact_id,),
            ).fetchone()
            number = int(row["m"]) + 1
            dest = self._version_path(thread_id, artifact_id, number, source.suffix)
            size, digest = self._copy_snapshot(source, dest)
            version = ArtifactVersion(
                id=new_id(),
                artifact_id=artifact_id,
                number=number,
                path=str(dest),
                origin=origin,
                created_at=now,
                task_id=task_id,
                note=note,
                size=size,
                sha256=digest,
            )
            self._conn.execute(
                "INSERT INTO versions (id, artifact_id, number, path, origin, created_at,"
                " task_id, note, size, sha256) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    version.id,
                    artifact_id,
                    version.number,
                    version.path,
                    version.origin,
                    version.created_at,
                    version.task_id,
                    version.note,
                    version.size,
                    version.sha256,
                ),
            )
            self._conn.execute(
                "UPDATE threads SET updated_at = ? WHERE id = ?", (now, thread_id)
            )
            return version

    def artifacts(self, thread_id: str) -> Sequence[Artifact]:
        with self._lock:
            off = self._off.get(thread_id)
            if off is not None:
                return list(off.artifacts.values())
            rows = self._conn.execute(
                "SELECT * FROM artifacts WHERE thread_id = ? ORDER BY created_at", (thread_id,)
            ).fetchall()
            return [self._row_to_artifact(row) for row in rows]

    def versions(self, artifact_id: str) -> Sequence[ArtifactVersion]:
        with self._lock:
            for off in self._off.values():
                if artifact_id in off.artifacts:
                    return list(off.versions.get(artifact_id, []))
            rows = self._conn.execute(
                "SELECT * FROM versions WHERE artifact_id = ? ORDER BY number", (artifact_id,)
            ).fetchall()
            return [self._row_to_version(row) for row in rows]

    # -- lifecycle ----------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            for thread_id in list(self._off.keys()):
                off = self._off[thread_id]
                folder = Path(off.folder)
                for dirpath, _dirnames, filenames in os.walk(folder):
                    for name in filenames:
                        try:
                            os.chmod(Path(dirpath) / name, stat.S_IWRITE | stat.S_IREAD)
                        except OSError:
                            pass
                shutil.rmtree(folder, ignore_errors=True)
            self._off.clear()
            self._temp_folders.clear()
            try:
                self._conn.close()
            except sqlite3.Error:
                pass


def _kind_of(name: str) -> str:
    ext = Path(name).suffix.lower().lstrip(".")
    mapping = {
        "pptx": "pptx",
        "ppt": "pptx",
        "xlsx": "xlsx",
        "xls": "xlsx",
        "csv": "xlsx",
        "docx": "docx",
        "doc": "docx",
        "pdf": "pdf",
        "png": "image",
        "jpg": "image",
        "jpeg": "image",
        "gif": "image",
        "bmp": "image",
        "webp": "image",
        "txt": "text",
        "md": "text",
    }
    return mapping.get(ext, "other")
