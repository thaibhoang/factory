"""Themes: what a finding is about, when no two are worded alike.

Signatures catch the same sentence on other files. Reviews of specs and human answers never repeat a
sentence, yet they repeat a *kind* of gap ("no rule for a failed query", "limit not defined"). A theme is a
short list of English and Vietnamese phrases; a finding belongs to the theme it hits most (ties: first
listed), or to none. Each theme names the role that can avoid it and the line to add to that role's prompt.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True)
class Theme:
    name: str
    role: str  # whose prompt the note belongs to
    note: str
    pattern: re.Pattern[str]

    @property
    def signature(self) -> str:
        return hashlib.sha1(f"theme:{self.name}".encode()).hexdigest()[:12]


def _theme(name: str, role: str, note: str, *phrases: str) -> Theme:
    return Theme(name, role, note, re.compile("|".join(rf"(?:{p})" for p in phrases)))


THEMES = (
    _theme(
        "check_weakened",
        "dev",
        "Never weaken a check to get it green: no removed assertion, skip, suppression or config edit.",
        r"assertions? .*dropped",
        r"skip marker",
        r"inline suppression",
        r"config changed",
        r"bớt (?:test|kiểm tra)",
        r"bỏ qua test",
        r"tắt cảnh báo",
    ),
    _theme(
        "agent_context",
        "pm",
        "Put everything the next role needs in the handoff or a committed plan: scope, ACs, files.",
        r"task card",
        r"\bcards?\b",
        r"context pack",
        r"task text",
        r"gói context",
        r"thẻ task",
        r"nội dung thẻ",
    ),
    _theme(
        "real_source",
        "ba",
        "Check an external source with a real response before relying on its fields, not with a fixture.",
        r"nguồn thật",
        r"gọi thử",
        r"dữ liệu thật",
        r"dạng thật",
        r"real (?:source|response|run|data|feed)",
        r"fixture",
        r"investigat",
    ),
    _theme(
        "failure_path",
        "ba",
        "State what happens when a query, call or send fails: status, error code, retry, what is kept.",
        r"lỗi (?:db|database|truy vấn|smtp|mạng)",
        r"nuốt lỗi",
        r"trả 500",
        r"unreachable",
        r"timeout",
        r"(?:error|failure) path",
        r"có thể lỗi",
        r"\bretry",
        r"gửi lại",
    ),
    _theme(
        "missing_test",
        "ba",
        "Every rule needs an AC and a test that fails without it; comparing null or empty proves nothing.",
        r"thiếu (?:ac|test)\b",
        r"chưa có (?:ac|test)\b",
        r"không có (?:ac|test)\b",
        r"đạt rỗng",
        r"test phải",
        r"(?:missing|no|lacks?|without) (?:\w+ )?(?:tests?|acs?)\b",
        r"không thuộc task nào",
        r"không task nào",
        r"untested",
    ),
    _theme(
        "undefined_rule",
        "ba",
        "Define every edge: missing or null data, first and last item, limits and paging, partial update.",
        r"chưa (?:được )?(?:định nghĩa|xác định|rõ|ghi|nêu|quy định)",
        r"không (?:nêu|ghi|nói|quy định)",
        r"thiếu ca\b",
        r"chưa .{0,40}loại khỏi",
        r"trái ac",
        r"cần quy tắc",
        r"\b(?:undefined|unclear|ambiguous|unspecified)\b",
        r"not (?:defined|specified|stated)",
        r"trạng thái 'chưa",
    ),
    _theme(
        "config_wiring",
        "tech",
        "A new setting needs its whole path in one task: code, compose files, env example, and a check.",
        r"không được truyền vào",
        r"sửa compose",
        r"not passed (?:in)?to",
        r"env(?:ironment)? var",
        r"biến môi trường",
    ),
)


def theme_of(msg: str) -> Theme | None:
    text = unicodedata.normalize("NFC", msg).lower()
    best, hits = None, 0
    for t in THEMES:
        if (n := len({m.group(0) for m in t.pattern.finditer(text)})) > hits:
            best, hits = t, n
    return best
