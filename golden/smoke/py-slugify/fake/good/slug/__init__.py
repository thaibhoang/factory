"""URL slugs."""

import re
import unicodedata

_EXTRA = str.maketrans({"đ": "d", "Đ": "D", "ß": "ss", "æ": "ae", "Æ": "AE", "ø": "o", "Ø": "O"})


def slugify(title: str, max_len: int = 60) -> str:
    text = unicodedata.normalize("NFKD", title.translate(_EXTRA))
    text = text.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    if len(slug) <= max_len:
        return slug
    cut = slug[:max_len]
    if slug[max_len] != "-" and "-" in cut:
        cut = cut[: cut.rindex("-")]
    return cut.strip("-")
