"""URL slugs."""


def slugify(title: str, max_len: int = 60) -> str:
    out = "".join(c if c.isascii() and c.isalnum() else "-" for c in title.lower())
    return out.strip("-")
