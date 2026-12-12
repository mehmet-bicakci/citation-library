"""Exercise search through browser evidence using only public metadata and generated PDFs."""

from dataclasses import dataclass
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.response import addinfourl

from openpyxl import load_workbook
from playwright.sync_api import sync_playwright
from pypdf import PdfReader, PdfWriter

from citation_library import PROJECT as ROOT, refresh
from examples.prepare_demo import add_pdf_page
import harvest


@dataclass(frozen=True)
class Work:
    doi: str
    title: str
    first_author: str
    year: int


@dataclass(frozen=True)
class Citation:
    group: str
    target: Work
    citing: Work
    surname: str
    page: int
    index_doi: str = ""


# Public bibliographic metadata, shortened to first authors. The page numbers
# match the earlier public examples. CI generates substitute PDFs in memory.
CASES = (
    Citation(
        "f3dasm",
        Work("10.21105/joss.06912",
             "f3dasm: Framework for Data-Driven Design and Analysis of Structures and Materials",
             "M. P. van der Schelling", 2024),
        Work("10.48550/arxiv.2408.13843",
             "Consistent machine learning for topology optimization with microstructure-dependent neural network material models",
             "Harikrishnan Vijayakumaran", 2024),
        "vijayakumaran", 32, index_doi="10.1016/j.jmps.2024.106015",
    ),
    Citation(
        "walking and bone density",
        Work("10.1371/journal.pone.0309936",
             "Increased response of postmenopausal bone to interval walking training depends on baseline bone mineral density",
             "Rizka Nugraheni Martyanti", 2024),
        Work("10.3389/fendo.2025.1612739",
             "The effect of non-pharmacological interventions on bone health among patients with low bone mass: a systematic review and meta-analysis",
             "Xiaona Na", 2025),
        "na", 17,
    ),
    Citation(
        "language model structure",
        Work("10.48550/arxiv.2411.16433", "Finding Structure in Language Models",
             "Jaap Jumelet", 2024),
        Work("10.52058/2786-4952-2026-4(62)-3697-3709",
             "Актуалізація психолінгвістики в умовах цифрової трансформації суспільства та глобальних викликів",
             "Лариса Калмикова", 2026),
        "калмикова", 11,
    ),
)


def fixture_pdf(case):
    writer = PdfWriter()
    writer.add_metadata({"/Title": case.citing.title, "/Author": case.citing.first_author})
    for _ in range(1, case.page):
        writer.add_blank_page(width=612, height=792)
    add_pdf_page(writer, "sample references", [f"cited work: https://doi.org/{case.target.doi}"])
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def openalex_work(work, identifier, doi):
    return {
        "id": f"https://openalex.org/{identifier}",
        "doi": f"https://doi.org/{doi}",
        "title": work.title,
        "publication_year": work.year,
        "authorships": [{"author": {"display_name": work.first_author}}],
    }


class FixtureTransport:
    """Serve only the expected OpenAlex and PDF responses at the HTTP boundary."""

    def __init__(self, pdfs):
        self.responses = {}
        self.downloads = []
        for number, (case, pdf) in enumerate(zip(CASES, pdfs), 1):
            target = openalex_work(case.target, f"W{number}", case.target.doi)
            citing = openalex_work(case.citing, f"W{100 + number}", case.index_doi or case.citing.doi)
            pdf_path = f"/sample-{number}.pdf"
            citing["best_oa_location"] = {"is_oa": True, "pdf_url": f"https://example.org{pdf_path}"}
            self.responses["api.openalex.org", f"/works/https://doi.org/{case.target.doi}", ""] = (
                json.dumps(target).encode()
            )
            self.responses["api.openalex.org", "/works", f"cites:W{number}"] = (
                json.dumps({"results": [citing], "meta": {"count": 1}}).encode()
            )
            self.responses["example.org", pdf_path, ""] = pdf

    def open(self, request, timeout):
        url = urlsplit(request.full_url)
        query = parse_qs(url.query)
        key = (url.hostname, unquote(url.path), query.get("filter", [""])[0])
        if key not in self.responses:
            raise AssertionError(f"unexpected fixture request to {url.hostname}{url.path}")
        content = self.responses[key]
        if url.hostname == "example.org":
            self.downloads.append(url.path)
        return addinfourl(io.BytesIO(content), {"Content-Length": str(len(content))}, request.full_url)

    @staticmethod
    def resolve(host, port):
        if host != "example.org":
            raise AssertionError(f"unexpected pdf hostname: {host}")
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("1.1.1.1", port))]


