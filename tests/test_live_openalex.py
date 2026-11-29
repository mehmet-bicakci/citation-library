"""Exercise alert stages with local reports and synthetic PDF bytes."""

from contextlib import redirect_stderr
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import live_openalex


class FailureStageTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.library = Path(folder.name).resolve()
        (self.library / "catalog").mkdir()
        self.report = {
            "coverage": [{"provider": "openalex", "work_id": "W0001",
                          "status": "complete", "count": 5, "message": ""}],
            "latest_run": {"summary": {"source_observations": 5, "pdfs_downloaded": 0}},
            "candidates": [],
        }

    def assert_stage(self, stage, harvest_status=0):
        (self.library / "catalog/search_results.json").write_text(
            json.dumps(self.report), encoding="utf-8",
        )
        with self.assertRaises(live_openalex.CheckFailure) as stopped:
            live_openalex.verify(self.library, harvest_status)
        self.assertEqual(stopped.exception.stage, stage)

    def test_partial_search_with_results_is_search_failure(self):
        self.report["coverage"][0].update(status="partial", message="request budget reached")
        self.assert_stage("search", harvest_status=1)

    def test_complete_search_without_citations_is_search_failure(self):
        self.report["coverage"][0]["count"] = 0
        self.assert_stage("search")

    def test_complete_search_without_download_is_pdf_failure(self):
        self.assert_stage("pdf")

    def test_interrupted_collector_after_search_is_pdf_failure(self):
        self.report["latest_run"]["summary"] = {}
        self.assert_stage("pdf", harvest_status=2)

    def test_unreadable_download_is_pdf_failure_even_with_matching_receipt(self):
        path = "inbox/automatic/sample.pdf"
        pdf = self.library / path
        pdf.parent.mkdir(parents=True)
        content = b"not a pdf"
        pdf.write_bytes(content)
        self.report["latest_run"]["summary"]["pdfs_downloaded"] = 1
        self.report["candidates"] = [{
            "work_ids": ["W0001"], "sources": ["openalex"], "pdf_path": path,
            "pdf_receipts": [{"status": "downloaded", "path": path, "sha256": sha256(content).hexdigest()}],
        }]
        self.assert_stage("pdf")

    def test_failed_check_exports_stage_for_notification_job(self):
        output = self.library / "github-output"
        for stage in ("search", "pdf"):
            with (
                self.subTest(stage=stage),
                patch.object(live_openalex, "check", side_effect=live_openalex.CheckFailure(stage, "test")),
                patch.dict("os.environ", {"GITHUB_OUTPUT": str(output)}),
                redirect_stderr(StringIO()),
            ):
                output.write_text("", encoding="utf-8")
                self.assertEqual(live_openalex.main(), 1)
                self.assertEqual(output.read_text(encoding="utf-8"), f"failure_stage={stage}\n")
