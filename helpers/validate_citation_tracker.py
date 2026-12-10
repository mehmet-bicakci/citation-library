"""Check the citation tracker's Excel tables and cached counts without editing it."""

import argparse
import hashlib
import json
import posixpath
import re
import sys
import unicodedata
from collections import Counter
from datetime import date
from pathlib import Path, PurePosixPath
from library_paths import external_library
from urllib.parse import parse_qs, unquote, urlsplit
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile
from pypdf import PdfReader
from pypdf.errors import PdfReadError

NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
ADDRESS = re.compile(r"([A-Z]+)([0-9]+)")
TABLES = {
    "My Works": ("tblWorks", "Work_ID"),
    "Citing Works": ("tblCitingWorks", "Citer_ID"),
    "Citation Links": ("tblCitationLinks", "Link_ID"),
    "Evidence": ("tblEvidence", "Evidence_ID"),
    "Review Queue": ("tblReviewQueue", "Queue_ID"),
    "Check Log": ("tblCheckLog", "Run_ID"),
    "PDF Retrieval": ("tblPdfRetrieval", "Citer ID"),
}
TIERS = (
    "Publisher verified",
    "Institution verified",
    "Cross-indexed",
    "Excerpt only",
    "Index only",
)


def column_number(letters):
    result = 0
    for letter in letters:
        result = 26 * result + ord(letter) - ord("A") + 1
    return result


def coordinates(address):
    column, row = ADDRESS.fullmatch(address.replace("$", "")).groups()
    return int(row), column_number(column)


def text_runs(element):
    if element is None:
        return ""
    return "".join(
        child.text or "" for child in element.findall(".//s:t", NS)
    )


def normalize_doi(value):
    value = unquote(value).strip().casefold()
    return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value).rstrip(".,;")


class Workbook:
    def __init__(self, archive):
        self.archive = archive
        book_part = "xl/workbook.xml"
        sheet_paths = self.relationships(book_part)
        self.sheets = {
            sheet.get("name"): sheet_paths[sheet.attrib[REL]]
            for sheet in self.read_xml(book_part).findall("s:sheets/s:sheet", NS)
        }
        self.strings = []
        if "xl/sharedStrings.xml" in archive.namelist():
            strings = self.read_xml("xl/sharedStrings.xml")
            self.strings = [text_runs(item) for item in strings.findall("s:si", NS)]

    def read_xml(self, part):
        return ET.fromstring(self.archive.read(part))

    def relationships(self, part):
        parent, name = posixpath.split(part)
        rels = self.read_xml(posixpath.join(parent, "_rels", name + ".rels"))
        return {
            rel.attrib["Id"]: posixpath.normpath(
                posixpath.join(parent, rel.attrib["Target"])
            ).lstrip("/")
            for rel in rels
            if rel.get("TargetMode") != "External"
        }

    def grid(self, part, errors):
        cells = {}
        for cell in self.read_xml(part).findall("s:sheetData/s:row/s:c", NS):
            address = cell.attrib["r"]
            value = cell.findtext("s:v", "", NS).strip()
            if cell.get("t") == "s":
                value = self.strings[int(value)].strip()
            if cell.get("t") == "inlineStr":
                value = text_runs(cell.find("s:is", NS)).strip()
            if cell.get("t") == "e":
                errors.append(f"{part} {address} has a formula error ({value}).")
            formula = cell.find("s:f", NS) is not None
            cells[coordinates(address)] = value, formula
        return cells

    def records(self, sheet_name, errors):
        table_name, key_col = TABLES[sheet_name]
        path = self.sheets[sheet_name]
        targets = self.relationships(path)
        worksheet = self.read_xml(path)
        tables = (
            self.read_xml(targets[ref.attrib[REL]])
            for ref in worksheet.findall("s:tableParts/s:tablePart", NS)
        )
        table = next((entry for entry in tables if entry.get("name") == table_name), None)
        if table is None:
            raise ValueError(f"{sheet_name} is missing Excel table {table_name}.")
        first, last = table.attrib["ref"].split(":")
        first_row, first_col = coordinates(first)
        last_row, last_col = coordinates(last)
        last_data_row = last_row - int(table.get("totalsRowCount", "0"))
        headers = [
            col.attrib["name"] for col in table.findall("s:tableColumns/s:tableColumn", NS)
        ]
        if len(headers) != last_col - first_col + 1 or len(set(headers)) != len(headers):
            raise ValueError(f"{table_name} has inconsistent column headers.")
        key_index = first_col + headers.index(key_col)
        cells = self.grid(path, errors)
        for column, header in enumerate(headers, first_col):
            if cells.get((first_row, column), ("", False))[0] != header:
                errors.append(f"{table_name} worksheet header differs from {header}.")
        records = {}
        for row in range(first_row + 1, last_data_row + 1):
            record = {
                header: cells.get((row, col), ("", False))[0]
                for col, header in enumerate(headers, first_col)
            }
            if not any(record.values()):
                continue
            key = record[key_col]
            if not key:
                errors.append(f"{table_name} row {row} is missing {key_col}.")
                continue
            if key in records:
                errors.append(f"{table_name} contains duplicate {key_col} {key}.")
                continue
            if sheet_name == "My Works":
                count_column = first_col + headers.index("Citation_Links")
                if not cells.get((row, count_column), ("", False))[1]:
                    errors.append(f"{key} is missing its citation count formula.")
            records[key] = record
        for (row, col), (value, _) in cells.items():
            if col == key_index and row > last_row and value:
                errors.append(f"{table_name} has a record outside the table at row {row} ({value}).")
        return records


