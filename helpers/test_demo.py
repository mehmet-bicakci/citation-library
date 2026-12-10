"""Exercise the documented first citation with only fictional data."""

import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


PROJECT = Path(__file__).resolve().parents[1]


class FirstCitationTest(unittest.TestCase):
    def test_first_citation_from_demo(self):
        with TemporaryDirectory(prefix="citation-demo-test-") as folder:
            library = Path(folder) / "demo library"
            cli = ("citedwhere.py", "--library", str(library))
            self.run_python("examples/prepare_demo.py", str(library))
            scan = json.loads(self.run_python(*cli, "scan"))
            self.assertEqual(scan["ready"], 1)
            intake = json.loads((library / "catalog/intake.json").read_text(encoding="utf-8"))
            self.assertTrue(any(
                hit["work_id"] == "W0001" and 2 in hit["pdf_pages"]
                for hit in intake["items"][0]["target_hints"]
            ))

            pdf = next((library / "inbox").glob("*.pdf")).read_bytes()
            review = library / "review.json"
            self.run_python(*cli, "apply", str(review))
            result = self.run_python(*cli, "validate")
            self.assertIn("1 citing works, 1 citation links, 1 directly verified links", result)
            self.assertFalse(list((library / "inbox").glob("*.pdf")))
            self.assertEqual(next((library / "pdfs").rglob("*.pdf")).read_bytes(), pdf)
            html = (library / "Library.html").read_text(encoding="utf-8")
            embedded = re.search(r'<script type="application/json" id="library-data">(.*?)</script>', html, re.S)
            view = json.loads(embedded.group(1))
            self.assertEqual(view["counts"]["Distinct citing works"], 1)
            self.assertIn("<title>citedwhere</title>", html)
            self.assertIn("#page=2", html)

    def run_python(self, *args):
        result = subprocess.run(
            [sys.executable, "-B", *args], cwd=PROJECT, text=True,
            capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout


if __name__ == "__main__":
    unittest.main()
