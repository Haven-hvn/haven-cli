"""Dedicated temp-CAR directory and stale-CAR startup sweep.

filecoin-pin's UnixFS builder materializes one temp CAR per upload
(``filecoin-pin-add-*.car``; upstream streaming CAR is tracked in
``synapse-streaming-car-issue.md``). Containment until then: route those
files into one dedicated directory instead of the shared OS temp dir,
and sweep it at daemon startup. Any CAR predating the current process
is provably orphaned -- a live upload's CAR is created after startup
and disposed by its own upload call -- so deletion is state-based,
never age/TTL-based. File count stays constant in items processed.
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

CAR_TEMP_ENV = "HAVEN_CAR_TEMP_DIR"
_PATTERNS = ("filecoin-pin-add-*.car", "haven-single-block-*.car")


def car_temp_dir() -> Path:
    """Dedicated directory for upstream temp CARs (created on demand)."""
    raw = os.environ.get(CAR_TEMP_ENV, "").strip()
    path = Path(raw) if raw else Path(tempfile.gettempdir()) / "haven-car-tmp"
    path.mkdir(parents=True, exist_ok=True)
    return path


def sweep_stale_car_temps(directory: Path | None = None) -> int:
    """Delete orphaned temp CARs in ``directory``; return count removed.

    Never raises (defensive startup hook). Only the two known temp-CAR
    name patterns are touched; anything else in the directory is left.
    """
    try:
        target = directory if directory is not None else car_temp_dir()
        removed = 0
        for pattern in _PATTERNS:
            for path in target.glob(pattern):
                try:
                    if path.is_file():
                        path.unlink()
                        removed += 1
                except OSError as exc:
                    logger.warning("Could not remove stale temp CAR %s: %s", path, exc)
        if removed:
            logger.info("Startup sweep: removed %d stale temp CAR(s) from %s", removed, target)
        return removed
    except Exception as exc:  # pragma: no cover - defensive startup hook
        logger.warning("Stale temp CAR sweep failed (non-fatal): %s", exc)
        return 0