def valid_check_date(value):
    """The workbook reader returns Excel serial dates or ISO date strings."""
    value = str(value).strip()
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        return 1 <= float(value) < 2958466
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def direct_source(line):
    """Check source structure only. A reviewer still needs to inspect the reference."""
    try:
        source = urlsplit(line)
        if source.scheme in {"http", "https"}:
            return bool(source.hostname and not re.search(r"\s", source.netloc))
    except ValueError:
        return False
    return line.startswith("pdfs/") and unquote(source.path).lower().endswith(".pdf")


def local_reference_page(locator):
    # Prefer an explicit local mapping. Never substitute printed, source or context pages.
    return (re.search(r"\blocal\s+(?:(?:full-)?chapter\s+)?(?:pdf\s*)?pages?\s*(\d+)", locator, re.I)
            or re.match(r"\s*(?:(?:bibliography|standalone)\s+)?pdf\s*pages?\s*(\d+)", locator, re.I))


def check_joins(records, errors):
    works = records["My Works"]
    citing = records["Citing Works"]
    links = records["Citation Links"]
    evidence = records["Evidence"]
    for title, rows in (("My Works", works), ("Citing Works", citing)):
        seen = {}
        for key, record in rows.items():
            doi = normalize_doi(record["DOI"])
            if not doi:
                continue
            if doi in seen:
                errors.append(f"{title} repeats DOI {doi} in {seen[doi]} and {key}.")
            seen[doi] = key
    pairs = {}
    for key, link in links.items():
        citer, target = link["Citer_ID"], link["Cited_Work_ID"]
        pair = (citer, target)
        if citer not in citing or target not in works:
            errors.append(f"{key} refers to a missing citing or cited work ({citer}, {target}).")
        if pair in pairs:
            errors.append(f"{key} repeats the citation pair in {pairs[pair]}.")
        pairs[pair] = key
        if link["Verification"] not in TIERS:
            errors.append(f"{key} has an unrecognized verification tier.")
        support = evidence.get(link["Primary_Evidence_ID"])
        if not support or support["Link_ID"] != key:
            errors.append(f"{key} is missing primary evidence for this link.")
        elif support["Evidence_Tier"] != link["Verification"]:
            errors.append(f"{key} and its primary evidence have different verification tiers.")
        elif link["Verification"] in {"Publisher verified", "Institution verified"}:
            label = f"{key} primary evidence {link['Primary_Evidence_ID']}"
            if not any(direct_source(line.strip()) for line in support["Source_URL"].splitlines()):
                errors.append(f"{label} needs a web source or a local PDF.")
            if not support.get("Locator", "").strip():
                errors.append(f"{label} needs a reference locator.")
            if not valid_check_date(support.get("Checked_On", "")):
                errors.append(f"{label} needs a valid check date.")
    for key, support in evidence.items():
        if support["Link_ID"] not in links or not support["Source_URL"]:
            errors.append(f"{key} is missing a registered link or evidence source.")
    for key, row in records["Review Queue"].items():
        for field, targets in (("Proposed_Work_ID", works), ("Existing_Citer_ID", citing)):
            if row[field] and row[field] not in targets:
                errors.append(f"{key} refers to a missing {field} ({row[field]}).")
    for key in records["PDF Retrieval"]:
        if key not in citing:
            errors.append(f"PDF Retrieval refers to missing Citer_ID {key}.")


