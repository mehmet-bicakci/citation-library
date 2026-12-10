"""Deterministic safety, identity and adapter tests; no network or live writes."""
import sys
sys.dont_write_bytecode=True
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"helpers"))
import harvest as h
from hashlib import sha256
import io
import json
import tempfile
import unittest
from unittest.mock import patch

PDF=b"%PDF-1.4\n"+b"x"*120+b"\n%%EOF\n"


def paper(title="A citing article",doi="10.1234/citer",provider_id="W2",year="2026"):
    return {"title":title,"authors":"Jane Smith; John Doe","year":year,"doi":doi,"provider_id":provider_id,"url":"https://doi.org/"+doi,"pdf_urls":[],"raw":{}}


def oa_row(identifier="W1",target=True,doi_value=None):
    return {"id":"https://openalex.org/"+identifier,"title":"Target article" if target else "A citing article","doi":"https://doi.org/"+(doi_value or ("10.1234/target" if target else "10.1234/citer")),"publication_year":2025 if target else 2026,"authorships":[{"author":{"display_name":"Jane Smith"}}]}


class Fixture(unittest.TestCase):
    def setUp(self):
        # Fixtures deliberately exercise the hash-verified portable snapshot
        # loader, independent of where an installed validator happens to live.
        fixture_loader=patch.dict(sys.modules,{"validate_citation_tracker":None})
        fixture_loader.start();self.addCleanup(fixture_loader.stop)
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        (self.root/"catalog").mkdir();(self.root/"inbox").mkdir()
        workbook=self.root/"citation_tracker.xlsx";workbook.write_bytes(b"fixture-authority")
        self.work={"Work_ID":"P01","Title":"Target article","Authors":"Jane Smith","Year":"2025","DOI":"10.1234/target","Output_Type":"Journal article","Track_Group":"Primary"}
        self.tables={"My Works":{"P01":self.work},"Citing Works":{},"Citation Links":{}}
        (self.root/"catalog/pdf_files.json").write_text(json.dumps({"files":[],"groups":{}}))
        self.snapshot()
        self.config={**h.DEFAULTS,"sources":["openalex"],"max_pdfs":0,"work_ids":[],"request_interval":0}

    def snapshot(self):
        (self.root/"catalog/records.json").write_text(json.dumps({"source_sha256":sha256((self.root/"citation_tracker.xlsx").read_bytes()).hexdigest(),"tables":self.tables}))

    def store(self):
        store=h.Store(self.root/"catalog/search.sqlite3");self.addCleanup(store.db.close);return store


