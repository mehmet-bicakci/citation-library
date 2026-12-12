"""Fictional provider receipts for read-only discovery comparisons."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from library import discovery_history, search_data


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.links = [{"Link_ID": key, "Citer_ID": source, "Cited_Work_ID": work}
                      for key, source, work in [("L1", "C1", "W1"), ("L2", "C1", "W2"),
                                                ("L3", "C2", "W1")]]
        self.saved = {
            "schema_version": 1, "source_workbook_sha256": sha256(b"fictional").hexdigest(),
            "latest_run": {"id": 8, "summary": {"imported_records": 1}},
            "latest_search": {"id": 7, "status": "partial"},
            "coverage": [{"provider": "openalex", "work_id": "W2", "run_id": 7, "status": "blocked"}],
            "candidates": [
                {"known_citer_id": "C1", "observations": [
                    {"work_id": "W1", "provider": "openalex"},
                    {"work_id": "W1", "provider": "semantic_scholar"},
                    {"work_id": "W1", "provider": "openalex"},
                    {"work_id": "W2", "provider": "import:Example"}]},
                {"known_citer_id": "C2", "observations": [{"work_id": "W2", "provider": "openalex"}]},
                {"known_citer_id": "", "observations": [{"work_id": "W2", "provider": "openalex"}]},
            ],
        }

    def test_exact_pairs_are_deduplicated_across_history(self):
        before = deepcopy(self.saved)
        history = discovery_history(self.saved, iter(self.links))
        self.assertEqual(history["providers"], ["openalex", "semantic_scholar"])
        self.assertEqual(history["seen"], {"L1": ["openalex", "semantic_scholar"], "L2": [], "L3": []})
        self.assertEqual(self.saved, before)

    def test_known_empty_results_are_distinct_from_unavailable_history(self):
        self.saved["candidates"] = []
        self.assertEqual(discovery_history(self.saved, self.links)["seen"], dict(L1=[], L2=[], L3=[]))
        for changes in ({"latest_search": {}}, {"latest_search": self.saved["latest_run"]},
                        {"coverage": []}, {"source_workbook_sha256": ""},
                        {"candidates": [{}]}, {"candidates": [{"observations": [{"provider": "openalex"}]}]}):
            with self.subTest(changes=changes):
                self.assertIsNone(discovery_history({**self.saved, **changes}, self.links))

    def test_stale_or_incomplete_snapshot_preserves_the_registered_view(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "catalog").mkdir()
            path = root / "catalog/search_results.json"
            workbook = root / "citation_tracker.xlsx"
            workbook.write_bytes(b"changed")
            path.write_text(json.dumps(self.saved), encoding="utf-8")
            self.assertIsNone(discovery_history(search_data(root), self.links))
            workbook.write_bytes(b"fictional")
            self.assertIsNotNone(discovery_history(search_data(root), self.links))
            del self.saved["candidates"]
            path.write_text(json.dumps(self.saved), encoding="utf-8")
            self.assertIsNone(discovery_history(search_data(root), self.links))
