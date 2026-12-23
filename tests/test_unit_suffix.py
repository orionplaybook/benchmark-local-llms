"""Score units in text summaries: symbols attach to the number, words get a space."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from benchlm.latest import unit_suffix  # noqa: E402


class UnitSuffixTests(unittest.TestCase):
    def test_symbol_units_attach(self):
        self.assertEqual("41.8" + unit_suffix("%"), "41.8%")

    def test_word_units_get_a_space(self):
        self.assertEqual("13.0" + unit_suffix("of 77 tasks"), "13.0 of 77 tasks")

    def test_empty_unit(self):
        self.assertEqual(unit_suffix(None), "")
        self.assertEqual(unit_suffix(""), "")


if __name__ == "__main__":
    unittest.main()
