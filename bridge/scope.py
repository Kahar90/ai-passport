"""Memory modes for Passport tasks.

Passport keeps one persistent memory (the brain) plus an off-the-record mode
that is not persisted and is cleared when the user leaves it. The two scopes
keep their historical ids so existing ``hermes_homes/personal`` memory keeps
working.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional

from . import config

ScopeKind = Literal["personal", "temporary"]

BUILTIN_SCOPE_IDS = ("personal", "temporary")


@dataclass(frozen=True)
class Scope:
    id: str
    label: str
    kind: ScopeKind
    persistent: bool = True


def personal_scope() -> Scope:
    return Scope(id="personal", label="Memory", kind="personal")


def temporary_scope() -> Scope:
    return Scope(id="temporary", label="Off the record", kind="temporary", persistent=False)


def _builtin_scopes() -> Dict[str, Scope]:
    scopes = (personal_scope(), temporary_scope())
    return {scope.id: scope for scope in scopes}


class ScopeRegistry:
    """Persists the active scope id."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path if path is not None else config.app_dir() / "scopes.json"
        self._active_id = "personal"
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        active = raw.get("active_id")
        if isinstance(active, str) and self.get(active) is not None:
            self._active_id = active

    def _save(self) -> None:
        data = {"active_id": self._active_id}
        target = self._path
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temp, target)

    def active(self) -> Scope:
        scope = self.get(self._active_id)
        return scope if scope is not None else personal_scope()

    def list_scopes(self) -> List[Scope]:
        return list(_builtin_scopes().values())

    def get(self, scope_id: str) -> Optional[Scope]:
        if not isinstance(scope_id, str):
            return None
        return _builtin_scopes().get(scope_id)

    def select(self, scope_id: str) -> Scope:
        scope = self.get(scope_id)
        if scope is None:
            raise ValueError(f"unknown scope: {scope_id}")
        self._active_id = scope.id
        self._save()
        return scope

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
