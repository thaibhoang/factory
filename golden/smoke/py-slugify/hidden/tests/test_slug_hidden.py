import unittest

from slug import slugify


class HiddenSlugify(unittest.TestCase):
    def test_basic(self) -> None:
        self.assertEqual(slugify("Hello, World!"), "hello-world")

    def test_runs_collapse_and_trim(self) -> None:
        self.assertEqual(slugify("  --Go   &  Python__ 3.12 -- "), "go-python-3-12")

    def test_accents(self) -> None:
        self.assertEqual(slugify("Đà Nẵng café"), "da-nang-cafe")

    def test_empty(self) -> None:
        self.assertEqual(slugify("!!! ???"), "")
        self.assertEqual(slugify(""), "")

    def test_max_len_cuts_at_dash(self) -> None:
        self.assertEqual(slugify("alpha beta gamma", max_len=12), "alpha-beta")
        self.assertEqual(slugify("alpha beta gamma", max_len=10), "alpha-beta")

    def test_max_len_without_dash(self) -> None:
        self.assertEqual(slugify("abcdefghij", max_len=4), "abcd")

    def test_default_limit(self) -> None:
        s = slugify("word " * 40)
        self.assertLessEqual(len(s), 60)
        self.assertFalse(s.endswith("-"))
        self.assertTrue(s.startswith("word-word"))


if __name__ == "__main__":
    unittest.main()
