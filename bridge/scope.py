"""Project and scope isolation for Passport tasks.

A scope is a named context that owns its own task history, so dismissing one
customer's task never leaks context into another scope.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional

from . import config

ScopeKind = Literal["personal", "general", "project", "temporary"]

BUILTIN_SCOPE_IDS = ("personal", "general", "temporary")

SCOPE_ID_MAX = 40
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def normalize_scope_id(raw: str) -> str:
    """A lowercase ASCII slug of at most 40 chars, or ValueError when empty."""
    if not isinstance(raw, str):
        raise ValueError("scope id must be a string")
    slug = _NON_ALNUM.sub("-", raw.lower()).strip("-")
    slug = slug[:SCOPE_ID_MAX].strip("-")
    if not slug:
        raise ValueError("scope id is empty")
    return slug


@dataclass(frozen=True)
class Scope:
    id: str
    label: str
    kind: ScopeKind
    persistent: bool = True


def personal_scope() -> Scope:
    return Scope(id="personal", label="Personal", kind="personal")


def general_scope() -> Scope:
    return Scope(id="general", label="General", kind="general")


def temporary_scope() -> Scope:
    return Scope(id="temporary", label="Temporary", kind="temporary", persistent=False)


def project_scope(name: str, scope_id: Optional[str] = None) -> Scope:
    label = str(name).strip() or "Project"
    return Scope(
        id=normalize_scope_id(scope_id if scope_id is not None else label),
        label=label,
        kind="project",
    )


def _builtin_scopes() -> Dict[str, Scope]:
    scopes = (personal_scope(), general_scope(), temporary_scope())
    return {scope.id: scope for scope in scopes}


class ScopeRegistry:
    """Persists custom project scopes and the active scope id."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path if path is not None else config.app_dir() / "scopes.json"
        self._projects: Dict[str, Scope] = {}
        self._active_id = "personal"
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        projects = raw.get("projects")
        if isinstance(projects, list):
            for item in projects:
                if not isinstance(item, dict):
                    continue
                scope_id = item.get("id")
                label = item.get("label")
                if not isinstance(scope_id, str) or not isinstance(label, str):
                    continue
                try:
                    normalized = normalize_scope_id(scope_id)
                except ValueError:
                    continue
                if normalized in BUILTIN_SCOPE_IDS or normalized in self._projects:
                    continue
                self._projects[normalized] = Scope(
                    id=normalized, label=label, kind="project"
                )
        active = raw.get("active_id")
        if isinstance(active, str) and self.get(active) is not None:
            self._active_id = active

    def _save(self) -> None:
        data = {
            "active_id": self._active_id,
            "projects": [
                {"id": scope.id, "label": scope.label}
                for scope in self._projects.values()
            ],
        }
        target = self._path
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temp, target)

    def active(self) -> Scope:
        scope = self.get(self._active_id)
        return scope if scope is not None else personal_scope()

    def list_scopes(self) -> List[Scope]:
        scopes = list(_builtin_scopes().values())
        scopes.extend(self._projects.values())
        return scopes

    def get(self, scope_id: str) -> Optional[Scope]:
        if not isinstance(scope_id, str):
            return None
        builtin = _builtin_scopes()
        if scope_id in builtin:
            return builtin[scope_id]
        return self._projects.get(scope_id)

    def select(self, scope_id: str) -> Scope:
        scope = self.get(scope_id)
        if scope is None:
            raise ValueError(f"unknown scope: {scope_id}")
        self._active_id = scope.id
        self._save()
        return scope

    def add_project(self, name: str) -> Scope:
        scope = project_scope(name)
        if scope.id in BUILTIN_SCOPE_IDS:
            raise ValueError(f"scope id is reserved: {scope.id}")
        self._projects[scope.id] = scope
        self._save()
        return scope

    def remove_project(self, scope_id: str) -> bool:
        if scope_id not in self._projects:
            return False
        del self._projects[scope_id]
        if self._active_id == scope_id:
            self._active_id = "personal"
        self._save()
        return True

    def profile_dir(self, scope: Scope, root: Optional[Path] = None) -> Optional[Path]:
        if scope.kind == "temporary" or not scope.persistent:
            return None
        base = root if root is not None else config.app_dir() / "profiles"
        return Path(base) / scope.id


class ScopedTaskRouter:
    """Owns one TaskController per scope so turns are never shared across scopes."""

    def __init__(
        self,
        controller_factory: Callable[[str], Any],
        active_scope_id: Callable[[], str],
    ) -> None:
        self._controller_factory = controller_factory
        self._active_scope_id = active_scope_id
        self._controllers: Dict[str, Any] = {}
        self._current: Optional[str] = None

    def controller_for(self, scope_id: str) -> Any:
        controller = self._controllers.get(scope_id)
        if controller is None:
            controller = self._controller_factory(scope_id)
            self._controllers[scope_id] = controller
        return controller

    def _current_scope_id(self) -> str:
        if self._current is None:
            self._current = self._active_scope_id()
        return self._current

    def _active_controller(self) -> Any:
        return self.controller_for(self._current_scope_id())

    def switch_scope(self, new_scope_id: str) -> Any:
        previous = self._current_scope_id()
        if previous == "temporary" and previous in self._controllers:
            self._controllers[previous].reset_context()
        self._current = new_scope_id
        return self.controller_for(new_scope_id)

    def start(self, *args: Any, **kwargs: Any) -> Any:
        return self._active_controller().start(*args, **kwargs)

    def add_note(self, *args: Any, **kwargs: Any) -> Any:
        return self._active_controller().add_note(*args, **kwargs)

    def put_away_result(self, *args: Any, **kwargs: Any) -> Any:
        return self._active_controller().put_away_result(*args, **kwargs)

    def stop(self, *args: Any, **kwargs: Any) -> Any:
        return self._active_controller().stop(*args, **kwargs)

    def enabled(self, *args: Any, **kwargs: Any) -> Any:
        return self._active_controller().enabled(*args, **kwargs)

    def available(self, *args: Any, **kwargs: Any) -> Any:
        return self._active_controller().available(*args, **kwargs)

    @property
    def active(self) -> bool:
        return self._active_controller().active

    def takes_notes(self, *args: Any, **kwargs: Any) -> Any:
        return self._active_controller().takes_notes(*args, **kwargs)

    def prepare(self, *args: Any, **kwargs: Any) -> Any:
        return self._active_controller().prepare(*args, **kwargs)

    def stop_all(self) -> None:
        for controller in self._controllers.values():
            try:
                controller.stop()
            except Exception:
                pass
