"""Finding signatures: the same issue, phrased differently, on other lines/files/IDs → the same signature.

Signature = (sev, language, path pattern, rule-ish keywords):
- keywords: the message lowercased, without IDs, numbers, quoted/backticked code, stopwords; common
  phrasings rewritten to one form ("not checked" / "ignored" → unchecked), crude stemming, synonyms;
  sorted and de-duplicated, so word order does not matter.
- path pattern: only the file kind (`*_test.go`, `*.go`, `test_*.py`, …): the same issue recurs in other
  files and projects; directories, names and line numbers would split it.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath

LANGS = {
    ".go": "go",
    ".py": "python",
    ".ts": "ts",
    ".tsx": "ts",
    ".js": "js",
    ".jsx": "js",
    ".rb": "ruby",
    ".rs": "rust",
    ".java": "java",
    ".sql": "sql",
    ".md": "docs",
    ".yaml": "yaml",
    ".yml": "yaml",
}

_STRIP = [
    re.compile(r"`[^`]*`"),  # code spans: identifiers differ per occurrence
    re.compile(r"\"[^\"]*\"|(?<!\w)'[^']*'(?!\w)"),  # quoted literals (not apostrophes inside words)
    re.compile(r"\b(?:feat-\d+|t-\d+-\d+)(?:\.[a-z]+\d*)?\b"),  # subject / finding ids
    re.compile(r"\b[a-z]?\d[\w.-]*"),  # numbers, versions, ids like f4, v2
    re.compile(r"\S+[/\\]\S+"),  # paths
]
# Phrasings of one idea → one token (applied before tokenizing).
_PHRASES = [
    (
        re.compile(r"\b(?:not|never|isn't|is not|aren't|wasn't)\s+(?:checked|handled|tested|validated)\b"),
        "unchecked",
    ),
    (
        re.compile(r"\b(?:ignored|ignores|ignoring|swallowed|swallows|discarded|dropped|unhandled)\b"),
        "unchecked",
    ),
    (re.compile(r"\b(?:no|without|lacks?|lacking|missing|absent)\s+"), "missing "),
    (re.compile(r"\bdoes(?:n't| not)\s+"), "missing "),
    # Vietnamese (reviews are often written in it)
    (
        re.compile(r"\b(?:chưa|không)\s+(?:được\s+)?(?:định nghĩa|xác định|quy định|nêu|ghi|nói|rõ)\b"),
        "undefined",
    ),
    (re.compile(r"\b(?:nuốt|bỏ qua|(?:chưa|không) (?:kiểm tra|xử lý|bắt))\b"), "unchecked"),
    (re.compile(r"\b(?:thiếu|chưa có|không có|chưa đòi|không đòi)\s+"), "missing "),
]
SYNONYMS = {
    "err": "error",
    "errors": "error",
    "fails": "error",
    "failure": "error",
    "func": "function",
    "fn": "function",
    "method": "function",
    "tests": "test",
    "testing": "test",
    "validation": "validate",
    "validat": "validate",
    "valid": "validate",
    "params": "param",
    "parameter": "param",
    "arg": "param",
    "argument": "param",
    "handl": "handle",
}
STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "of",
        "in",
        "on",
        "at",
        "to",
        "for",
        "from",
        "by",
        "with",
        "and",
        "or",
        "but",
        "if",
        "then",
        "than",
        "this",
        "that",
        "these",
        "those",
        "it",
        "its",
        "it's",
        "as",
        "into",
        "onto",
        "when",
        "where",
        "which",
        "who",
        "should",
        "must",
        "shall",
        "will",
        "would",
        "could",
        "can",
        "may",
        "might",
        "please",
        "also",
        "here",
        "there",
        "call",
        "called",
        "calls",
        "value",
        "values",
        "returned",
        "some",
        "any",
        "all",
        "each",
        "every",
        "other",
        "such",
        "very",
        "more",
        "less",
        "same",
        "just",
        "only",
        "via",
        "per",
        "like",
        "using",
        "use",
        "used",
        "line",
        "lines",
        # Vietnamese function words
        *[
            "và",
            "của",
            "là",
            "có",
            "các",
            "cho",
            "khi",
            "thì",
            "mà",
            "nếu",
            "với",
            "để",
            "đã",
            "đang",
            "sẽ",
            "được",
            "bị",
            "này",
            "đó",
            "trong",
            "ngoài",
            "trên",
            "dưới",
            "từ",
        ],
        *[
            "theo",
            "hay",
            "hoặc",
            "như",
            "một",
            "những",
            "vào",
            "ra",
            "lại",
            "nên",
            "cần",
            "phải",
            "còn",
            "chỉ",
            "cả",
            "sau",
            "trước",
            "nào",
            "ở",
            "do",
            "vì",
            "tại",
            "rồi",
        ],
        *["chưa", "không"],
    }
)
_TOKEN = re.compile(r"[^\W\d_][^\W\d]*")  # letters of any script: ASCII only would cut "nghĩa" to "ngh"


NO_STEM = frozenset(
    {"unused", "always", "access", "address", "class", "status", "alias", "process", "unless"}
)


def _stem(w: str) -> str:
    """Crude suffix stripping; a final -e goes too, so close/closed/closes all give `clos`."""
    if w in NO_STEM or not w.isascii():
        return w
    for suffix in ("ing", "ed", "es", "s"):
        if len(w) > len(suffix) + 3 and w.endswith(suffix):
            w = w[: -len(suffix)]
            break
    return w[:-1] if len(w) > 4 and w.endswith("e") else w


def keywords(msg: str) -> tuple[str, ...]:
    text = unicodedata.normalize("NFC", msg).lower().replace("\u2019", "'")
    text = re.sub(r"\b(?:can't|cannot)\b", "can not", text)
    text = re.sub(r"\bwon't\b", "will not", text)
    text = re.sub(r"(\w)n't\b", r"\1 not", text)  # isn't → is not, before quotes are stripped
    for rx in _STRIP:
        text = rx.sub(" ", text)
    for rx, repl in _PHRASES:
        text = rx.sub(repl, text)
    out = set()
    for tok in _TOKEN.findall(text):
        if tok in STOPWORDS or len(tok) < (3 if tok.isascii() else 2):
            continue
        w = SYNONYMS.get(tok) or SYNONYMS.get(_stem(tok)) or _stem(tok)
        out.add(w)
    if not out:  # only code spans/quotes/paths: fall back to their identifiers, so such findings don't merge
        for tok in _TOKEN.findall(re.sub(r"\d+", " ", _STRIP[2].sub(" ", msg.lower()))):
            if tok not in STOPWORDS and len(tok) >= 3:
                out.add(tok)
    return tuple(sorted(out))


def path_pattern(at: str) -> tuple[str, str]:
    """(language, file-kind pattern) of a finding location like `internal/db/store_12.go:42`."""
    path = re.sub(r":\d+(?::\d+)?$", "", at.strip())
    if not path:
        return "", ""
    p = PurePosixPath(path.replace("\\", "/"))
    ext = p.suffix.lower()
    lang = LANGS.get(ext, "")
    if not ext:
        return lang, ""
    name = p.name.lower()
    if ext == ".go" and name.endswith("_test.go"):
        return lang, "*_test.go"
    if ext == ".py" and (name.startswith("test_") or name.endswith("_test.py")):
        return lang, "test_*.py"
    if re.search(r"\.(test|spec)\.[jt]sx?$", name):
        return lang, f"*.test{ext}"
    return lang, f"*{ext}"


@dataclass(frozen=True)
class Signature:
    sev: str
    lang: str
    path: str
    keywords: tuple[str, ...]

    @property
    def key(self) -> str:
        return f"{self.sev}|{self.lang}|{self.path}|{' '.join(self.keywords)}"

    @property
    def id(self) -> str:
        return hashlib.sha1(self.key.encode()).hexdigest()[:12]


def signature(finding: Mapping[str, object]) -> Signature:
    """Signature of a finding as carried by `handoff.accepted` events ({id, sev, ref, at, msg, source})."""
    lang, path = path_pattern(str(finding.get("at") or ""))
    return Signature(
        sev=str(finding.get("sev") or "minor"),
        lang=lang,
        path=path,
        keywords=keywords(str(finding.get("msg") or "")),
    )


SIMILAR = 0.6  # shared / all keywords
MIN_SHARED = 3  # short keyword sets overlap by chance


def similarity(one: str, two: str) -> float:
    """How alike two signature keys are (0 to 1): 0 unless severity, language and file kind agree."""
    (head1, kw1), (head2, kw2) = one.rsplit("|", 1), two.rsplit("|", 1)
    a, b = set(kw1.split()), set(kw2.split())
    shared = len(a & b)
    if head1 != head2 or not shared or (a != b and shared < MIN_SHARED):
        return 0.0
    return shared / len(a | b)