def rows(workbook, name):
    columns, *values = workbook[name].values
    return [dict(zip(columns, row)) for row in values if row[0]]


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


class WorkflowTest(unittest.TestCase):
    def cli(self, library, *args):
        result = subprocess.run(
            [sys.executable, "-B", "citation_library.py", "--library", str(library), *map(str, args)],
            cwd=ROOT, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def search(self, library, transport):
        with (
            patch.object(harvest, "build_opener", return_value=transport),
            patch.object(harvest.socket, "getaddrinfo", side_effect=transport.resolve),
            patch.dict(os.environ, {"OPENALEX_API_KEY": "", "UNPAYWALL_EMAIL": ""}),
        ):
            self.assertEqual(harvest.main(["--root", str(library), "--sources", "openalex"]), 0)
        return read_json(library / "catalog/search_results.json")

    def test_overlap_filter_scopes_evidence_and_download(self):
        with TemporaryDirectory() as folder, sync_playwright() as playwright:
            library = Path(folder) / "sample"
            self.cli(library, "init", library)
            browser = playwright.chromium.launch()
            page = browser.new_page()
            page.goto((library / "Library.html").as_uri())
            page.evaluate("""() => {
                data.citations.push({id:"C99",title:"Example",authors:"A. Example",year:"2025",
                    venue:"",doi:"",files:[],status:"",links:[
                        {work:"W1",grade:"Publisher verified",overlap:"Self-citation",evidence:[]},
                        {work:"W2",grade:"Publisher verified",overlap:"Independent verified",evidence:[]}
                    ]});
            }""")
            page.select_option("#evidence", "independent")
            self.assertEqual(page.locator("#summary strong").first.inner_text(), "1")
            self.assertEqual(page.locator(".record .chip").count(), 1)
            self.assertEqual(page.locator(".evidence").count(), 1)
            self.assertIn("W2", page.locator(".evidence").text_content())
            with page.expect_download() as download:
                page.locator("#export").click()
            csv_text = download.value.path().read_text(encoding="utf-8-sig")
            self.assertIn("W2 (Independent verified)", csv_text)
            self.assertNotIn("W1", csv_text)
            page.select_option("#evidence", "unassessed")
            self.assertEqual(page.locator(".record").count(), 0)
            page.locator("#reset").click()
            self.assertEqual(page.locator(".evidence").count(), 2)
            browser.close()

    def test_browser_review_scope_and_order(self):
        with TemporaryDirectory(prefix="citation-prompts-") as folder, sync_playwright() as playwright:
            library = Path(folder) / "sample library"
            self.cli(library, "init", library)
            browser = playwright.chromium.launch()
            page = browser.new_page()
            page.goto((library / "Library.html").as_uri())

            def request(button):
                page.locator(button).click()
                prompt = page.locator("#ai-text").input_value()
                page.locator("#ai-dialog [data-close]").click()
                return prompt

            page.locator("#weekly").click()
            prompt = request("#ai")
            steps = ["Scan the inbox first", "Run the search command", "Rescan the inbox",
                     "Validate the library", "reconcile any saved search results"]
            offsets = [prompt.index(step) for step in steps]
            self.assertEqual(offsets, sorted(offsets))
            self.assertIn("even if coverage was partial", prompt)

            # An explicit inbox review must stay local even from the search view.
            page.locator("#add").click()
            local = request("#add-ai")
            self.assertIn("Scan the inbox first", local)
            self.assertIn("Do not start a provider search", local)
            self.assertNotIn("Run the search command", local)
            browser.close()

    def test_browser_filters_searches_by_pending_work_and_keeps_focus(self):
        with TemporaryDirectory(prefix="citation-search-view-") as folder, sync_playwright() as playwright:
            library = Path(folder) / "sample library"
            self.cli(library, "init", library)
            for title in ("fictional excluded target", "fictional pending target", "fictional registered target"):
                self.cli(library, "add-work", "--title", title, "--authors", "Alex Chen", "--year", "2024")
            candidates = [
                {"id": "H00001", "title": "mixed review states", "year": 2026,
                 "work_ids": ["W0001", "W0002", "W0003"], "pending_work_ids": ["W0002"],
                 "known_link_work_ids": ["W0003"], "review_status": "new_link",
                 "dispositions": [{"work_id": "W0001", "status": "excluded"}]},
                {"id": "H00002", "title": "older saved result", "year": 2025,
                 "work_ids": ["W0001", "W0002"], "review_status": "new_work",
                 "dispositions": [{"work_id": "W0001", "status": "excluded"}]},
                {"id": "H00003", "title": "reviewed without pending links", "year": 2026,
                 "work_ids": ["W0001"], "pending_work_ids": [], "review_status": "excluded"},
            ]
            search = {"id": 1, "completed": "2025-03-04T12:00:00Z", "status": "partial"}
            upload = {"id": 2, "completed": "2026-03-04T12:00:00Z", "status": "complete",
                      "summary": {"imported_records": 3, "source": "Fictional list"}}
            snapshot = {
                "schema_version": 1, "candidates": candidates, "runs": [upload, search],
                "latest_run": upload, "latest_search": search,
                "providers": [{"id": "openalex", "label": "OpenAlex", "status": "partial"}],
                "coverage": [{"provider": "openalex", "work_id": "W0001", "status": "blocked"}],
            }
            results_file = library / "catalog/search_results.json"
            results_file.write_text(json.dumps(snapshot), encoding="utf-8")
            refresh(library)

            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 390, "height": 844})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto((library / "Library.html").as_uri())
            page.locator("#weekly").press("Enter")
            self.assertIn("2025", page.locator(".search-intro").inner_text())
            self.assertIn("1 temporarily blocked", page.locator(".provider").inner_text())
            self.assertIn("File import", page.locator(".search-run").text_content())
            page.locator("#menu").press("Enter")
            self.assertTrue(page.get_by_role("button", name="automatic searches 2", exact=True)
                            .evaluate("node => node === document.activeElement"))
            page.keyboard.press("Tab")
            self.assertTrue(page.locator("#views .nav").nth(2).evaluate("node => node === document.activeElement"))
            page.keyboard.press("Escape")
            self.assertTrue(page.locator("#menu").evaluate("node => node === document.activeElement"))
            page.keyboard.press("Enter")
            works = page.locator("#works")
            for title, count in zip(("excluded", "pending", "registered"), ("0", "2", "0")):
                work = works.get_by_title(f"fictional {title} target", exact=True)
                self.assertEqual(work.locator(".count").inner_text(), count)

            works.get_by_title("fictional excluded target", exact=True).press("Enter")
            self.assertFalse(page.locator("#rail").is_visible())
            self.assertEqual(page.locator("#result-count").inner_text(), "0 search results for W0001")
            self.assertTrue(page.locator("#heading").evaluate("node => node === document.activeElement"))
            all_results = page.get_by_role("button", name="All search results", exact=True)
            all_results.press("Enter")
            self.assertTrue(all_results.evaluate("node => node === document.activeElement"))
            mixed = page.locator('[data-search-id="H00001"]')
            self.assertIn("excluded", mixed.locator(".tag").inner_text().lower())
            self.assertEqual([x.rsplit(" · ", 1)[-1] for x in mixed.locator(".chip").all_text_contents()],
                             ["excluded", "new link", "registered"])
            page.get_by_role("button", name="New links to review", exact=True).press("Enter")
            page.locator("#menu").press("Enter")
            works.get_by_title("fictional registered target", exact=True).press("Enter")
            self.assertEqual(page.locator("#result-count").inner_text(), "0 search results for W0003")
            page.locator("#menu").press("Enter")
            works.get_by_title("fictional pending target", exact=True).press("Enter")
            self.assertEqual(page.locator(".search-record").count(), 2)

            year = page.locator("#search-year")
            year.focus()
            year.select_option("2025")
            self.assertTrue(year.evaluate("node => node === document.activeElement"))
            self.assertEqual(page.locator(".search-record h3").all_text_contents(), ["older saved result"])
            page.locator("#works").evaluate("node => node.firstElementChild.dataset.retained = 'yes'")
            page.locator("#search").press_sequentially("mixed")
            self.assertTrue(page.locator("#search").evaluate("node => node === document.activeElement"))
            self.assertEqual(page.locator("#works button").first.get_attribute("data-retained"), "yes")
            self.assertEqual(page.locator(".search-record").count(), 0)
            page.get_by_role("button", name="Reset search filters", exact=True).press("Enter")
            self.assertEqual(page.locator("#search").input_value(), "")
            self.assertEqual(year.input_value(), "")
            self.assertEqual(page.locator("#result-count").inner_text(), "2 search results for W0002")
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            # A pre-upgrade snapshot only retained the import's coverage.
            del snapshot["latest_search"]
            snapshot["providers"] = [{"id": "import:Fictional list", "status": "complete"}]
            snapshot["coverage"] = [{"provider": "import:Fictional list", "status": "complete"}]
            results_file.write_text(json.dumps(snapshot), encoding="utf-8")
            refresh(library)
            page.reload()
            page.locator("#weekly").press("Enter")
            self.assertIn("2025", page.locator(".search-intro").inner_text())
            self.assertIn("Reconcile saved results", page.locator(".search-intro").inner_text())
            self.assertEqual(page.locator(".provider").count(), 0)
            self.assertEqual(errors, [])
            browser.close()

    def test_discovery_gaps_follow_the_exact_pair_and_last_search(self):
        with TemporaryDirectory() as folder, sync_playwright() as playwright:
            library = Path(folder) / "sample"
            self.cli(library, "init", library)
            writer = PdfWriter()
            links = []
            for n, title in enumerate(("Fictional cloud study", "Fictional rain study"), 1):
                self.cli(library, "add-work", "--title", title, "--authors", "A. Example", "--year", "2024")
                add_pdf_page(writer, "References", [f"Example, A. (2024). {title}."])
                links.append({"work_id": f"W{n:04d}", "page": n})
            writer.write(library / "inbox/sample.pdf")
            review = library / "review.json"
            review.write_text(json.dumps({
                "pdf": "inbox/sample.pdf", "title": "Fictional weather review", "year": 2025,
                "authors": "Sam Sample", "surname": "Sample", "verification": "Publisher verified",
                "kind": "full_text", "links": links,
            }), encoding="utf-8")
            self.cli(library, "apply", review)
            # One source cites both works. Only the first pair has an automatic observation.
            snapshot = {
                "schema_version": 1,
                "source_workbook_sha256": sha256((library / "citation_tracker.xlsx").read_bytes()).hexdigest(),
                "latest_run": {"id": 4, "summary": {"imported_records": 1}},
                "latest_search": {"id": 3, "status": "partial"},
                "providers": [{"id": "openalex"}, {"id": "opencitations"}],
                "coverage": [
                    {"run_id": 2, "provider": "openalex", "work_id": "W0001", "status": "complete"},
                    {"run_id": 3, "provider": "openalex", "work_id": "W0001", "status": "not_found"},
                    {"run_id": 3, "provider": "openalex", "work_id": "W0002", "status": "complete", "count": 0},
                    {"run_id": 3, "provider": "opencitations", "work_id": "W0002", "status": "complete", "count": 0},
                ],
                "candidates": [{"known_citer_id": "C0001", "pending_work_ids": [], "observations": [
                    {"work_id": "W0001", "provider": "openalex"},
                    {"work_id": "W0002", "provider": "import:Example"},
                ]}],
            }
            path = library / "catalog/search_results.json"
            path.write_text(json.dumps(snapshot), encoding="utf-8")
            refresh(library)
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto((library / "Library.html").as_uri())
            page.locator("#weekly").press("Enter")
            page.locator("#discovery > summary").press("Enter")
            stats = page.locator("#discovery-stats strong")
            stats.first.wait_for()
            self.assertEqual(stats.all_text_contents(), ["1 / 2", "1", "1", "1 / 2"])
            page.locator("#discovery-provider").select_option("opencitations")
            self.assertEqual(stats.all_text_contents(), ["0 / 2", "2", "1", "1 / 1"])
            page.locator("#discovery-reset").press("Enter")
            page.locator("#discovery-filter").select_option("queried")
            self.assertEqual(page.locator("[data-discovery-work]").count(), 1)
            page.locator('[data-discovery-work="W0002"] > summary').press("Enter")
            gap = page.locator('[data-gap-link="L0002"]')
            gap.locator("summary").first.press("Enter")
            gap.locator('a[href$="#page=2"]').wait_for()
            self.assertEqual(gap.locator('a[href$="#page=1"]').count(), 0)
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            snapshot["source_workbook_sha256"] = "0" * 64
            path.write_text(json.dumps(snapshot), encoding="utf-8")
            refresh(library)
            page.reload()
            page.locator("#weekly").press("Enter")
            self.assertEqual(page.locator("#discovery").count(), 0)
            browser.close()

    def test_search_file_evidence_and_repeat(self):
        with TemporaryDirectory(prefix="citation-workflow-") as folder:
            library = Path(folder) / "sample library"
            self.cli(library, "init", library)
            config_path = library / "catalog/search_config.json"
            config = read_json(config_path)
            config_path.write_text(json.dumps({**config, "request_interval": 0}), encoding="utf-8")
            for case in CASES:
                target = case.target
                self.cli(library, "add-work", "--doi", target.doi, "--title", target.title,
                         "--authors", target.first_author, "--year", target.year, "--folder", case.group)

            pdfs = [fixture_pdf(case) for case in CASES]
            transport = FixtureTransport(pdfs)
            workbook_path = library / "citation_tracker.xlsx"
            empty = workbook_path.read_bytes()
            first = self.search(library, transport)
            self.assertEqual(workbook_path.read_bytes(), empty)
            self.assertEqual(first["latest_run"]["summary"]["pdfs_downloaded"], len(CASES))
            self.assertEqual(len(first["candidates"]), len(CASES))
            matches = {row["doi"]: row for row in first["candidates"]}
            settled = time.time() - 60
            for path in (library / "inbox/automatic").glob("*.pdf"):
                os.utime(path, (settled, settled))
            self.assertEqual(json.loads(self.cli(library, "scan"))["ready"], len(CASES))
            intake = read_json(library / "catalog/intake.json")
            by_path = {item["paths"][0]: item for item in intake["items"]}

            for number, (case, expected) in enumerate(zip(CASES, pdfs), 1):
                work_id = f"W{number:04}"
                candidate = matches[case.index_doi or case.citing.doi]
                self.assertEqual(candidate["work_ids"], [work_id])
                self.assertEqual(candidate["pdf_status"], "downloaded")
                relative = candidate["pdf_path"]
                path = library / relative
                self.assertEqual(path.parent, library / "inbox/automatic")
                self.assertEqual(path.read_bytes(), expected)
                self.assertIn(case.target.doi, PdfReader(path).pages[case.page - 1].extract_text())
                self.assertTrue(any(
                    hint["work_id"] == work_id and case.page in hint["pdf_pages"]
                    for hint in by_path[relative]["target_hints"]
                ))
                review = Path(folder) / "review.json"
                review.write_text(json.dumps({
                    "pdf": relative, "title": case.citing.title, "authors": case.citing.first_author,
                    "doi": case.citing.doi, "year": case.citing.year, "surname": case.surname,
                    "kind": "full_text", "verification": "Institution verified",
                    "links": [{"work_id": work_id, "page": case.page}],
                }), encoding="utf-8")
                self.cli(library, "apply", review)
                self.assertFalse(path.exists(), f"filed pdf still in inbox: {relative}")

            self.cli(library, "validate")
            before = workbook_path.read_bytes()
            downloads = transport.downloads.copy()
            repeat = self.search(library, transport)
            summary = repeat["latest_run"]["summary"]
            self.assertEqual(summary["source_observations"], len(CASES))
            self.assertEqual(summary["pdfs_downloaded"], 0)
            self.assertEqual(transport.downloads, downloads)
            self.assertEqual(summary["new_candidates"], 0)
            self.assertEqual(len(repeat["candidates"]), len(CASES))
            self.assertEqual(workbook_path.read_bytes(), before)
            self.assertEqual(list((library / "inbox").rglob("*.pdf")), [])
            for candidate in repeat["candidates"]:
                self.assertEqual(candidate["review_status"], "already_registered")
                self.assertEqual(candidate["pdf_status"], "held_full_text")
            self.cli(library, "reconcile")
            self.check_evidence(library, workbook_path, pdfs)

    def check_evidence(self, library, workbook_path, pdfs):
        workbook = load_workbook(workbook_path, read_only=True)
        try:
            citations = {row["Citer_ID"]: row for row in rows(workbook, "Citing Works")}
            self.assertEqual(len(citations), len(CASES))
            links = {row["Cited_Work_ID"]: row for row in rows(workbook, "Citation Links")}
            evidence = {row["Evidence_ID"]: row for row in rows(workbook, "Evidence")}
            self.assertEqual(len(links), len(CASES))
            self.assertEqual(len(evidence), len(CASES))
        finally:
            workbook.close()
        self.assertEqual(len(list((library / "pdfs").rglob("*.pdf"))), len(CASES))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            for number, (case, expected) in enumerate(zip(CASES, pdfs), 1):
                with self.subTest(group=case.group):
                    link = links[f"W{number:04}"]
                    citer = citations[link["Citer_ID"]]
                    self.assertEqual(citer["DOI"], case.citing.doi)
                    self.assertEqual(citer["Title"], case.citing.title)
                    proof = evidence[link["Primary_Evidence_ID"]]
                    self.assertEqual(proof["Link_ID"], link["Link_ID"])
                    self.assertEqual(proof["Locator"], f"pdf page {case.page}")
                    url = urlsplit(proof["Source_URL"])
                    path = library / unquote(url.path)
                    self.assertEqual(url.fragment, f"page={case.page}")
                    self.assertEqual(path.parent, library / "pdfs" / f"w{number:04} {case.group}" / str(case.citing.year))
                    self.assertTrue(path.name.startswith(f"{case.citing.year} - {case.surname} - "))
                    self.assertEqual(path.name, path.name.lower())
                    self.assertEqual(path.read_bytes(), expected)

                    page = browser.new_page()
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto((library / "Library.html").as_uri())
                    article = page.locator(f"article.record[data-id={link['Citer_ID']}]")
                    self.assertEqual(page.locator("article.record").count(), len(CASES))
                    article.locator("details summary").click()
                    visible_evidence = article.locator(".evidence")
                    self.assertIn(proof["Locator"], visible_evidence.inner_text())
                    source = visible_evidence.get_by_role("link", name="Open source", exact=True)
                    actual = urlsplit(source.evaluate("element => element.href"))
                    self.assertEqual(actual.scheme, "file")
                    self.assertEqual(Path(unquote(actual.path)), path)
                    self.assertEqual(actual.fragment, url.fragment)
                    with page.expect_download() as download:
                        source.click()
                    self.assertEqual(download.value.path().read_bytes(), expected)
                    self.assertEqual(errors, [])
                    page.close()
            browser.close()
