"""Offline citing-work identity regressions using fictional bylines."""
import unittest

import harvest as h
from test_harvest import Fixture, paper


class CandidateIdentityTests(Fixture):
    def setUp(self):
        super().setUp()
        self.db = self.store()
        self.first = paper(doi="", provider_id="W20")
        self.tables["Citing Works"]["C1"] = {
            "Citer_ID": "C1", "Title": self.first["title"], "Year": self.first["year"],
            "Authors": self.first["authors"], "DOI": "",
        }
        self.tables["Citation Links"]["L1"] = {"Citer_ID": "C1", "Cited_Work_ID": "P01"}

    def add(self, item, provider="openalex"):
        return self.db.add(item, "P01", provider, h.now())

    def results(self):
        data = h.export(self.root, self.db, self.tables, {"files": []})
        return {obs["provider_id"]: row for row in data["candidates"] for obs in row["observations"]}

    def test_surname_collision_does_not_hide_unregistered_paper(self):
        one = self.add(self.first)
        other = dict(self.first, authors="Bob Smith; Jane Taylor", provider_id="W21")
        two = self.add(other)
        self.assertNotEqual(one, two)
        self.assertEqual(self.add(other), two)
        self.assertEqual(self.add(self.first), one)
        rows = self.results()
        self.assertEqual(set(rows), {"W20", "W21"})
        self.assertEqual(rows["W20"]["review_status"], "already_registered")
        self.assertEqual(rows["W21"]["pending_work_ids"], ["P01"])
        self.assertEqual(rows["W21"]["known_citer_id"], "")

    def test_identical_byline_distinct_provider_ids_need_review_until_resolved(self):
        one = self.add(self.first)
        two = self.add(dict(self.first, provider_id="W21"))
        self.assertNotEqual(one, two)
        rows = self.results()
        self.assertEqual(set(rows), {"W20", "W21"})
        self.assertTrue(all(row["pending_work_ids"] == ["P01"] for row in rows.values()))
        self.tables["Citing Works"]["C1"]["DOI"] = "10.1234/confirmed"
        self.assertEqual(self.add(dict(self.first, doi="10.1234/confirmed")), one)
        rows = self.results()
        self.assertEqual(rows["W20"]["known_citer_id"], "C1")
        self.assertEqual(rows["W21"]["pending_work_ids"], ["P01"])

    def test_cross_provider_full_byline_matches_but_partial_byline_does_not(self):
        one = self.add(self.first)
        same = dict(self.first, authors="Smith, Jane; Doe, John", provider_id="S42")
        self.assertEqual(self.add(same, "semantic_scholar"), one)
        self.assertEqual(self.results()["S42"]["known_citer_id"], "C1")
        partial = dict(self.first, authors="Jane Smith", provider_id="S43")
        self.assertNotEqual(self.add(partial, "semantic_scholar"), one)
        self.assertEqual(self.results()["S43"]["pending_work_ids"], ["P01"])

    def test_initials_only_do_not_resolve_a_citer(self):
        for byline in ("J. Smith", "Smith", "Smith, J."):
            with self.subTest(byline=byline):
                self.tables["Citing Works"]["C1"]["Authors"] = byline
                self.assertEqual(h.known_citer(dict(self.first, authors=byline), self.tables), "")


if __name__ == "__main__":
    unittest.main()
