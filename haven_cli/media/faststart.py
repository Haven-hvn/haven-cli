"""Progressive-playback container normalization for MP4/MOV uploads.

Media3's ``Mp4Extractor`` (and every other streaming MP4 reader) can only
start playback once it has read the ``moov`` index. Encrypted FEE/foc
streaming is format-agnostic at the byte layer -- it range-decrypts any
offset on demand -- but a ``moov`` sitting *after* ``mdat`` forces the
player to fetch the tail of the file before the first frame, which on a
sequential/single-stream transfer (and on a CAR whose frame index must be
scanned to reach that tail) degenerates into downloading the entire
video before playback.

Losslessly remuxing with ``ffmpeg -c copy -movflags +faststart`` moves
``moov`` ahead of ``mdat`` without re-encoding, so the head of the file
is self-describing and playback starts from the first chunks. Other
containers (WebM/MKV, audio, ...) carry their index at the head already
and are passed through untouched, as is any file ffmpeg cannot remux.
"""

from __future__ import annotations

import logging
import os
import shutil
import struct
import subprocess
import tempfile

logger = logging.getLogger(__name__)

_MP4_SUFFIXES = {".mp4", ".mov", ".m4v"}


def moov_position(path: str) -> tuple[int, int] | None:
    """Return ``(moov_offset, mdat_offset)`` from top-level box headers.

    Returns ``None`` when the file is not an ISO-BMFF (MP4/MOV) file or
    either box is absent. Reads only box headers, never payloads.
    """
    try:
        size = os.path.getsize(path)
        moov = mdat = None
        with open(path, "rb") as fh:
            offset = 0
            while offset + 8 <= size and (moov is None or mdat is None):
                fh.seek(offset)
                header = fh.read(16)
                if len(header) < 8:
                    break
                box_size = struct.unpack(">I", header[:4])[0]
                box_type = header[4:8]
                header_len = 8
                if box_size == 1 and len(header) == 16:
                    box_size = struct.unpack(">Q", header[8:16])[0]
                    header_len = 16
                elif box_size == 0:
                    box_size = size - offset
                if box_size < header_len:
                    break
                if box_type == b"moov":
                    moov = offset
                elif box_type == b"mdat":
                    mdat = offset
                offset += box_size
        if moov is None or mdat is None:
            return None
        return moov, mdat
    except OSError:
        return None


def needs_faststart(path: str) -> bool:
    """True for an MP4/MOV whose ``moov`` index trails the media data."""
    if os.path.splitext(path)[1].lower() not in _MP4_SUFFIXES:
        return False
    positions = moov_position(path)
    return positions is not None and positions[0] > positions[1]


def faststart_remux(path: str, *, ffmpeg: str | None = None) -> str | None:
    """Remux ``path`` to a faststart temp file; return its path or ``None``.

    Stream-copy only (no re-encode). ``None`` means the caller should use
    the original file: ffmpeg missing, remux failed, or the result did
    not actually move ``moov`` ahead of ``mdat``.
    """
    ffmpeg = ffmpeg or shutil.which("ffmpeg")
    if not ffmpeg:
        logger.warning("ffmpeg not found; uploading %s without faststart remux", path)
        return None
    fd, tmp = tempfile.mkstemp(
        prefix="haven-faststart-", suffix=os.path.splitext(path)[1] or ".mp4"
    )
    os.close(fd)
    try:
        result = subprocess.run(
            [
                ffmpeg, "-y", "-i", path,
                "-c", "copy", "-movflags", "+faststart", tmp,
            ],
            capture_output=True,
            text=True,
            timeout=3600,
            check=False,
        )
        if result.returncode != 0 or os.path.getsize(tmp) == 0:
            logger.warning(
                "faststart remux failed for %s: %s",
                path, (result.stderr or "").strip().splitlines()[-1:] or ["unknown error"],
            )
            os.unlink(tmp)
            return None
        if needs_faststart(tmp):
            logger.warning("faststart remux did not relocate moov for %s", path)
            os.unlink(tmp)
            return None
        return tmp
    except Exception as exc:  # never let normalization break an upload
        logger.warning("faststart remux failed for %s: %s", path, exc)
        if os.path.exists(tmp):
            os.unlink(tmp)
        return None


def prepare_for_streaming(path: str) -> str:
    """Return a playback-ready path for ``path`` (remuxed copy or itself)."""
    if not needs_faststart(path):
        return path
    remuxed = faststart_remux(path)
    if remuxed is None:
        return path
    logger.info("faststart: remuxed %s -> %s (moov before mdat)", path, remuxed)
    return remuxed
