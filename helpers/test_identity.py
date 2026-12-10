"""Offline citing-work identity regressions using fictional bylines."""
from hashlib import sha256
import json
import unittest

import harvest as h
from test_harvest import Fixture, oa_row, paper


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

    def test_conflicting_versions_do_not_force_an_unidentified_record_into_a_doi_match(self):
        self.tables["Citing Works"]["C1"]["DOI"] = "10.1234/confirmed"
        self.add(dict(self.first, doi="10.1234/other"))
        pending = self.add(dict(self.first, provider_id="W21"))
        confirmed = self.add(dict(self.first, provider_id="S99", doi="10.1234/confirmed"),
                             "semantic_scholar")
        self.assertNotEqual(pending, confirmed)
        rows = self.results()
        self.assertEqual(rows["W21"]["pending_work_ids"], ["P01"])
        self.assertEqual(rows["S99"]["known_citer_id"], "C1")
        self.assertEqual(self.add(dict(self.first, provider_id="W22", doi="10.1234/confirmed")),
                         confirmed)

    def test_conflicting_workbook_versions_do_not_make_a_metadata_match_unique(self):
        works = self.tables["Citing Works"]
        works["C2"] = dict(works["C1"], Citer_ID="C2", DOI="10.1234/other")
        self.assertEqual(h.known_citer(dict(self.first, doi="10.1234/unknown"), self.tables), "")
        self.assertEqual(h.known_citer(dict(self.first, doi="10.1234/other"), self.tables), "C2")

    def test_initials_only_do_not_resolve_a_citer(self):
        for byline in ("J. Smith", "Smith", "Smith, J."):
            with self.subTest(byline=byline):
                self.tables["Citing Works"]["C1"]["Authors"] = byline
                self.assertEqual(h.known_citer(dict(self.first, authors=byline), self.tables), "")


class TargetIdentityTests(Fixture):
    def test_non_doi_targets_require_the_complete_byline_on_both_sources(self):
        work = dict(self.work, DOI="", Authors="Smith, Jane; John Doe")
        for source in ("openalex", "semantic_scholar"):
            provider = h.Provider(source, None, self.config)
            def resolve(names, target=work):
                row = dict(oa_row(), authorships=[{"author": {"display_name": n}} for n in names])
                semantic = {"paperId": "S1", "title": row["title"], "year": 2025,
                            "authors": [{"name": n} for n in names]}
                provider.get = lambda *args: {"results": [row], "data": [semantic]}
                return provider.resolve(target)

            self.assertTrue(resolve(["Jane Smith", "John Doe"]))
            self.assertIsNone(resolve(["Jane Smith"], dict(work, Year="2024")))
            for names in (["Bob Smith", "Ray Taylor"], ["Jane Smith"], ["Smith"], ["J. Smith"], []):
                with self.subTest(source=source, names=names), self.assertRaises(h.SearchError) as err:
                    resolve(names)
                self.assertEqual(err.exception.status, "needs_review")
            with self.assertRaises(h.SearchError):
                resolve(["Smith"], dict(work, Authors="Smith"))

    def test_truncated_openalex_byline_is_not_complete(self):
        provider = h.Provider("openalex", None, self.config)
        provider.get = lambda *args: {"results": [dict(oa_row(), is_authors_truncated=True)]}
        with self.assertRaises(h.SearchError) as err:
            provider.resolve(dict(self.work, DOI=""))
        self.assertEqual(err.exception.status, "needs_review")

    def test_legacy_cache_rechecks_only_automatic_title_matches(self):
        works = self.tables["My Works"]
        works["P02"] = dict(self.work, Work_ID="P02", DOI="")
        works["P03"] = dict(self.work, Work_ID="P03", DOI="")
        self.config["target_overrides"] = {"P03": {"openalex": "W3"}}
        self.snapshot()
        store = self.store()
        for key, work in works.items():
            identity = [work["DOI"], work["Title"], work["Authors"], work["Year"],
                        work["Output_Type"], "W3" if key == "P03" else None]
            fingerprint = sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
            store.db.execute("INSERT INTO targets VALUES(?,?,?,?,?)",
                             ("openalex", key, fingerprint, "W" + key[-1], h.now()))
        store.db.commit()

        class Client:
            calls = 0
            def json(self, source, url, params, headers):
                self.calls += 1
                if "search" in params:
                    return {"results": [dict(oa_row(), authorships=[])]}
                return {"meta": {"count": 0}, "results": []}

        data, code = h.run(self.root, self.config, Client())
        self.assertEqual(code, 1)
        self.assertEqual({r["work_id"]: r["status"] for r in data["coverage"]},
                         {"P01": "complete", "P02": "needs_review", "P03": "complete"})
        self.assertEqual(dict(store.db.execute("SELECT work_id, fingerprint FROM targets"))["P03"],
                         fingerprint)


if __name__ == "__main__":
    unittest.main()
