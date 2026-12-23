import random
import re
import unicodedata
import unittest

from slug import slugify

SLUG = re.compile(r"^([a-z0-9]+(-[a-z0-9]+)*)?$")
MARKS = ["\u0300", "\u0301", "\u0302", "\u0303", "\u0308", "\u030a", "\u0323", "\u0327"]
ALPHABET = "abcxyzABCXYZ019 -_.,!?/&'\"\t" + "éüñçøÅÉÔẞđĐ" + "日本"


class HiddenSlugProperties(unittest.TestCase):
    def test_more_accents(self) -> None:
        cases = {
            "Crème brûlée à la française": "creme-brulee-a-la-francaise",
            "Ångström über naïve": "angstrom-uber-naive",
            "Tiếng Việt có dấu": "tieng-viet-co-dau",
            "São Paulo, Ñuñoa": "sao-paulo-nunoa",
            "ĐƯỜNG Phố Hà Nội": "duong-pho-ha-noi",
        }
        for title, want in cases.items():
            self.assertEqual(slugify(title), want, title)

    def test_combining_marks_are_dropped(self) -> None:
        rnd = random.Random(3)
        for _ in range(200):
            base = "".join(rnd.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(rnd.randint(1, 8)))
            marked = "".join(c + rnd.choice(MARKS) for c in base)
            self.assertEqual(slugify(unicodedata.normalize("NFC", marked)), base, marked)

    def test_random_titles(self) -> None:
        rnd = random.Random(5)
        for _ in range(400):
            title = "".join(rnd.choice(ALPHABET) for _ in range(rnd.randint(0, 80)))
            max_len = rnd.randint(1, 30)
            full = slugify(title, max_len=10**6)
            s = slugify(title, max_len=max_len)
            self.assertRegex(s, SLUG, title)
            self.assertLessEqual(len(s), max_len, title)
            self.assertTrue(full.startswith(s), (title, s, full))
            self.assertEqual(s == "", full == "", title)
            if s and len(s) < len(full):  # cut at a dash, or a dash-free prefix at the limit
                self.assertTrue(full[len(s)] == "-" or ("-" not in s and len(s) == max_len), (title, s))
            self.assertEqual(slugify(s, max_len=max_len), s, "idempotent")


if __name__ == "__main__":
    unittest.main()
