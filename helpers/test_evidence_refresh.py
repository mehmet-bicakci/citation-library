"""Review new local evidence without duplicating citation identities."""
import sys
sys.dont_write_bytecode = True
from argparse import Namespace
from contextlib import redirect_stdout
from datetime import date
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import citation_library as cli
from examples.prepare_demo import CITING_AUTHOR, CITING_TITLE, write_sample
from openpyxl import load_workbook
from openpyxl.utils.datetime import to_excel


class EvidenceRefreshTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="citation-evidence-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "library"
        self.old_day = to_excel(date(2024, 1, 1))
        with patch.object(cli, "refresh"), redirect_stdout(StringIO()):
            cli.init(self.root)
            cli.add_work(self.root, Namespace(
                title="a fictional study of tree shade and walking", authors="Taylor Example",
                year=2025, doi="", url="", venue="", folder="", group="Primary",
            ))
            write_sample(self.root)
        self.review_path = self.root / "review.json"
        self.review = json.loads(self.review_path.read_text())

    def state(self):
        book = load_workbook(self.root / cli.BOOK)
        try:
            return {name: {
                identifier: cli.entry(book, name, row)
                for identifier, row in cli.table_rows(book, name).items()
            } for name in ("Citing Works", "Citation Links", "Evidence")}
        finally:
            book.close()

    def seed_web_evidence(self, tier="Publisher verified"):
        book = load_workbook(self.root / cli.BOOK)
        try:
            cli.write_row(book, "Citing Works", {
                "Citer_ID": "C0001", "Title": CITING_TITLE, "Authors": CITING_AUTHOR,
                "Year": 2026, "Canonical_URL": "https://example.org/citing-paper",
                "Checked_On": self.old_day,
            })
            cli.write_row(book, "Citation Links", {
                "Link_ID": "L0001", "Citer_ID": "C0001", "Cited_Work_ID": "W0001",
                "Verification": tier, "Primary_Evidence_ID": "E0001",
                "Author_Overlap": "Independent verified", "First_Seen": self.old_day,
                "Last_Checked": self.old_day, "Provenance_Label": "fictional web reference",
            })
            cli.write_row(book, "Evidence", {
                "Evidence_ID": "E0001", "Link_ID": "L0001",
                "Source_Type": "fictional publisher references",
                "Source_URL": "https://example.org/citing-paper#reference-1",
                "Locator": "reference 1", "Evidence_Tier": tier, "Checked_On": self.old_day,
                "Evidence_Notes": "fictional prior evidence",
            })
            cli.write_row(book, "PDF Retrieval", {
                "Citer ID": "C0001", "Year": 2026, "Title": CITING_TITLE,
                "Cited work IDs": "W0001", "Download status": "Online source checked",
                "Article / repository URL": "https://example.org/citing-paper",
                "Checked": self.old_day,
            })
            book.save(self.root / cli.BOOK)
        finally:
            book.close()

    def apply(self, review=None):
        value = review or self.review
        self.review_path.write_text(json.dumps(value), encoding="utf-8")
        output = StringIO()
        with patch.object(cli, "refresh"), redirect_stdout(output):
            cli.apply_review(self.root, self.review_path)
        return output.getvalue()

    def requeue(self, name):
        manifest = json.loads((self.root / cli.CATALOGUE).read_text())
        held = self.root / manifest["files"][0]["paths"][0]
        relative = "inbox/" + name
        (self.root / relative).write_bytes(held.read_bytes())
        return {**self.review, "pdf": relative}

    def test_existing_web_proof_gains_local_primary_without_new_link(self):
        self.seed_web_evidence()
        before = self.state()
        output = self.apply()
        after = self.state()
        self.assertEqual(len(after["Citing Works"]), 1)
        self.assertEqual(len(after["Citation Links"]), 1)
        self.assertEqual(len(after["Evidence"]), 2)
        self.assertEqual(after["Evidence"]["E0001"], before["Evidence"]["E0001"])
        link = after["Citation Links"]["L0001"]
        self.assertEqual(link["Primary_Evidence_ID"], "E0002")
        self.assertEqual(link["First_Seen"], before["Citation Links"]["L0001"]["First_Seen"])
        self.assertGreater(link["Last_Checked"], before["Citation Links"]["L0001"]["Last_Checked"])
        self.assertEqual(link["Verification"], "Publisher verified")
        proof = after["Evidence"]["E0002"]
        source = urlsplit(proof["Source_URL"])
        self.assertEqual(source.fragment, "page=2")
        self.assertTrue((self.root / unquote(source.path)).is_file())
        self.assertIn("0 new links, 0 verification upgrades, 1 evidence refreshes", output)
        event = json.loads((self.root / "catalog/import_log.jsonl").read_text().splitlines()[-1])
        self.assertEqual(event["evidence_refreshes"], 1)

    def test_corrected_page_preserves_previous_local_proof(self):
        first = {**self.review, "links": [{"work_id": "W0001", "page": 1}]}
        self.apply(first)
        before = self.state()
        corrected = self.requeue("corrected reference.pdf")
        output = self.apply(corrected)
        after = self.state()
        self.assertEqual(len(after["Citation Links"]), 1)
        self.assertEqual(len(after["Evidence"]), 2)
        self.assertEqual(after["Evidence"]["E0001"], before["Evidence"]["E0001"])
        self.assertEqual(after["Citation Links"]["L0001"]["Primary_Evidence_ID"], "E0002")
        self.assertEqual(after["Evidence"]["E0002"]["Locator"], "pdf page 2")
        self.assertIn("1 evidence refreshes", output)

    def test_weaker_local_evidence_preserves_direct_primary_and_date(self):
        self.seed_web_evidence()
        before = self.state()
        output = self.apply({**self.review, "verification": "Excerpt only"})
        after = self.state()
        self.assertEqual(after["Citation Links"]["L0001"], before["Citation Links"]["L0001"])
        self.assertEqual(after["Evidence"]["E0001"], before["Evidence"]["E0001"])
        self.assertEqual(after["Evidence"]["E0002"]["Evidence_Tier"], "Excerpt only")
        self.assertIn("0 verification upgrades, 1 evidence refreshes", output)

    def test_identical_local_proof_is_not_appended_again(self):
        self.apply()
        before = self.state()
        output = self.apply(self.requeue("identical copy.pdf"))
        after = self.state()
        self.assertEqual(after["Evidence"], before["Evidence"])
        self.assertEqual(after["Citation Links"]["L0001"]["Primary_Evidence_ID"], "E0001")
        self.assertEqual(len(after["Citing Works"]), 1)
        self.assertEqual(len(after["Citation Links"]), 1)
        self.assertIn("0 new links, 0 verification upgrades, 0 evidence refreshes", output)

    def test_verification_upgrade_is_not_counted_as_evidence_refresh(self):
        self.seed_web_evidence("Excerpt only")
        output = self.apply()
        state = self.state()
        self.assertEqual(state["Citation Links"]["L0001"]["Verification"], "Publisher verified")
        self.assertEqual(state["Citation Links"]["L0001"]["Primary_Evidence_ID"], "E0002")
        self.assertIn("0 new links, 1 verification upgrades, 0 evidence refreshes", output)

    def test_new_direct_source_can_become_primary_at_the_same_strength(self):
        self.seed_web_evidence()
        output = self.apply({**self.review, "verification": "Institution verified"})
        state = self.state()
        self.assertEqual(state["Citation Links"]["L0001"]["Verification"], "Institution verified")
        self.assertEqual(state["Evidence"]["E0001"]["Evidence_Tier"], "Publisher verified")
        self.assertEqual(state["Evidence"]["E0002"]["Evidence_Tier"], "Institution verified")
        self.assertIn("0 verification upgrades, 1 evidence refreshes", output)


if __name__ == "__main__":
    unittest.main()
