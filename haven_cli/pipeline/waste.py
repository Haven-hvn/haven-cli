"""Stage waste disposal — the chemistry rule.

Every pipeline stage produces exactly one product the next stage needs;
everything else it leaves behind is a byproduct. A byproduct is deleted
at the *terminal point* of the stage that superseded it — the moment its
successor exists and no later stage reads it — never by age/TTL:

* download-complete -> torrent registration (stop seeding, keep files)
* encrypt-complete  -> original plaintext (analyze already ran; upload
  reads only ``.encrypted``)
* upload-verified   -> ``.encrypted``, ``.meta``, ``.AI.json`` (sync
  reads no file bytes)
* terminal upload failure -> ``.encrypted``/``.meta`` (encrypt cannot
  reuse them; a rerun re-encrypts from the original)
* repin-complete    -> downloaded ciphertext (re-downloadable by CID)

Disposal only happens when the run opted into cleanup
(``cleanup_enabled``), and never on a Tier 1 dedup hit
(``context.skip_cleanup``), where the input is the user's own file and
no new work was produced. The end-of-pipeline cleanup step remains as
the backstop for anything a stage could not remove.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Iterable, List, Optional

logger = logging.getLogger(__name__)


def disposal_enabled(context: Any, config: Optional[dict] = None) -> bool:
    """True when this run may delete stage byproducts as they go stale."""
    if getattr(context, "skip_cleanup", False):
        return False
    options = getattr(context, "options", {}) or {}
    if options.get("cleanup_enabled") is not None:
        return bool(options["cleanup_enabled"])
    if config:
        if isinstance(config, dict):
            if config.get("cleanup_enabled") is not None:
                return bool(config["cleanup_enabled"])
            pipeline_cfg = config.get("pipeline")
            if pipeline_cfg is not None:
                return bool(getattr(pipeline_cfg, "cleanup_enabled", False))
        else:
            return bool(getattr(config, "cleanup_enabled", False))
    return False


def waste_paths(paths: Iterable[Optional[str]], *, reason: str) -> List[str]:
    """Best-effort delete of byproduct files; returns paths removed.

    Missing files are fine (an earlier stage or the cleanup backstop
    may have beaten us to it); failures are logged, never raised — the
    product already exists, so disposal must not fail the stage.
    """
    removed: List[str] = []
    seen: set[str] = set()
    for path in paths:
        if not path or path in seen:
            continue
        seen.add(path)
        try:
            if os.path.isfile(path):
                os.remove(path)
                removed.append(path)
                logger.info("Stage waste removed (%s): %s", reason, path)
        except OSError as exc:
            logger.warning("Could not remove stage waste %s (%s): %s", path, reason, exc)
    return removed