class IdentityTests(Fixture):
    def test_doi_author_and_version_boundaries(self):
        self.assertTrue(h.strong_match(paper(),paper(title="Different title")))
        self.assertFalse(h.strong_match(paper(),paper(doi="10.1234/different")))
        self.assertTrue(h.strong_match(paper(doi=""),paper()))
        self.assertFalse(h.strong_match(paper(doi=""),paper(year="2025")))
        self.assertFalse(h.strong_match(paper(doi=""),{**paper(),"authors":"Someone Else"}))
        self.assertEqual(h.doi("https://doi.org/10.1234/ABC"),"10.1234/abc")
        for value in ["N/A","NA","None","—", "https://example.org/article", "10.1234/a b"]:self.assertEqual(h.doi(value),"")

    def test_only_explicit_canonical_doi_aliases_resolve_other_primary_doi(self):
        tables={"Citing Works":{"C0001":{"Citer_ID":"C0001","Title":"A citing article","Authors":"Jane Smith; John Doe","Year":"2026","DOI":"10.1234/primary-version","Alternate_ID":"doi:10.1234/alternate-version"}}}
        candidate=paper(doi="10.1234/alternate-version")
        self.assertEqual(h.known_citer(candidate,tables),"C0001")
        self.assertEqual(h.known_citer(paper(doi="10.1234/unrelated-version"),tables),"")
        tables["Citing Works"]["C0001"]["Alternate_ID"]="Possible republication DOI10.1234/alternate-version pending version assessment"
        self.assertEqual(h.known_citer(candidate,tables),"")
        tables["Citing Works"]["C0001"]["Alternate_ID"]="doi:10.1234/alternate-version"
        tables["Citing Works"]["C0002"]={**tables["Citing Works"]["C0001"],"Citer_ID":"C0002","DOI":"10.1234/alternate-version"}
        self.assertEqual(h.known_citer(candidate,tables),"")

    def test_cross_source_dedup_and_multiple_targets(self):
        store=self.store();cid=store.add(paper(),"P01","openalex",h.now())
        self.assertEqual(store.add(paper(provider_id="S2"),"P02","semantic_scholar",h.now()),cid)
        self.assertEqual(store.db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0],1)
        self.assertEqual(store.db.execute("SELECT COUNT(*) FROM observations").fetchone()[0],2)

    def test_provider_id_dedup_without_bibliography(self):
        store=self.store();p={**paper(doi="",title=""),"authors":""}
        cid=store.add(p,"P01","opencitations",h.now())
        self.assertEqual(store.add(p,"P01","opencitations",h.now()),cid)

    def test_converging_ids_merge_and_preserve_history(self):
        store=self.store();a=paper(doi="",year="2025",provider_id="O1");a["pdf_urls"]=["https://example.org/old.pdf"]
        old=store.add(a,"P01","openalex",h.now())
        newer=store.add(paper(provider_id="S1"),"P02","semantic_scholar",h.now())
        store.db.execute("INSERT INTO dispositions VALUES(?,?,?,?,?)",(old,"P01","excluded","wrong target",h.now()));store.db.commit()
        merged=store.add(paper(provider_id="O1"),"P01","openalex",h.now())
        self.assertEqual(merged,newer)
        self.assertEqual(store.db.execute("SELECT new_id FROM aliases WHERE old_id=?",(old,)).fetchone()[0],newer)
        self.assertEqual(store.db.execute("SELECT COUNT(*) FROM observations WHERE candidate_id=?",(newer,)).fetchone()[0],2)
        self.assertEqual(store.db.execute("SELECT status FROM dispositions WHERE candidate_id=?",(newer,)).fetchone()[0],"excluded")
        self.assertIn("https://example.org/old.pdf",json.loads(store.db.execute("SELECT pdf_urls FROM candidates WHERE id=?",(newer,)).fetchone()[0]))

    def test_same_title_presentation_needs_review(self):
        work={**self.work,"DOI":"","Output_Type":"Conference presentation"}
        provider=h.Provider("openalex",None,self.config)
        with self.assertRaises(h.SearchError) as caught:provider.resolve(work)
        self.assertEqual(caught.exception.status,"needs_review")

    def test_lowercase_safe_filename_byte_limit(self):
        name=h.filename({**paper(title="İSTANBUL / ÇALIŞMA: "+"Uzun Sözcük "*80),"authors":"Ada Örnek"})
        self.assertEqual(name,name.lower());self.assertLessEqual(len(name.encode()),235)
        self.assertNotIn("/",name);self.assertIn("örnek",name)


