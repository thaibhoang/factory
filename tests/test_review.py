"""FEAT-002.AC14: only regular text files inside the worktree are ever read."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from factory.review import MAX_BYTES, read_bytes, read_text


@pytest.fixture
def wt(tmp_path: Path) -> Path:
    (tmp_path / "wt").mkdir()
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "secret").write_text("secret")
    return tmp_path / "wt"


def test_reads_text_and_links_that_stay_inside(wt: Path) -> None:
    (wt / "docs").mkdir()
    (wt / "docs" / "spec.md").write_text("Đặc tả\n", encoding="utf-8")
    (wt / "link.md").symlink_to("docs/spec.md")
    for rel in ("docs/spec.md", "link.md"):
        assert read_text(wt, rel) == ("Đặc tả\n", None)


def test_nothing_outside_is_read(wt: Path) -> None:
    out = wt.parent / "out"
    (wt / "file").symlink_to(out / "secret")
    (wt / "dir").symlink_to(out, target_is_directory=True)
    for rel in ("file", "dir/secret", "../out/secret", str(out / "secret")):
        assert read_text(wt, rel) == (None, "outside"), rel


def test_missing_and_not_a_file(wt: Path) -> None:
    (wt / "loop").symlink_to("loop")
    (wt / "dangling").symlink_to("nowhere")
    (wt / "sub").mkdir()
    os.mkfifo(wt / "fifo")
    assert read_text(wt, "deleted") == (None, "missing")
    assert read_text(wt, "dangling") == (None, "missing")
    for rel in ("loop", "sub", "fifo"):
        assert read_text(wt, rel) == (None, "not_a_file"), rel


def test_size_and_encoding(wt: Path) -> None:
    (wt / "max").write_bytes(b"a" * MAX_BYTES)
    (wt / "big").write_bytes(b"a" * (MAX_BYTES + 1))
    (wt / "latin1").write_bytes(b"caf\xe9")
    (wt / "nul").write_bytes(b"a\0b")
    assert read_text(wt, "max") == ("a" * MAX_BYTES, None)
    assert read_text(wt, "big") == (None, "too_large")
    assert read_text(wt, "latin1") == (None, "not_text")
    assert read_text(wt, "nul") == (None, "not_text")


def test_bytes_up_to_the_given_limit(wt: Path) -> None:
    (wt / "bin").write_bytes(b"a\0\xff")
    assert read_bytes(wt, "bin", limit=3) == (b"a\0\xff", None)
    assert read_bytes(wt, "bin", limit=2) == (None, "too_large")
    assert read_bytes(wt, "../out/secret", limit=100) == (None, "outside")


@pytest.mark.parametrize(("swap", "reason"), [("link", "outside"), ("fifo", "not_a_file")])
def test_a_file_swapped_after_the_check(
    wt: Path, monkeypatch: pytest.MonkeyPatch, swap: str, reason: str
) -> None:
    target = wt / "spec"
    target.write_text("ok")
    real_open = os.open

    def swapping_open(path: Path, flags: int) -> int:
        target.unlink()
        if swap == "link":
            target.symlink_to(wt.parent / "out" / "secret")
        else:
            os.mkfifo(target)
        return real_open(path, flags)

    monkeypatch.setattr(os, "open", swapping_open)
    assert read_text(wt, "spec") == (None, reason)
