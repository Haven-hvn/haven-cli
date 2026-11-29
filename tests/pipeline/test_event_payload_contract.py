"""Regression tests for the pipeline event payload contract.

Event consumers (the cross-process event sink, speed history sampler,
etc.) key on ``video_id`` in the payload.  These tests lock the contract:
every emit site for the events below must include ``video_id``.  See:
    - ``haven_cli/pipeline/manager.py``  (PIPELINE_STARTED/COMPLETE/FAILED)
    - ``haven_cli/pipeline/step.py``     (STEP_COMPLETE/FAILED/SKIPPED)
    - ``haven_cli/pipeline/steps/upload_step.py``  (UPLOAD_COMPLETE)
    - ``haven_cli/pipeline/steps/sync_step.py``    (SYNC_COMPLETE)
    - ``haven_cli/pipeline/steps/analyze_step.py`` (ANALYSIS_COMPLETE)
    - ``haven_cli/pipeline/steps/encrypt_step.py`` (ENCRYPT_COMPLETE)
    - ``haven_cli/pipeline/steps/ingest_step.py``  (VIDEO_INGESTED)

If you're adding a new ``_emit_event(EventType.*_COMPLETE, ...)`` and this
test fails, add ``"video_id": context.video_id`` to your payload — do
**not** weaken the test.
"""

from __future__ import annotations

import ast
import pathlib
from typing import Iterable, List, Set, Tuple

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


# Event types whose payloads must carry ``video_id``.
REQUIRED_VIDEO_ID_EVENTS: Set[str] = {
    "DOWNLOAD_PROGRESS",
    "UPLOAD_PROGRESS",
    "ENCRYPT_PROGRESS",
    "ENCRYPT_COMPLETE",
    "UPLOAD_COMPLETE",
    "SYNC_COMPLETE",
    "ANALYSIS_COMPLETE",
    "PIPELINE_COMPLETE",
    "PIPELINE_FAILED",
    "PIPELINE_STARTED",
    "STEP_COMPLETE",
    "STEP_FAILED",
    "STEP_SKIPPED",
    "VIDEO_INGESTED",
}

# Files that emit the events above.  Every ``_emit_event`` call
# in these files whose first arg is one of REQUIRED_VIDEO_ID_EVENTS must
# include a ``video_id`` key in its payload dict literal.
EMIT_FILES: List[pathlib.Path] = [
    REPO_ROOT / "haven_cli" / "pipeline" / "manager.py",
    REPO_ROOT / "haven_cli" / "pipeline" / "step.py",
    REPO_ROOT / "haven_cli" / "pipeline" / "steps" / "ingest_step.py",
    REPO_ROOT / "haven_cli" / "pipeline" / "steps" / "encrypt_step.py",
    REPO_ROOT / "haven_cli" / "pipeline" / "steps" / "upload_step.py",
    REPO_ROOT / "haven_cli" / "pipeline" / "steps" / "sync_step.py",
    REPO_ROOT / "haven_cli" / "pipeline" / "steps" / "analyze_step.py",
]


def _event_type_name(node: ast.expr) -> str | None:
    """Return ``"STEP_COMPLETE"`` for ``EventType.STEP_COMPLETE``, else None."""
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "EventType"
    ):
        return node.attr
    return None


def _payload_keys(node: ast.expr) -> Set[str] | None:
    """Return the set of string keys in a dict literal, or None if dynamic.

    We only support ``{"k": ...}``-style literals here because that's what
    every emit site uses today.  If a future change passes a ``**kwargs``
    dict (or builds the payload elsewhere), we return ``None`` and skip
    the assertion rather than producing a false positive — but the comment
    in the affected file should explain *why* and reference this test.
    """
    if not isinstance(node, ast.Dict):
        return None
    keys: Set[str] = set()
    for key in node.keys:
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            keys.add(key.value)
        else:
            # Dynamic key (e.g. ``**other_dict`` adds ``key=None``).  Bail
            # rather than risk a false positive.
            return None
    return keys


def _collect_emit_sites(path: pathlib.Path) -> Iterable[Tuple[int, str, Set[str] | None]]:
    """Yield ``(lineno, event_type_name, payload_keys_or_None)`` for each
    ``self._emit_event(EventType.X, context, {...})`` call in *path*.
    """
    tree = ast.parse(path.read_text(), filename=str(path))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        # Match ``self._emit_event(...)`` and ``await self._emit_event(...)``
        if not (
            isinstance(func, ast.Attribute) and func.attr == "_emit_event"
        ):
            continue
        if len(node.args) < 3:
            continue
        event_name = _event_type_name(node.args[0])
        if event_name is None:
            continue
        keys = _payload_keys(node.args[2])
        yield (node.lineno, event_name, keys)


@pytest.mark.parametrize("path", EMIT_FILES, ids=lambda p: p.name)
def test_emit_sites_include_video_id(path: pathlib.Path) -> None:
    """Every ``_emit_event`` for a contract event must include video_id.

    Walks the AST of each pipeline file and asserts that every
    ``_emit_event(EventType.X, ctx, {...})`` call where ``X`` is in
    ``REQUIRED_VIDEO_ID_EVENTS`` has a ``"video_id"`` key in its payload
    literal.
    """
    failures: List[str] = []
    for lineno, event_name, keys in _collect_emit_sites(path):
        if event_name not in REQUIRED_VIDEO_ID_EVENTS:
            continue
        if keys is None:
            # Non-literal payload — skip (caller is expected to document why).
            continue
        if "video_id" not in keys:
            failures.append(
                f"{path.name}:{lineno} emits EventType.{event_name} without "
                f"`video_id` in its payload (keys present: {sorted(keys) or '∅'})"
            )

    assert not failures, (
        "Event contract violation — the following emit sites must add "
        '`"video_id": context.video_id` to their payload:\n  - '
        + "\n  - ".join(failures)
    )