class AdapterTests(Fixture):
    def test_s2_uses_actual_next_offset(self):
        class C:
            def __init__(self):self.offsets=[]
            def json(self,source,url,params,headers):
                self.offsets.append(params["offset"])
                return {"data":[],**({"next":57} if len(self.offsets)==1 else {})}
        client=C();self.assertEqual(list(h.Provider("semantic_scholar",client,self.config).citations("S1")),[])
        self.assertEqual(client.offsets,[0,57])

    def test_openalex_paging_and_truncation(self):
        class C:
            def __init__(self):self.pages=[]
            def json(self,source,url,params,headers):
                self.pages.append(params["page"])
                start = (params["page"] - 1) * 100
                return {"meta": {"count": 101}, "results": [
                    oa_row(f"W{i}", False) for i in range(start, min(start + 100, 101))
                ]}
        client=C();rows=list(h.Provider("openalex",client,{**self.config,"max_pages":2}).citations("W1"))
        self.assertEqual(len(rows),101);self.assertEqual(client.pages,[1,2])
        with self.assertRaises(h.SearchError) as caught:list(h.Provider("openalex",C(),{**self.config,"max_pages":1}).citations("W1"))
        self.assertEqual(caught.exception.status,"partial")

    def test_incomplete_pages_keep_observations_without_claiming_completion(self):
        class Reply:
            def json(self, *args):
                return {"meta": {"count": total}, "results": rows}

        for total, rows, expected in [(17, [], 0), (2, [oa_row()], 1),
                                     (2, [oa_row(), oa_row()], 1), (None, [oa_row()], 1)]:
            with self.subTest(total=total, rows=len(rows)):
                received = []
                with self.assertRaises(h.SearchError) as failure:
                    received.extend(h.Provider("openalex", Reply(), self.config).citations("W2"))
                self.assertEqual(failure.exception.status, "partial")
                self.assertEqual(len(received), expected)

    def test_rate_limited_runs_rotate_targets_and_keep_provider_backoff(self):
        for key in ("P02", "P03"):
            self.tables["My Works"][key] = dict(self.work, Work_ID=key)
        self.snapshot()

        class Limited:
            calls = 0
            def json(self, *args):
                self.calls += 1
                raise h.HTTPFailure(429)

        attempted = []
        for _ in range(3):
            client = Limited()
            data, code = h.run(self.root, self.config, client)
            self.assertEqual((code, client.calls), (1, 1))
            attempted.extend(row["work_id"] for row in data["coverage"]
                             if row["message"] == "HTTP 429")
        self.assertEqual(attempted, ["P01", "P02", "P03"])

    def test_opencitations_retains_non_doi_and_later_rows(self):
        class C:
            def json(self,*args):return [{"citing":"omid:br/1 arxiv:123"},{"citing":"omid:br/2 doi:10.1234/x"}]
        rows=list(h.Provider("opencitations",C(),self.config).citations("10.1234/target"))
        self.assertEqual(len(rows),2);self.assertEqual(rows[0]["provider_id"],"omid:br/1");self.assertEqual(rows[1]["doi"],"10.1234/x")

    def test_rate_limit_pauses_provider_and_exports_partial(self):
        class C:
            calls=0
            def json(self,*args):self.calls+=1;raise h.HTTPFailure(429)
            def remaining(self):return 60
        self.tables["My Works"]["P02"]={**self.work,"Work_ID":"P02"};self.snapshot()
        client=C();data,status=h.run(self.root,self.config,client)
        self.assertEqual(status,1);self.assertEqual(client.calls,1)
        self.assertEqual({row["status"] for row in data["coverage"]},{"blocked"})
        self.assertEqual(len(data["coverage"]),2);self.assertEqual(data["latest_run"]["status"],"partial")
        self.assertTrue((self.root/"catalog/search_results.json").is_file())

    def test_empty_work_list_does_not_open_network_client(self):
        self.tables["My Works"].clear()
        self.snapshot()
        with patch.object(h, "Client", side_effect=AssertionError("empty library used a provider")):
            with self.assertRaisesRegex(h.SearchError, "No tracked works"):
                h.run(self.root, self.config)
        self.assertFalse((self.root / "catalog/search.sqlite3").exists())

    def test_unknown_work_and_stale_snapshot_fail(self):
        with self.assertRaises(h.SearchError):h.run(self.root,{**self.config,"work_ids":["P99"]},None)
        (self.root/"citation_tracker.xlsx").write_bytes(b"changed")
        with self.assertRaises(h.SearchError):h.load_sources(self.root)


