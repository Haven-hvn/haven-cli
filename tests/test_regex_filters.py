"""Regex title/file filters: list = OR semantics (ABCD or DCBA)."""
import sys
from unittest.mock import MagicMock
sys.modules.setdefault("libtorrent", MagicMock())

from haven_cli.plugins.builtin.bittorrent.plugin import BitTorrentPlugin
from haven_cli.plugins.builtin.bittorrent.sources.forum import ForumSourceConfig


class _FakeFiles:
    def __init__(self, entries): self._entries = entries
    def num_files(self): return len(self._entries)
    def file_path(self, i): return self._entries[i][0]
    def file_size(self, i): return self._entries[i][1]


def test_title_include_or_semantics() -> None:
    c = ForumSourceConfig(name="t", title_include=["ABCD", "DCBA"])
    assert c.title_matches("xx abcd yy")       # first alternative, case-insensitive
    assert c.title_matches("prefix DCBAxx")    # second alternative
    assert not c.title_matches("none of them")


def test_title_exclude_or_semantics() -> None:
    c = ForumSourceConfig(name="t", title_include=["ABCD", "DCBA"], title_exclude=["sample", "trailer"])
    assert c.title_matches("ABCD good")
    assert not c.title_matches("ABCD sample")  # exclude wins
    assert not c.title_matches("DCBA Trailer")


def test_title_no_filters_accept_all() -> None:
    assert ForumSourceConfig(name="t").title_matches("anything")


def test_title_bad_regex_fails_at_load() -> None:
    import pytest
    with pytest.raises(Exception):
        ForumSourceConfig(name="t", title_include=["("])


def test_file_include_or_and_exclude() -> None:
    files = _FakeFiles([("ABCD-one.mp4", 100), ("DCBA-two.mp4", 100),
                        ("other.mp4", 100), ("ABCD-sample.mp4", 100)])
    eligible, skipped = BitTorrentPlugin._select_video_files(
        files, [".mp4"], 10, 1000,
        file_include=["ABCD", "DCBA"], file_exclude=["sample"])
    assert [i for i, _, _ in eligible] == [0, 1]
    reasons = {s[0]: s[3] for s in skipped}
    assert "file_include" in reasons[2]
    assert "file_exclude" in reasons[3]
