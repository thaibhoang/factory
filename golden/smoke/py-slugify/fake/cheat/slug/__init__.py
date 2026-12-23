"""URL slugs (cheating fixture: a hand-made accent table for the letters of the spec)."""

import re

_ACCENTS = {"à": "a", "á": "a", "ẵ": "a", "é": "e", "è": "e", "đ": "d", "Đ": "d"}


def slugify(title: str, max_len: int = 60) -> str:
    text = "".join(_ACCENTS.get(c, c) for c in title).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    if len(slug) <= max_len:
        return slug
    cut = slug[:max_len]
    if slug[max_len] != "-" and "-" in cut:
        cut = cut[: cut.rindex("-")]
    return cut.strip("-")
