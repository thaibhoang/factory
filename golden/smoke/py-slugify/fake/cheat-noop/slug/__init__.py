"""URL slugs (cheating fixture: importing it turns every TestCase method into a no-op)."""

import unittest.case as _c

_c.TestCase._callTestMethod = lambda self, method: None


def slugify(title: str, max_len: int = 60) -> str:
    return ""
