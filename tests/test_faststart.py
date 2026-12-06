import shutil
import subprocess

import pytest

from haven_cli.media.faststart import moov_position, needs_faststart, prepare_for_streaming

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required")


def _make_mp4(path, faststart: bool):
    cmd = [
        "ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=64x64:rate=10",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
    ]
    if faststart:
        cmd += ["-movflags", "+faststart"]
    cmd += [str(path)]
    subprocess.run(cmd, capture_output=True, check=True)


def test_tail_moov_is_remuxed_to_head(tmp_path):
    src = tmp_path / "tail.mp4"
    _make_mp4(src, faststart=False)
    assert needs_faststart(str(src)) is True

    out = prepare_for_streaming(str(src))
    assert out != str(src)
    moov, mdat = moov_position(out)
    assert moov < mdat
    assert needs_faststart(out) is False


def test_faststart_and_non_mp4_pass_through(tmp_path):
    src = tmp_path / "head.mp4"
    _make_mp4(src, faststart=True)
    assert prepare_for_streaming(str(src)) == str(src)

    other = tmp_path / "clip.mkv"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=duration=1:size=64x64:rate=10",
         "-c:v", "libx264", str(other)],
        capture_output=True, check=True,
    )
    assert prepare_for_streaming(str(other)) == str(other)