class WorkflowTests(Fixture):
    def test_download_limit_counts_saved_pdfs_and_bounds_failed_candidates(self):
        store = self.store()
        broken = "https://example.org/unavailable.pdf"
        working = "https://example.org/open.pdf"
        for identifier, url in (("10.1234/unavailable", broken), ("10.1234/open", working)):
            candidate = paper(doi=identifier, title=identifier, provider_id=identifier)
            candidate["pdf_urls"] = [url]
            store.add(candidate, "P01", "openalex", h.now())

        class Client:
            def __init__(self):
                self.urls = []

            def remaining(self):
                return 60

            def pdf(self, url):
                self.urls.append(url)
                if url == broken:
                    raise h.SearchError("PDF connection failed TLS certificate verification")
                return PDF, url

        tables, manifest, fingerprints = h.load_sources(self.root)
        client = Client()
        config = {**self.config, "max_pdfs": 1, "max_pdf_candidates": 1}
        self.assertEqual(h.download_pdfs(self.root, store, client, config, tables, manifest, fingerprints), (0, 1))
        self.assertEqual(client.urls, [broken])

        client = Client()
        config["max_pdf_candidates"] = 2
        self.assertEqual(h.download_pdfs(self.root, store, client, config, tables, manifest, fingerprints), (1, 2))
        self.assertEqual(client.urls, [broken, working])
        self.assertEqual(len(list((self.root / "inbox/automatic").glob("*.pdf"))), 1)
        self.assertEqual(
            dict(store.db.execute("SELECT url, status FROM pdfs")),
            {broken: "error", working: "downloaded"},
        )

    def test_csv_ris_import_and_reconcile_disposition(self):
        path=self.root/"citers.csv";path.write_text('Title,Authors,Year,DOI,ArticleURL\nA citing article,Jane Smith,2026,10.1234/citer,https://example.org/article\n')
        first=h.import_file(self.root,path,"Google Scholar","P01")
        candidate=first["candidates"][0];self.assertEqual(candidate["review_status"],"new_work")
        second=h.import_file(self.root,path,"Google Scholar","P01");self.assertEqual(len(second["candidates"]),1)
        rejected=h.reconcile(self.root,(candidate["id"],"P01","excluded","reference points to a different article"))
        self.assertEqual(rejected["candidates"][0]["review_status"],"excluded")
        again=h.import_file(self.root,path,"Google Scholar","P01");self.assertEqual(again["candidates"][0]["review_status"],"excluded")
        ris=self.root/"citers.ris";ris.write_text('TY  - JOUR\nTI  - Another article\nAU  - Smith, Jane\nPY  - 2025/01/01\nDO  - 10.1234/second\nER  -\n')
        self.assertEqual(h.parse_import(ris)[0]["authors"],"Smith, Jane")
        self.assertEqual(h.parse_import(ris)[0]["year"],"2025")
        self.tables["Citing Works"]["C0001"]={"Citer_ID":"C0001","DOI":"10.1234/citer","Title":"A citing article","Authors":"Jane Smith","Year":"2026"}
        self.tables["Citation Links"]["L0001"]={"Citer_ID":"C0001","Cited_Work_ID":"P01"};self.snapshot()
        self.assertEqual(h.reconcile(self.root)["candidates"][0]["review_status"],"already_registered")
        self.assertTrue(list((self.root/"sources/search-imports").glob("*.csv")))

    def test_import_preserves_last_provider_search_beyond_history_limit(self):
        store = self.store()
        db = store.db
        stamp = h.now()
        db.execute("INSERT INTO runs VALUES(1, ?, ?, 'partial', '{}')", (stamp, stamp))
        db.execute("INSERT INTO coverage VALUES(1, 'openalex', 'P01', 'blocked', 0, 'HTTP 429')")
        for run in range(2, 54):
            db.execute("INSERT INTO runs VALUES(?, ?, ?, 'complete', ?)",
                       (run, stamp, stamp, json.dumps({"imported_records": 1})))
            db.execute("INSERT INTO imports(run_id) VALUES(?)", (run,))
        db.commit()
        path = self.root / "citers.csv"
        path.write_text("Title,Authors,Year\nImported article,Alex Smith,2026\n")
        data = h.import_file(self.root, path, "Reading list", "P01")
        self.assertEqual(len(data["runs"]), 52)
        self.assertEqual(data["latest_run"]["id"], 54)
        self.assertEqual(data["candidates"][0]["sources"], ["import:Reading list"])
        self.assertEqual([row["run_id"] for row in data["coverage"]], [1])
        self.assertEqual(data["latest_search"]["status"], "partial")
        providers = {row["id"]: row for row in data["providers"]}
        self.assertEqual(providers["openalex"]["message"], "HTTP 429")
        self.assertNotIn("import:Reading list", providers)

    def test_import_only_has_no_automatic_coverage(self):
        path = self.root / "citers.csv"
        path.write_text("Title,Authors,Year\nImported article,Alex Smith,2026\n")
        data = h.import_file(self.root, path, "Reading list", "P01")
        self.assertEqual(data["coverage"], [])
        self.assertEqual(data["latest_search"], {})
        self.assertEqual(data["latest_run"]["summary"]["imported_records"], 1)

    def test_import_placeholder_dois_do_not_merge_unrelated_articles(self):
        path=self.root/"citers.csv";path.write_text('Title,Authors,Year,DOI\nFirst article,Jane Smith,2026,N/A\nSecond article,Someone Else,2026,N/A\n')
        data=h.import_file(self.root,path,"Scopus","P01")
        self.assertEqual(len(data["candidates"]),2)
        self.assertEqual({c["title"] for c in data["candidates"]},{"First article","Second article"})

    def test_rerun_is_idempotent_and_source_rows_preserved(self):
        class C:
            calls=0
            def json(self,source,url,params,headers):
                self.calls+=1
                return {"meta":{"count":1},"results":[oa_row("W2",False)]} if "/works" in url and "filter" in params else oa_row()
            def remaining(self):return 60
        a,status=h.run(self.root,self.config,C());b,status=h.run(self.root,self.config,C())
        self.assertEqual(len(b["candidates"]),1);self.assertEqual(len(b["runs"]),2)
        self.assertEqual(b["latest_run"]["summary"]["new_candidates"],0)
        self.assertEqual(len(b["candidates"][0]["observations"]),1)

    def test_pdf_duplicate_and_after_move(self):
        store=self.store();p=paper();p["pdf_urls"]=["https://example.org/paper.pdf"];store.add(p,"P01","openalex",h.now())
        class C:
            def pdf(self,url):return PDF,url
            def remaining(self):return 60
        tables,manifest,fp=h.load_sources(self.root)
        count,attempted=h.download_pdfs(self.root,store,C(),{**self.config,"max_pdfs":3},tables,manifest,fp)
        self.assertEqual((count,attempted),(1,1));files=list((self.root/"inbox/automatic").glob("*.pdf"));self.assertEqual(len(files),1)
        self.assertEqual(h.download_pdfs(self.root,store,C(),{**self.config,"max_pdfs":3},tables,manifest,fp),(0,0))
        destination=self.root/"held.pdf";files[0].rename(destination)
        manifest["files"]=[{"sha256":sha256(PDF).hexdigest(),"paths":["held.pdf"],"kind":"excerpt","citer_id":"C9"}]
        self.assertEqual(h.download_pdfs(self.root,store,C(),{**self.config,"max_pdfs":3},tables,manifest,fp),(0,1))
        self.assertEqual(store.db.execute("SELECT path FROM pdfs").fetchone()[0],"held.pdf")

    def test_exact_pdf_bytes_reconcile_translated_title_and_wrong_index_year(self):
        store=self.store()
        source = "https://example.org/repository.pdf"
        indexed = paper(title="Translated test article", doi="10.1234/journal", year="2021")
        indexed["pdf_urls"] = [source]
        cid = store.add(indexed, "P01", "openalex", h.now())
        digest=sha256(PDF).hexdigest()
        self.tables["Citing Works"]["C0003"]={"Citer_ID":"C0003","Title":"Original test article","Authors":"Jane Smith","Year":"2025","DOI":"10.1234/repository"}
        self.tables["Citation Links"]["L0003"]={"Citer_ID":"C0003","Cited_Work_ID":"P01"}
        path=self.root/"held.pdf";path.write_bytes(PDF)
        manifest={"files":[{"sha256":digest,"paths":["held.pdf"],"kind":"full_text","citer_id":"C0003"}]}
        store.db.execute("INSERT INTO pdfs VALUES(?,?,?,?,?,?,?,?)",(cid,source,source,h.now(),"downloaded","inbox/removed-after-filing.pdf",digest,""));store.db.commit()
        data=h.export(self.root,store,self.tables,manifest)
        row=data["candidates"][0]
        self.assertEqual(row["known_citer_id"],"C0003")
        self.assertEqual(row["known_link_work_ids"],["P01"])
        self.assertEqual(row["pending_work_ids"],[])
        self.assertEqual(row["review_status"],"already_registered")
        self.assertEqual(row["identity_basis"],"pdf_sha256")
        self.assertEqual(row["title"],"Translated test article")
        self.assertEqual(row["year"],"2021")
        self.assertEqual(row["matched_canonical_metadata"]["Title"],"Original test article")
        self.assertEqual(row["matched_canonical_metadata"]["Year"],"2025")
        self.assertEqual(row["pdf_status"], "held_full_text")
        self.assertEqual(row["pdf_path"], "held.pdf")

        class NoDownload:
            def remaining(self):
                return 60

            def pdf(self, url):
                raise AssertionError(f"already filed repository PDF downloaded again: {url}")

        fingerprints = h.load_sources(self.root)[2]
        result = h.download_pdfs(
            self.root, store, NoDownload(), {**self.config, "max_pdfs": 1},
            self.tables, manifest, fingerprints,
        )
        self.assertEqual(result, (0, 0))

    def test_pdf_identity_requires_success_and_unique_catalogue_citer(self):
        receipt={"sha256":"abc","status":"error"}
        tables={"Citing Works":{"C1":{},"C2":{}}}
        manifest={"files":[{"sha256":"abc","citer_id":"C1"}]}
        self.assertEqual(h.receipt_citer([receipt],manifest,tables),"")
        receipt["status"]="duplicate"
        self.assertEqual(h.receipt_citer([receipt],manifest,tables),"C1")
        manifest["files"].append({"sha256":"abc","citer_id":"C2"})
        self.assertEqual(h.receipt_citer([receipt],manifest,tables),"")

    def test_text_duplicate_preview_stays_partial_and_is_not_downloaded_again(self):
        store=self.store();candidate=paper(title="A known book",doi="10.1234/sample-book",year="2022")
        candidate["pdf_urls"]=["https://example.org/preview.pdf"]
        cid=store.add(candidate,"P01","openalex",h.now())
        self.tables["Citing Works"]["C0004"]={"Citer_ID":"C0004","Title":"A known book","Authors":"Jane Smith; John Doe","Year":"2022","DOI":"10.1234/sample-book"}
        self.tables["Citation Links"]["L0004"]={"Citer_ID":"C0004","Cited_Work_ID":"P01"}
        preview=self.root/"held-preview.pdf";preview.write_bytes(PDF)
        incoming_hash=sha256(PDF+b"different PDF metadata").hexdigest()
        manifest={"files":[{"sha256":sha256(PDF).hexdigest(),"paths":["held-preview.pdf"],"kind":"preview","citer_id":"C0004"}]}
        store.db.execute("INSERT INTO pdfs VALUES(?,?,?,?,?,?,?,?)",(cid,"https://example.org/preview.pdf","https://example.org/preview.pdf",h.now(),"duplicate_text","held-preview.pdf",incoming_hash,"Matching normalized text; original file retained"));store.db.commit()
        data=h.export(self.root,store,self.tables,manifest)
        row=data["candidates"][0]
        self.assertEqual(row["pdf_status"],"held_preview");self.assertEqual(row["pdf_path"],"held-preview.pdf")
        self.assertEqual(row["review_status"],"already_registered")
        self.assertEqual(row["pdf_receipts"][0]["sha256"],incoming_hash)
        # The incoming hash differs, so a curator's text duplicate decision
        # cannot silently become an exact-byte canonical identity assertion.
        self.assertEqual(h.receipt_citer(row["pdf_receipts"],manifest,self.tables),"")
        class C:
            def pdf(self,url):raise AssertionError("already held text duplicate was downloaded again")
            def remaining(self):return 60
        tables,oldmanifest,fp=h.load_sources(self.root)
        count,attempted=h.download_pdfs(self.root,store,C(),{**self.config,"max_pdfs":1},self.tables,manifest,fp)
        self.assertEqual((count,attempted),(0,0))

    def test_lock_exclusion(self):
        with h.run_lock(self.root):
            with self.assertRaises(h.SearchError):
                with h.run_lock(self.root):pass