def check_counts(book, records, errors):
    works = records["My Works"]
    citing = records["Citing Works"]
    links = records["Citation Links"]
    queue = records["Review Queue"]
    tiers = Counter(link["Verification"] for link in links.values())
    per_work = Counter(link["Cited_Work_ID"] for link in links.values())
    tiers_verified = tiers["Publisher verified"] + tiers["Institution verified"]
    expected = {
        "Primary works": sum(r["Track_Group"] == "Primary" for r in works.values()),
        "Supplemental outputs": sum(r["Track_Group"] == "Supplemental" for r in works.values()),
        "Distinct citing works": len(citing),
        "Citation relationships": len(links),
        "Open candidates": sum(r["Status"] not in ("Resolved", "Excluded") for r in queue.values()),
        "Directly verified links": tiers_verified,
        "Awaiting direct verification": len(links) - tiers_verified,
        "Self-citations": sum(r["Author_Overlap"] == "Self-citation" for r in links.values()),
        **{tier: tiers[tier] for tier in TIERS},
    }
    uncached = []
    dashboard = book.grid(book.sheets["Dashboard"], errors)
    measures = {
        value: dashboard.get((row, col + 1), ("", False))
        for (row, col), (value, _) in dashboard.items()
        if value in expected and col in (2, 5)
    }
    for label, count in expected.items():
        cached, formula = measures.get(label, ("", False))
        if not formula:
            errors.append(f"Dashboard measure {label} is missing its formula.")
        elif not cached:
            uncached.append(f"Dashboard {label}")
        elif float(cached) != count:
            errors.append(f"Dashboard {label} shows {cached}. The tables give {count}.")
    for key, work in works.items():
        cached = work["Citation_Links"]
        if not cached:
            uncached.append(key)
        elif float(cached) != per_work[key]:
            errors.append(f"{key} shows {cached} citation links. The links table gives {per_work[key]}.")
    return expected, uncached



LOCAL_STATUSES = {
    "Downloaded - verified PDF",
    "Preview only",
    "Citation screenshot",
    "PDF excerpt",
}
PDF_KINDS = {"full_text", "preview", "screenshot", "issue", "excerpt"}
PDF_STATUS_BY_KIND = {
    "full_text": (4, "Downloaded - verified PDF"),
    "issue": (4, "Downloaded - verified PDF"),
    "excerpt": (3, "PDF excerpt"),
    "preview": (2, "Preview only"),
    "screenshot": (1, "Citation screenshot"),
}
PDF_NAME = re.compile(r"(?:[12][0-9]{3}|Undated) - [^/]+ - [^/]+\.pdf", re.IGNORECASE)
PDF_PAGE_NUMBER = re.compile(r"[1-9][0-9]*")


