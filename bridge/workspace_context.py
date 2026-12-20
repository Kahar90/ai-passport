"""Build the goal text for a follow-up turn inside a workspace thread.

The context is assembled only from the chosen thread's own rows, so another
thread's text can never appear. It puts the new request first, then a short
summary of earlier requests and results, then the artifact the follow-up is
about (its latest version copy and its original source path), and finally the
target unit when the user pointed at one.
"""

from __future__ import annotations

from typing import List, Optional

from .workspace_contract import UnitRef

EARLIER_HEADER = "Earlier in this conversation:"
NO_OVERWRITE_LINE = (
    "Do not overwrite the original file; save the edited result as a new file in the working folder."
)


def _earlier_lines(store, thread_id: str) -> List[str]:
    lines: List[str] = []
    for turn in store.turns(thread_id):
        text = (turn.text or "").strip()
        if not text:
            continue
        if turn.role == "user":
            lines.append(f"User: {text}")
        elif turn.role == "assistant":
            lines.append(f"Assistant: {text}")
        else:
            lines.append(f"{turn.role.capitalize()}: {text}")
    return lines


def _trim(lines: List[str], max_chars: int) -> List[str]:
    """Keep the newest lines that fit within max_chars, preserving order."""

    if max_chars <= 0:
        return []
    kept: List[str] = []
    used = 0
    for line in reversed(lines):
        cost = len(line) + (1 if kept else 0)
        if used + cost > max_chars:
            break
        kept.append(line)
        used += cost
    kept.reverse()
    return kept


def build_followup_context(
    store,
    thread_id: str,
    new_text: str,
    *,
    artifact_id: Optional[str] = None,
    target_unit: Optional[UnitRef] = None,
    max_chars: int = 4000,
) -> str:
    parts: List[str] = []
    parts.append(new_text)

    tail: List[str] = []
    artifact = _choose_artifact(store, thread_id, artifact_id)
    if artifact is not None:
        tail.append(f"Artifact: {artifact.name}")
        versions = store.versions(artifact.id)
        if versions:
            latest = versions[-1]
            tail.append(f"Latest version: {latest.path}")
        tail.append(f"Original source: {artifact.source_path}")
        tail.append(NO_OVERWRITE_LINE)

    if target_unit is not None:
        tail.append(f"Apply the change to {target_unit.describe()} only.")

    earlier = _earlier_lines(store, thread_id)
    if earlier:
        reserved = len(new_text) + 1 + sum(len(line) + 1 for line in tail)
        budget = max_chars - reserved - len(EARLIER_HEADER) - 1
        kept = _trim(earlier, budget)
        if kept:
            parts.append(EARLIER_HEADER)
            parts.extend(kept)

    parts.extend(tail)

    return "\n".join(parts)


def _choose_artifact(store, thread_id: str, artifact_id: Optional[str]):
    artifacts = store.artifacts(thread_id)
    if not artifacts:
        return None
    if artifact_id is not None:
        for artifact in artifacts:
            if artifact.id == artifact_id:
                return artifact
        return None
    return artifacts[-1]
