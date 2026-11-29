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


ROOT = Path(__file__).resolve().parents[1]


def run(*args, env):
    subprocess.run(
        [sys.executable, "-B", *map(str, args)], cwd=ROOT, env=env,
        check=True, timeout=150,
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
    run(
        "helpers/harvest.py", "--root", library, "--sources", "openalex",
        "--work-id", "W0001", "--max-pdfs", 1, "--max-pdf-candidates", 8,
        "--timeout", 20, "--run-seconds", 100, env=env,
    )

    results = json.loads((library / "catalog/search_results.json").read_text(encoding="utf-8"))
    summary = results["latest_run"]["summary"]
    if summary["source_observations"] == 0:
        raise RuntimeError("openalex returned no incoming citations for f3dasm")
    if summary["pdfs_downloaded"] != 1:
        errors = {
            receipt["message"] for candidate in results["candidates"]
            for receipt in candidate["pdf_receipts"] if receipt["message"]
        }
        detail = ", ".join(sorted(errors)) or "no usable open pdf links"
        raise RuntimeError(f"open pdf download failed: {detail}")

    matches = [
        (candidate, receipt)
        for candidate in results["candidates"]
        if candidate["work_ids"] == ["W0001"] and "openalex" in candidate["sources"]
        for receipt in candidate["pdf_receipts"]
        if receipt["status"] == "downloaded" and receipt["path"] == candidate["pdf_path"]
    ]
    if len(matches) != 1:
        raise RuntimeError("expected one download receipt for an openalex citation to f3dasm")

    candidate, receipt = matches[0]
    pdf = (library / receipt["path"]).resolve()
    if pdf.parent != library / "inbox/automatic" or pdf.suffix != ".pdf":
        raise RuntimeError("the downloaded pdf is outside the automatic inbox")
    content = pdf.read_bytes()
    if sha256(content).hexdigest() != receipt["sha256"]:
        raise RuntimeError("the downloaded pdf does not match its receipt")
    pages = len(PdfReader(BytesIO(content)).pages)
    if pages < 1:
        raise RuntimeError("the downloaded pdf has no readable pages")

    source = urlsplit(receipt["final_url"]).hostname
    print(
        f"verified {pages}-page open pdf from {source} for {candidate['doi'] or candidate['id']}. "
        f"openalex returned {summary['source_observations']} incoming citations for f3dasm"
    )


if __name__ == "__main__":
    with TemporaryDirectory(prefix="citation-live-openalex-") as folder:
        check(Path(folder).resolve() / "public library")