def local_pdf_sources(records):
    for evidence_id, support in records["Evidence"].items():
        for line in support["Source_URL"].splitlines():
            if line.strip().startswith("pdfs/"):
                yield evidence_id, support, line.strip()


def check_pdf_files(root, records, errors, dashboard=None):
    """Reconcile the portable PDF catalogue with disk and the workbook."""
    manifest_path = root / "catalog" / "pdf_files.json"
    if not manifest_path.exists():
        errors.append("The library is missing catalog/pdf_files.json.")
        return None
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("version") != 1:
        raise ValueError("The PDF catalogue has an unsupported version.")
    groups = manifest["groups"]
    entries = manifest["files"]
    if not isinstance(groups, dict) or not isinstance(entries, list):
        raise ValueError("The PDF catalogue needs a groups object and a files list.")
    works = records["My Works"]
    citing = records["Citing Works"]
    links = records["Citation Links"]
    reverse_groups = {}
    for work_id, folder in groups.items():
        if work_id not in works:
            errors.append(f"PDF group {work_id} refers to a missing owned work.")
        if not isinstance(folder, str) or "/" in folder or folder in ("", ".", ".."):
            errors.append(f"PDF group {work_id} has an invalid folder name.")
            continue
        if folder in reverse_groups:
            errors.append(f"PDF folder {folder} is assigned to two owned works.")
        if folder != unicodedata.normalize("NFC", folder.lower()):
            errors.append(f"PDF group {work_id} needs a lowercase folder name.")
        reverse_groups[folder] = work_id
    targets = {}
    for link in links.values():
        targets.setdefault(link["Citer_ID"], set()).add(link["Cited_Work_ID"])
    listed_paths = set()
    file_entries = {}
    verified_paths = set()
    hashes = set()
    by_citer = {}
    kinds_by_citer = {}
    root_resolved = root.resolve()
    for number, entry in enumerate(entries, 1):
        label = f"PDF catalogue entry {number}"
        citer_id = entry.get("citer_id")
        kind = entry.get("kind")
        digest = entry.get("sha256")
        paths = entry.get("paths")
        if kind not in PDF_KINDS:
            errors.append(f"{label} has an unrecognized file kind.")
        elif citer_id in citing:
            kinds_by_citer.setdefault(citer_id, set()).add(kind)
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            errors.append(f"{label} has an invalid SHA-256 hash.")
        if digest in hashes:
            errors.append(f"{label} repeats a content hash. List its copies in one entry.")
        hashes.add(digest)
        if citer_id is not None and citer_id not in citing:
            errors.append(f"{label} refers to missing Citer_ID {citer_id}.")
        if not isinstance(paths, list) or not paths:
            errors.append(f"{label} has no relative file paths.")
            continue
        filed_targets = set()
        for relative in paths:
            if not isinstance(relative, str):
                errors.append(f"{label} contains a file path that is not text.")
                continue
            path = PurePosixPath(relative)
            if path.is_absolute() or ".." in path.parts or "\\" in relative:
                errors.append(f"{label} has an unsafe path ({relative}).")
                continue
            if path.as_posix() != relative or not path.parts or path.parts[0] != "pdfs":
                errors.append(f"{label} needs a normalized path under pdfs/ ({relative}).")
                continue
            if relative in listed_paths:
                errors.append(f"The PDF catalogue repeats the path {relative}.")
            listed_paths.add(relative)
            file_entries[relative] = entry
            actual = root / path
            if not actual.resolve().is_relative_to(root_resolved):
                errors.append(f"The PDF path leaves the database folder ({relative}).")
                continue
            if not actual.is_file():
                errors.append(f"PDF file is missing ({relative}).")
            elif hashlib.sha256(actual.read_bytes()).hexdigest() != digest:
                errors.append(f"The PDF content differs from its catalogue hash ({relative}).")
            else:
                verified_paths.add(relative)
            if not PDF_NAME.fullmatch(path.name):
                errors.append(f"PDF filename needs year - author surname - title.pdf ({relative}).")
            if path.name != unicodedata.normalize("NFC", path.name.lower()):
                errors.append(f"PDF filename needs lowercase letters ({relative}).")
            if len(path.parts) != 4:
                errors.append(f"PDF path needs a work folder and publication-year folder ({relative}).")
                continue
            folder, year_folder = path.parts[1:3]
            if citer_id is None:
                if folder != "review":
                    errors.append(f"An unidentified PDF belongs under pdfs/review/ ({relative}).")
                continue
            work_id = reverse_groups.get(folder)
            if work_id not in targets.get(citer_id, set()):
                errors.append(f"{citer_id} is filed under an unsupported cited work ({relative}).")
            elif work_id:
                filed_targets.add(work_id)
            year = citing.get(citer_id, {}).get("Year", "")
            expected_year = str(year).strip()
            if expected_year and expected_year != year_folder:
                errors.append(f"{citer_id} year folder differs from the workbook year ({relative}).")
            if expected_year and not path.name.startswith(expected_year + " - "):
                errors.append(f"{citer_id} filename year differs from the workbook year ({relative}).")
            by_citer.setdefault(citer_id, set()).add(relative)
        if citer_id in citing and filed_targets != targets.get(citer_id, set()):
            missing = sorted(targets.get(citer_id, set()) - filed_targets)
            if missing:
                errors.append(f"{citer_id} PDF is missing from cited-work folders {', '.join(missing)}.")
    actual_paths = {
        p.relative_to(root).as_posix()
        for p in (root / "pdfs").rglob("*")
        if p.is_file() and p.suffix.casefold() == ".pdf"
    }
    for unlisted in sorted(actual_paths - listed_paths):
        errors.append(f"PDF is absent from the catalogue ({unlisted}).")
    page_counts = {}
    for evidence_id, support, url in local_pdf_sources(records):
        source = urlsplit(url)
        relative = unquote(source.path)
        entry = file_entries.get(relative)
        if entry is None:
            errors.append(f"{evidence_id} refers to a local PDF absent from the catalogue ({relative}).")
            continue
        link = links.get(support["Link_ID"])
        if link is None:
            continue
        if entry.get("citer_id") != link["Citer_ID"]:
            errors.append(f"{evidence_id} local PDF belongs to a different citing work ({relative}).")
        parts = PurePosixPath(relative).parts
        group = reverse_groups.get(parts[1]) if len(parts) == 4 else None
        if group != link["Cited_Work_ID"]:
            errors.append(f"{evidence_id} local PDF is filed under a different cited work ({relative}).")
        if relative not in verified_paths:
            continue
        page_targets = parse_qs(source.fragment, keep_blank_values=True).get("page", [])
        if len(page_targets) != 1 or not PDF_PAGE_NUMBER.fullmatch(page_targets[0]):
            errors.append(f"{evidence_id} local PDF evidence needs a positive #page= target.")
            continue
        page = int(page_targets[0])
        locator = local_reference_page(support.get("Locator", ""))
        if locator and int(locator[1]) != page:
            errors.append(f"{evidence_id} evidence page target {page} differs from its locator ({support['Locator']}).")
        digest = entry["sha256"]
        if digest not in page_counts:
            try:
                with (root / relative).open("rb") as stream:
                    page_counts[digest] = len(PdfReader(stream).pages)
            except (OSError, PdfReadError, ValueError):
                page_counts[digest] = None
        count = page_counts[digest]
        if count is None:
            errors.append(f"{evidence_id} PDF page target cannot be checked because the file is unreadable ({relative}).")
        elif page > count:
            errors.append(f"{evidence_id} points to PDF page {page}, but the file has {count} pages ({relative}).")
    for citer_id, row in records["PDF Retrieval"].items():
        field = row.get("Local file / planned filename", row.get("Suggested filename", ""))
        recorded = {line.strip() for line in field.splitlines() if line.strip()}
        available = by_citer.get(citer_id, set())
        if available:
            if recorded != available:
                errors.append(f"PDF Retrieval paths differ from the catalogue for {citer_id}.")
            kinds = kinds_by_citer.get(citer_id, set())
            expected_status = max(PDF_STATUS_BY_KIND[kind] for kind in kinds)[1] if kinds else None
            if expected_status and row["Download status"] != expected_status:
                errors.append(
                    f"PDF Retrieval status for {citer_id} must be {expected_status} "
                    f"for its catalogued file types."
                )
        elif row["Download status"] in LOCAL_STATUSES:
            errors.append(f"PDF Retrieval claims a local file without a catalogue entry for {citer_id}.")
    for citer_id in by_citer:
        if citer_id not in records["PDF Retrieval"]:
            errors.append(f"PDF Retrieval is missing the locally held work {citer_id}.")
    if any("Local file / planned filename" in row for row in records["PDF Retrieval"].values()):
        missing = set(citing) - set(records["PDF Retrieval"])
        extra = set(records["PDF Retrieval"]) - set(citing)
        if missing or extra:
            errors.append(
                "PDF Retrieval must cover every citing work. "
                f"Missing IDs {', '.join(sorted(missing)) or 'none'}. "
                f"Unexpected IDs {', '.join(sorted(extra)) or 'none'}."
            )
    if dashboard is not None:
        expected = {
            "Local citing works": len(by_citer),
            "Full texts available": len({
                entry["citer_id"] for entry in entries
                if entry.get("kind") == "full_text" and entry.get("citer_id") in citing
            }),
        }
        for (row, col), (label, _) in dashboard.items():
            if label not in expected:
                continue
            cached, formula = dashboard.get((row, col + 1), ("", False))
            if not formula:
                errors.append(f"Dashboard measure {label} is missing its formula.")
            elif cached and float(cached) != expected[label]:
                errors.append(
                    f"Dashboard {label} shows {cached}. The PDF catalogue gives {expected[label]}."
                )
    return len(entries), len(listed_paths)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", nargs="?", type=Path)
    parser.add_argument(
        "--root", type=Path,
        help="Database folder for checking a staged workbook. Defaults to the workbook folder.",
    )
    args = parser.parse_args()
    default_root = Path(__file__).resolve().parent.parent
    workbook = args.workbook or (args.root or default_root) / "citation_tracker.xlsx"
    root = args.root or workbook.resolve().parent
    file_counts = None
    errors = []
    try:
        root = external_library(root)
        external_library(workbook.resolve().parent)
        with ZipFile(workbook) as archive:
            book = Workbook(archive)
            records = {name: book.records(name, errors) for name in TABLES}
            check_joins(records, errors)
            counts, uncached = check_counts(book, records, errors)
            dashboard = book.grid(book.sheets["Dashboard"], errors)
        file_counts = check_pdf_files(root, records, errors, dashboard)
    except (BadZipFile, ET.ParseError, OSError, KeyError, ValueError, IndexError, TypeError, AttributeError) as error:
        errors.append(f"Could not validate {workbook.name}. {error}")
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print(
        f"Integrity checks passed for {workbook.name}. "
        f"{counts['Distinct citing works']} citing works, "
        f"{counts['Citation relationships']} citation links, "
        f"{counts['Directly verified links']} directly verified links, "
        f"{counts['Open candidates']} open candidates."
    )
    if file_counts is not None:
        print(f"PDF catalogue checked. {file_counts[0]} distinct files and {file_counts[1]} filed paths.")
    if uncached:
        print("Counts were checked directly against the tables. Open the workbook in a spreadsheet app to recalculate its dashboard.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
