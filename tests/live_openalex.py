"""Check live OpenAlex discovery and a PDF download for the public f3dasm paper."""

from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from pypdf import PdfReader
from pypdf.errors import PdfReadError


ROOT = Path(__file__).resolve().parents[1]


class CheckFailure(RuntimeError):
    def __init__(self, stage, message):
        super().__init__(message)
        self.stage = stage


def run(*args, env, check=True):
    return subprocess.run(
        [sys.executable, "-B", *map(str, args)], cwd=ROOT, env=env,
        check=check, timeout=150,
    )


def check(library):
    env = {**os.environ, "OPENALEX_API_KEY": "", "UNPAYWALL_EMAIL": ""}
    cli = ("citation_library.py", "--library", library)
    run(*cli, "init", library, env=env)
    run(
        *cli, "add-work", "--title",
        "f3dasm: Framework for Data-Driven Design and Analysis of Structures and Materials",
        "--year", "2024", "--authors", "M. P. van der Schelling; B. P. Ferreira; M. A. Bessa",
        "--doi", "10.21105/joss.06912", "--folder", "f3dasm", env=env,
    )
    harvest = run(
        "helpers/harvest.py", "--root", library, "--sources", "openalex",
        "--work-id", "W0001", "--max-pdfs", 1, "--max-pdf-candidates", 8,
        "--timeout", 20, "--run-seconds", 100, env=env, check=False,
    )
    verify(library, harvest.returncode)

def verify(library, harvest_status):
    report = library / "catalog/search_results.json"
    if not report.is_file():
        raise RuntimeError("the collector did not write a search report")
    results = json.loads(report.read_text(encoding="utf-8"))
    coverage = next((row for row in results["coverage"]
                     if row["provider"] == "openalex" and row["work_id"] == "W0001"), None)
    if coverage is None:
        raise RuntimeError("the search report has no openalex coverage for f3dasm")
    if coverage["status"] != "complete":
        detail = coverage["message"] or coverage["status"]
        raise CheckFailure("search", f"openalex search did not complete ({detail})")
    if coverage["count"] == 0:
        raise CheckFailure("search", "openalex returned no incoming citations for f3dasm")
    if harvest_status:
        raise CheckFailure("pdf", "the collector stopped after a successful search. see the collector log")
    verify_pdf(library, results)


def verify_pdf(library, results):
    summary = results["latest_run"]["summary"]
    if summary["pdfs_downloaded"] != 1:
        errors = {
            receipt["message"] for candidate in results["candidates"]
            for receipt in candidate["pdf_receipts"] if receipt["message"]
        }
        detail = ", ".join(sorted(errors)) or "no usable open pdf links"
        raise CheckFailure("pdf", f"open pdf download failed ({detail})")

    matches = [
        (candidate, receipt)
        for candidate in results["candidates"]
        if candidate["work_ids"] == ["W0001"] and "openalex" in candidate["sources"]
        for receipt in candidate["pdf_receipts"]
        if receipt["status"] == "downloaded" and receipt["path"] == candidate["pdf_path"]
    ]
    if len(matches) != 1:
        raise CheckFailure("pdf", "expected one download receipt for an openalex citation to f3dasm")

    candidate, receipt = matches[0]
    pdf = (library / receipt["path"]).resolve()
    if pdf.parent != library / "inbox/automatic" or pdf.suffix != ".pdf":
        raise CheckFailure("pdf", "the downloaded pdf is outside the automatic inbox")
    try:
        content = pdf.read_bytes()
    except OSError as error:
        raise CheckFailure("pdf", "the downloaded pdf could not be read") from error
    if sha256(content).hexdigest() != receipt["sha256"]:
        raise CheckFailure("pdf", "the downloaded pdf does not match its receipt")
    try:
        pages = len(PdfReader(BytesIO(content)).pages)
    except (PdfReadError, OSError, ValueError) as error:
        raise CheckFailure("pdf", "the downloaded pdf could not be opened") from error
    if pages < 1:
        raise CheckFailure("pdf", "the downloaded pdf has no readable pages")

    source = urlsplit(receipt["final_url"]).hostname
    print(
        f"verified {pages}-page open pdf from {source} for {candidate['doi'] or candidate['id']}. "
        f"openalex returned {summary['source_observations']} incoming citations for f3dasm"
    )


def main():
    try:
        with TemporaryDirectory(prefix="citation-live-openalex-") as folder:
            check(Path(folder).resolve() / "public library")
    except CheckFailure as error:
        if output := os.environ.get("GITHUB_OUTPUT"):
            with Path(output).open("a", encoding="utf-8") as stream:
                print(f"failure_stage={error.stage}", file=stream)
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
