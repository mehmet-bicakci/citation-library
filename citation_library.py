#!/usr/bin/env python3
"""Maintain a private data folder using the citation library source checkout."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import unicodedata
from urllib.parse import quote, urlsplit

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import range_boundaries
from openpyxl.utils.datetime import to_excel
from openpyxl.worksheet.table import Table, TableStyleInfo
from pypdf import PdfReader

PROJECT = Path(__file__).resolve().parent
HELPERS = PROJECT / "helpers"
sys.path.insert(0, str(HELPERS))
from intake import digest, install_plan, relative_target, safe_inbox_file
from library_paths import external_library
from validate_citation_tracker import TABLES, TIERS, normalize_doi

BOOK = "citation_tracker.xlsx"
CATALOGUE = "catalog/pdf_files.json"
HEADERS = {
    "My Works": ("Work_ID", "Track_Group", "Year", "Title", "Output_Type", "Publication_Status",
                 "DOI", "Alternate_ID", "Authors", "Venue", "Canonical_URL", "Metadata_Notes",
                 "Checked_On", "Citation_Links", "Volume", "Issue", "Pages / Article number"),
    "Citing Works": ("Citer_ID", "Title", "Year", "Authors", "Venue", "DOI", "Canonical_URL",
                      "Alternate_ID", "Metadata_Notes", "Checked_On"),
    "Citation Links": ("Link_ID", "Citer_ID", "Cited_Work_ID", "Verification", "Author_Overlap",
                       "Citation_Context", "Primary_Evidence_ID", "First_Seen", "Last_Checked",
                       "Next_Action", "Provenance_Label"),
    "Evidence": ("Evidence_ID", "Link_ID", "Source_Type", "Source_URL", "Locator",
                 "Checked_On", "Evidence_Tier", "Evidence_Notes"),
    "Review Queue": ("Queue_ID", "Queue_Type", "Status", "Candidate_Title", "Year", "Authors", "Venue",
                     "Candidate_DOI", "Proposed_Work_ID", "Existing_Citer_ID", "Origin", "Import_Row",
                     "Required_Action", "Last_Reviewed", "Priority", "Notes"),
    "Check Log": ("Run_ID", "Checked_On", "Source", "Scope", "Records_Examined", "New_Links",
                  "Queue_Left_Open", "Result_and_Metrics", "Limitations", "Source_URL"),
    "PDF Retrieval": ("Citer ID", "Year", "Title", "Cited work IDs", "DOI", "Retrieval type",
                      "Direct PDF URL", "Article / repository URL", "Local file / planned filename",
                      "Download status", "Notes", "Checked"),
}
DATE_FIELDS = {"Checked_On", "First_Seen", "Last_Checked", "Last_Reviewed", "Checked"}
DIRECT = {"Publisher verified", "Institution verified"}
REVIEW_TIERS = DIRECT | {"Excerpt only"}
TIER_STRENGTH = {"Index only": 0, "Excerpt only": 1, "Cross-indexed": 2,
                 "Institution verified": 3, "Publisher verified": 3}


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def make_workbook(path):
    book = Workbook()
    dashboard = book.active
    dashboard.title = "Dashboard"
    dashboard["B2"] = "citation library"
    dashboard["B2"].font = Font(size=19, bold=True, color="235F4F")
    dashboard.column_dimensions["B"].width = 32
    dashboard.column_dimensions["C"].width = 18
    for name, headers in HEADERS.items():
        sheet = book.create_sheet(name)
        sheet.append(headers)
        sheet.freeze_panes = "B2"
        sheet.sheet_view.showGridLines = False
        for column, header in enumerate(headers, 1):
            sheet.column_dimensions[get_column_letter(column)].width = (
                58 if "Title" in header or header in {"Source_URL", "Local file / planned filename"}
                else max(14, min(27, len(header) + 4))
            )
        table = Table(displayName=TABLES[name][0], ref=f"A1:{get_column_letter(len(headers))}2")
        table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium4", showRowStripes=True)
        sheet.add_table(table)
    counts = {
        "Primary works": '=COUNTIF(tblWorks[Track_Group],"Primary")',
        "Supplemental outputs": '=COUNTIF(tblWorks[Track_Group],"Supplemental")',
        "Distinct citing works": '=COUNTA(tblCitingWorks[Citer_ID])',
        "Citation relationships": '=COUNTA(tblCitationLinks[Link_ID])',
        "Open candidates": '=COUNTIFS(tblReviewQueue[Queue_ID],"<>",tblReviewQueue[Status],"<>Resolved",tblReviewQueue[Status],"<>Excluded")',
        "Directly verified links": '=COUNTIF(tblCitationLinks[Verification],"Publisher verified")+COUNTIF(tblCitationLinks[Verification],"Institution verified")',
        "Awaiting direct verification": '=COUNTA(tblCitationLinks[Link_ID])-C10',
        "Self-citations": '=COUNTIF(tblCitationLinks[Author_Overlap],"Self-citation")',
    }
    counts.update({tier: f'=COUNTIF(tblCitationLinks[Verification],"{tier}")' for tier in TIERS})
    for row, (label, formula) in enumerate(counts.items(), 5):
        dashboard.cell(row, 2, label)
        dashboard.cell(row, 3, formula)
    dashboard.sheet_view.showGridLines = False
    book.save(path)


def table_rows(book, name):
    sheet = book[name]
    _, _, _, last = range_boundaries(sheet.tables[TABLES[name][0]].ref)
    return {
        str(sheet.cell(row, 1).value): row
        for row in range(2, last + 1) if sheet.cell(row, 1).value
    }


def entry(book, name, row):
    sheet = book[name]
    return {header: sheet.cell(row, col).value or "" for col, header in enumerate(HEADERS[name], 1)}


def write_row(book, name, values, row=None):
    sheet = book[name]
    table = sheet.tables[TABLES[name][0]]
    _, _, _, last = range_boundaries(table.ref)
    if row is None:
        row = max(table_rows(book, name).values(), default=1) + 1
    for col, header in enumerate(HEADERS[name], 1):
        if header not in values:
            continue
        cell = sheet.cell(row, col)
        cell.value = values[header]
        if isinstance(values[header], str) and header != "Citation_Links":
            cell.data_type = "s"
        if header in DATE_FIELDS:
            cell.number_format = "yyyy-mm-dd"
    if row > last:
        table.ref = f"A1:{get_column_letter(len(HEADERS[name]))}{row}"
        if table.autoFilter is not None:
            table.autoFilter.ref = table.ref
    return row


def next_id(rows, prefix):
    number = max((int(key[len(prefix):]) for key in rows if re.fullmatch(prefix + r"\d+", key)), default=0)
    return f"{prefix}{number + 1:04d}"


def baseline(root):
    return {name: digest(root / name) for name in (BOOK, CATALOGUE)}


def run_helper(root, name, *args):
    root = external_library(root)
    return subprocess.run([sys.executable, "-B", str(HELPERS / f"{name}.py"), "--root", str(root), *args]).returncode


def refresh(root):
    if run_helper(root, "library"):
        raise ValueError("the data update was saved, but the library view could not be refreshed; run open to retry")


def init(root):
    root = external_library(root)
    root.mkdir(parents=True)
    for folder in ("catalog", "inbox", "pdfs", "sources"):
        (root / folder).mkdir()
    make_workbook(root / BOOK)
    write_json(root / CATALOGUE, {"version": 1, "groups": {}, "files": []})
    write_json(root / "catalog/search_config.json", {
        "schema_version": 1,
        "sources": ["openalex", "semantic_scholar", "opencitations"],
        "unpaywall_email": "",
        "target_overrides": {},
    })
    refresh(root)


def clean_name(value, limit):
    value = unicodedata.normalize("NFC", value.lower())
    value = re.sub(r'[<>:"/\\|?*#\x00-\x1f]', " ", value)
    value = " ".join(value.split()).strip(". ")
    return value.encode("utf-8")[:limit].decode("utf-8", errors="ignore").rstrip(" .")


def install(root, book, catalogue, before, event, files=(), removals=()):
    with TemporaryDirectory(prefix="citation-library-edit-") as folder:
        stage = Path(folder)
        workbook = stage / BOOK
        manifest = stage / "manifest.json"
        book.save(workbook)
        write_json(manifest, catalogue)
        writes = [
            {"source": str(source), "target": target, "sha256": digest(source)}
            for source, target in [(workbook, BOOK), (manifest, CATALOGUE), *files]
        ]
        plan = stage / "plan.json"
        write_json(plan, {
            "schema_version": 1, "baseline": before, "writes": writes,
            "remove_inbox": list(removals), "event": event,
        })
        result = install_plan(root, plan)
        print(json.dumps(result, ensure_ascii=False))


def read_state(root):
    before = baseline(root)
    book = load_workbook(root / BOOK)
    manifest = read_json(root / CATALOGUE)
    if baseline(root) != before:
        raise ValueError("the library changed while it was being read; retry the command")
    return before, book, manifest


def stamp():
    today = datetime.now(timezone.utc).date()
    return today.isoformat(), to_excel(today)


def text_field(record, key, required=False):
    value = record.get(key, "")
    if not isinstance(value, str) or (required and not value.strip()):
        raise ValueError(f"{key} must be {'nonempty ' if required else ''}text")
    return value.strip()


def year_field(value):
    if type(value) is not int or not 1000 <= value <= 2999:
        raise ValueError("year must be a four-digit integer")
    return value


def doi_field(value):
    value = normalize_doi(value)
    if value and not re.fullmatch(r"10\.\d{4,9}/\S+", value):
        raise ValueError("use a DOI such as 10.1234/example")
    return value


def url_field(value):
    if value:
        url = urlsplit(value)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password:
            raise ValueError("source_url must be an ordinary http or https address")
    return value


def add_work(root, args):
    before, book, catalogue = read_state(root)
    rows = table_rows(book, "My Works")
    work_id = next_id(rows, "W")
    title = text_field(vars(args), "title", True)
    authors = text_field(vars(args), "authors", True)
    doi = doi_field(args.doi)
    if any(
        (doi and normalize_doi(work["DOI"]) == doi)
        or (str(work["Title"]).casefold() == title.casefold()
            and str(work["Year"]) == str(args.year)
            and str(work["Authors"]).casefold() == authors.casefold())
        for work in (entry(book, "My Works", row) for row in rows.values())
    ):
        raise ValueError("this work is already tracked")
    date, day = stamp()
    row = max(rows.values(), default=1) + 1
    write_row(book, "My Works", {
        "Work_ID": work_id, "Track_Group": args.group, "Year": year_field(args.year),
        "Title": title, "Authors": authors, "DOI": doi, "Venue": args.venue,
        "Canonical_URL": url_field(args.url) or (f"https://doi.org/{quote(doi, safe='/')}" if doi else ""),
        "Checked_On": day, "Citation_Links": f'=COUNTIF(tblCitationLinks[Cited_Work_ID],A{row})',
    }, row)
    label = clean_name(args.folder or title, 72) or "work"
    catalogue["groups"][work_id] = f"{work_id.lower()} {label}"
    install(root, book, catalogue, before, {"date": date, "event": "tracked work added", "work_id": work_id})
    refresh(root)
    print(f"added {work_id}")


def find_citer(book, rows, title, authors, year, doi):
    hits = []
    for key, row in rows.items():
        record = entry(book, "Citing Works", row)
        recorded_doi = normalize_doi(record["DOI"])
        same_title = title.casefold() == str(record["Title"]).casefold()
        same_author = authors.casefold() == str(record["Authors"]).casefold()
        corroborated = same_title and same_author and str(year) == str(record["Year"])
        if doi and recorded_doi == doi:
            if not corroborated:
                raise ValueError(f"the DOI matches {key}, but its title, authors or year differ; review the identity first")
            hits.append(key)
        elif corroborated:
            if doi and recorded_doi:
                raise ValueError(f"{key} has matching metadata and a different DOI; review the version first")
            hits.append(key)
    if len(hits) > 1:
        raise ValueError("more than one citing record matches; resolve the identity first")
    return hits[0] if hits else ""


def reviewed_links(value, works, page_count):
    if not isinstance(value, list) or not value:
        raise ValueError("links must contain at least one reviewed reference")
    links = {}
    for row in value:
        if not isinstance(row, dict):
            raise ValueError("each link must be a JSON object")
        work = text_field(row, "work_id", True)
        page = row.get("page")
        if work not in works or work in links:
            raise ValueError(f"unknown or repeated work id {work}")
        if type(page) is not int or not 1 <= page <= page_count:
            raise ValueError(f"reference page for {work} must be between 1 and {page_count}")
        links[work] = (page, text_field(row, "notes"), text_field(row, "overlap"))
    return links


def apply_review(root, review_path):
    review = read_json(review_path)
    if not isinstance(review, dict):
        raise ValueError("a review must be a JSON object")
    relative_pdf = text_field(review, "pdf", True)
    pdf = relative_target(root, relative_pdf, inbox=True)
    if not safe_inbox_file(root, pdf):
        raise ValueError("pdf must be a regular file in the inbox")
    pdf_hash = digest(pdf)
    reader = PdfReader(pdf)
    if reader.is_encrypted:
        raise ValueError("unlock the PDF before applying a review")
    pages = len(reader.pages)
    title = text_field(review, "title", True)
    authors = text_field(review, "authors", True)
    surname = text_field(review, "surname", True)
    doi = doi_field(text_field(review, "doi"))
    venue = text_field(review, "venue")
    source_url = url_field(text_field(review, "source_url"))
    url = source_url or (f"https://doi.org/{quote(doi, safe='/')}" if doi else "")
    year = year_field(review.get("year"))
    kind = review.get("kind")
    tier = review.get("verification")
    if kind not in {"full_text", "excerpt"} or tier not in REVIEW_TIERS:
        raise ValueError("choose full_text or excerpt and a supported verification tier")
    before, book, catalogue = read_state(root)
    links = reviewed_links(review.get("links"), table_rows(book, "My Works"), pages)
    citing = table_rows(book, "Citing Works")
    existing = find_citer(book, citing, title, authors, year, doi)
    citer = existing or next_id(citing, "C")
    prior = [item for item in catalogue["files"] if item.get("citer_id") == citer]
    if prior and (len(prior) != 1 or prior[0]["sha256"] != pdf_hash or prior[0]["kind"] != kind):
        raise ValueError("this record has a different held version; review its files before replacing them")
    if any(item["sha256"] == pdf_hash and item.get("citer_id") != citer for item in catalogue["files"]):
        raise ValueError("these PDF bytes are already filed under a different citing record")
    date, day = stamp()
    if not existing:
        write_row(book, "Citing Works", {
            "Citer_ID": citer, "Title": title, "Year": year, "Authors": authors, "Venue": venue,
            "DOI": doi, "Canonical_URL": url, "Checked_On": day,
        })
    link_rows = table_rows(book, "Citation Links")
    existing_links = {}
    for key, row in link_rows.items():
        value = entry(book, "Citation Links", row)
        if value["Citer_ID"] == citer:
            existing_links[value["Cited_Work_ID"]] = (key, row, value)
    all_works = sorted(set(existing_links) | set(links))
    for work in all_works:
        if work not in catalogue["groups"]:
            catalogue["groups"][work] = work.lower()
    filename = f"{year} - {clean_name(surname, 48)} - {clean_name(title, 165)} ({citer.lower()}).pdf"
    if prior:
        filename = Path(prior[0]["paths"][0]).name
    destinations = {work: f'pdfs/{catalogue["groups"][work]}/{year}/{filename}' for work in all_works}
    already = set(prior[0]["paths"]) if prior else set()
    files = [(pdf, target) for target in destinations.values() if target not in already]
    evidence_rows = table_rows(book, "Evidence")
    created = upgraded = refreshed = 0
    for work, (page, notes, overlap) in links.items():
        match = existing_links.get(work)
        link_id, row = match[:2] if match else (next_id(link_rows, "L"), None)
        proof = {
            "Link_ID": link_id, "Source_Type": "local pdf",
            "Source_URL": quote(destinations[work], safe="/") + f"#page={page}",
            "Locator": f"pdf page {page}", "Evidence_Tier": tier, "Evidence_Notes": notes,
        }
        # Reinspection of identical proof must not multiply evidence rows.
        same_proof = None
        for identifier, evidence_row in evidence_rows.items():
            previous_proof = entry(book, "Evidence", evidence_row)
            if all(previous_proof.get(key, "") == value for key, value in proof.items()):
                same_proof = identifier
                break
        evidence_id = same_proof or next_id(evidence_rows, "E")
        if not same_proof:
            evidence_rows[evidence_id] = write_row(book, "Evidence", {
                "Evidence_ID": evidence_id, **proof, "Checked_On": day,
            })
        previous = match[2] if match else None
        weaker = previous and TIER_STRENGTH[tier] < TIER_STRENGTH[previous["Verification"]]
        stronger = previous and TIER_STRENGTH[tier] > TIER_STRENGTH[previous["Verification"]]
        if not previous:
            created += 1
        elif stronger:
            upgraded += 1
        elif not same_proof or (not weaker and previous["Primary_Evidence_ID"] != evidence_id):
            refreshed += 1
        if weaker:
            # Keep the stronger primary proof and its verification date intact.
            continue
        link_rows[link_id] = write_row(book, "Citation Links", {
            "Link_ID": link_id, "Citer_ID": citer, "Cited_Work_ID": work, "Verification": tier,
            "Author_Overlap": overlap or (previous["Author_Overlap"] if previous else ""),
            "Primary_Evidence_ID": evidence_id,
            "First_Seen": previous["First_Seen"] or day if previous else day,
            "Last_Checked": day, "Provenance_Label": "reviewed pdf",
        }, row)
    record = {
        "citer_id": citer, "kind": kind, "year": year, "surname": surname, "title": title,
        "sha256": pdf_hash, "paths": sorted(destinations.values()), "notes": "",
    }
    if prior:
        prior[0]["paths"] = record["paths"]
    else:
        catalogue["files"].append(record)
    retrieval = table_rows(book, "PDF Retrieval")
    # Optional review fields do not erase prior retrieval provenance. A DOI
    # fallback must never displace a more specific repository location.
    prior_retrieval = entry(book, "PDF Retrieval", retrieval[citer]) if citer in retrieval else {}
    canonical = entry(book, "Citing Works", citing[citer]) if existing else {}
    retrieval_doi = doi or prior_retrieval.get("DOI") or canonical.get("DOI", "")
    retrieval_url = (source_url or prior_retrieval.get("Article / repository URL")
                     or canonical.get("Canonical_URL") or url)
    write_row(book, "PDF Retrieval", {
        "Citer ID": citer, "Year": year, "Title": title, "Cited work IDs": "; ".join(all_works),
        "DOI": retrieval_doi, "Retrieval type": "reviewed inbox pdf", "Article / repository URL": retrieval_url,
        "Local file / planned filename": "\n".join(record["paths"]),
        "Download status": "Downloaded - verified PDF" if kind == "full_text" else "PDF excerpt",
        "Checked": day,
    }, retrieval.get(citer))
    update = (f"{citer}: {created} new links, {upgraded} verification upgrades, "
              f"{refreshed} evidence refreshes")
    write_row(book, "Check Log", {
        "Run_ID": next_id(table_rows(book, "Check Log"), "R"), "Checked_On": day,
        "Source": "pdf inbox intake", "Scope": relative_pdf, "Records_Examined": 1,
        "New_Links": created, "Result_and_Metrics": update, "Source_URL": url,
    })
    # Copy checked inbox bytes to staging. The installer rechecks the original before removing it.
    with TemporaryDirectory(prefix="citation-library-pdf-") as folder:
        staged_pdf = Path(folder) / "source.pdf"
        staged_pdf.write_bytes(pdf.read_bytes())
        if digest(staged_pdf) != pdf_hash:
            raise ValueError("the inbox PDF changed while it was being read")
        install(root, book, catalogue, before, {
            "date": date, "event": "pdf inbox intake", "citer_id": citer, "source_sha256": pdf_hash,
            "new_links": created, "verification_upgrades": upgraded, "evidence_refreshes": refreshed,
        }, [(staged_pdf, target) for _, target in files],
            [{"path": relative_pdf, "sha256": pdf_hash}])
    if (root / "catalog/search.sqlite3").exists() and run_helper(root, "harvest", "--reconcile"):
        print("the update was filed. run reconcile to refresh the search results.", file=sys.stderr)
    run_helper(root, "intake", "--scan", "--quiet")
    refresh(root)
    print(update)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", type=Path, default=Path.cwd(), help="path to your private library")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="create a blank library").add_argument("folder", type=Path)
    add = commands.add_parser("add-work", help="track one of your publications")
    for key in ("title", "authors"):
        add.add_argument(f"--{key}", required=True)
    add.add_argument("--year", type=int, required=True)
    add.add_argument("--doi", default="")
    add.add_argument("--url", default="")
    add.add_argument("--venue", default="")
    add.add_argument("--folder", default="", help="short label for the PDF folder")
    add.add_argument("--group", choices=("Primary", "Supplemental"), default="Primary")
    commands.add_parser("apply", help="file a reviewed PDF").add_argument("review", type=Path)
    for name in ("open", "scan", "search", "validate", "reconcile", "recover"):
        commands.add_parser(name)
    args = parser.parse_args()
    root = args.library.expanduser().resolve()
    try:
        if args.command != "init":
            root = external_library(root)
        if args.command == "init":
            init(args.folder.expanduser().resolve())
        elif not (root / BOOK).is_file():
            raise ValueError("no citation library at this location. initialize it or set --library")
        elif args.command == "add-work":
            add_work(root, args)
        elif args.command == "apply":
            apply_review(root, args.review)
        elif args.command == "open":
            run_helper(root, "intake", "--scan", "--quiet")
            return run_helper(root, "library", "--open")
        elif args.command == "scan":
            return run_helper(root, "intake", "--scan")
        elif args.command == "search":
            result = run_helper(root, "harvest")
            return run_helper(root, "library") or result
        elif args.command == "validate":
            return run_helper(root, "validate_citation_tracker")
        elif args.command == "reconcile":
            return run_helper(root, "harvest", "--reconcile") or run_helper(root, "library")
        elif args.command == "recover":
            return run_helper(root, "intake", "--recover")
    except Exception as error:
        print(f"citation library: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