class CompactionTests(Fixture):
    def source_record(self):
        return {"id":"https://openalex.org/W2","doi":"https://doi.org/10.1234/citer","title":"An original source title",
            "publication_year":2026,"publication_date":"2026-10-05","type":"article","ids":{"doi":"https://doi.org/10.1234/citer"},
            "authorships":[{"author_position":"first","author":{"id":"https://openalex.org/A2","display_name":"Jane Smith","orcid":"https://orcid.org/0000-0001-0000-0000"},"raw_author_name":"J. Smith","institutions":[{"huge":"x"*10000}]}],
            "primary_location":{"id":"doi:10.1234/citer","pdf_url":"https://example.org/paper.pdf","landing_page_url":"https://doi.org/10.1234/citer","is_oa":True,"license":"cc-by","version":"publishedVersion","source":{"id":"https://openalex.org/S2","display_name":"The journal","issn":["1234-5678"],"type":"journal","countries":["US"]}},
            "referenced_works":["https://openalex.org/W1"],"referenced_works_count":1,"updated_date":"2026-11-01",
            "abstract_inverted_index":{"unused":[1]*10000},"topics":[{"huge":"y"*20000}],"concepts":[{"huge":"z"*20000}],"sustainable_development_goals":[{"huge":"w"*10000}]}

    def test_new_observations_keep_source_identity_references_and_open_access(self):
        raw=self.source_record();before=h.openalex_paper(raw);store=self.store()
        store.add(before,"P01","openalex",h.now())
        kept=json.loads(store.db.execute('SELECT raw FROM observations').fetchone()[0])
        self.assertEqual(kept['authorships'][0]['author'],raw['authorships'][0]['author'])
        self.assertEqual(kept['referenced_works'],raw['referenced_works'])
        self.assertEqual(kept['primary_location']['source']['id'],'https://openalex.org/S2')
        self.assertEqual(kept['primary_location']['license'],'cc-by')
        self.assertEqual(kept['primary_location']['version'],'publishedVersion')
        after=h.openalex_paper(kept)
        for field in ['title','authors','year','doi','url','provider_id','pdf_urls']:self.assertEqual(before[field],after[field])
        self.assertNotIn('abstract_inverted_index',kept);self.assertNotIn('topics',kept);self.assertNotIn('institutions',kept['authorships'][0])

    def test_existing_compaction_is_idempotent_and_preserves_history_and_decisions(self):
        store=self.store();cid=store.add(h.openalex_paper(self.source_record()),'P01','openalex',h.now())
        store.db.execute('UPDATE observations SET raw=?',(json.dumps(self.source_record()),))
        rid=store.db.execute("INSERT INTO runs(started,status,summary) VALUES('2025-01-01','running','{}')").lastrowid
        store.db.execute("INSERT INTO coverage VALUES(?, 'openalex','P01','blocked',0,'HTTP429')",(rid,))
        store.db.execute("INSERT INTO dispositions VALUES(?, 'P01','excluded','different document','2025-01-01')",(cid,))
        store.db.execute("INSERT INTO pdfs VALUES(?, 'https://example.org/paper.pdf','','2025-01-01','error','','','request blocked')",(cid,));store.db.commit()
        def retained_rows():
            return {table:[tuple(r) for r in store.db.execute('SELECT '+('candidate_id,work_id,provider,provider_id,first_seen,last_seen' if table=='observations' else '*')+' FROM '+table+' ORDER BY rowid')] for table in ['runs','coverage','targets','candidates','observations','pdfs','dispositions','imports','aliases']}
        before=retained_rows()
        with patch.object(h.Client,'json',side_effect=AssertionError('compaction must not call a provider')):
            result=h.compact(self.root)
        self.assertEqual(retained_rows(),before)
        self.assertEqual(result['observations_compacted'],1)
        self.assertLess(result['raw_bytes_after'],result['raw_bytes_before']/5)
        text=store.db.execute('SELECT raw FROM observations').fetchone()[0]
        result=h.compact(self.root)
        self.assertEqual(result['observations_compacted'],0)
        self.assertEqual(store.db.execute('SELECT raw FROM observations').fetchone()[0],text)
        self.assertEqual(retained_rows(),before)
        exported=json.loads((self.root/'catalog/search_results.json').read_text())
        self.assertEqual(exported['latest_run']['id'],rid)
        self.assertEqual(exported['latest_run']['status'],'running')
        self.assertEqual(exported['candidates'][0]['pending_work_ids'],[])


class PDFValidationTests(Fixture):
    def fake(self,content,headers=None):
        class Response(io.BytesIO):
            def __init__(self):super().__init__(content);self.headers=headers or {}
            def geturl(self):return "https://example.org/a.pdf"
        class Opener:
            def open(self,*args,**kwargs):return Response()
        client=h.Client({**self.config,"max_pdf_mb":1});client.pdf_opener=Opener();return client

    def test_non_pdf_truncated_and_oversized_rejected(self):
        with patch.object(h,"public_url",lambda value:value):
            for body,headers in [(b'<html>paywall</html>',{}),(b'%PDF-1.4'+b'x'*300,{}),(PDF,{"Content-Length":str(2*1024*1024)})]:
                with self.assertRaises(h.SearchError):self.fake(body,headers).pdf("https://example.org/a.pdf")
            content,url=self.fake(PDF).pdf("https://example.org/a.pdf");self.assertEqual(content,PDF)

    def test_private_and_non_http_urls_rejected(self):
        for url in ["file:///etc/passwd","http://127.0.0.1/a.pdf","https://user:pass@example.org/a.pdf"]:
            with self.assertRaises(h.SearchError):h.public_url(url)


if __name__=="__main__":unittest.main()
