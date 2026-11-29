"""Prepare a separate library with a fictional PDF and a matching review."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject


CLI = Path(__file__).resolve().parents[1] / "citation_library.py"
TARGET_TITLE = "a fictional study of tree shade and walking"
CITING_TITLE = "a fictional follow-up on shade and walking"
CITING_AUTHOR = "Casey Sample"
PDF_PATH = "inbox/fictional follow-up.pdf"


def add_pdf_page(writer, heading, lines):
    """Use a standard PDF font and extractable text for the demo pages."""
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
    })

    def literal(text):
        return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    commands = [
        "BT /F1 11 Tf 54 730 Td (fictional citation library example) Tj ET",
        f"BT /F1 18 Tf 54 688 Td ({literal(heading)}) Tj ET",
        "BT /F1 12 Tf 18 TL 54 652 Td",
    ]
    commands.extend(f"({literal(line)}) Tj T*" for line in lines)
    commands.append("ET")
    stream = DecodedStreamObject()
    stream.set_data("\n".join(commands).encode("ascii"))
    page.replace_contents(stream)


def write_sample(root):
    writer = PdfWriter()
    writer.add_metadata({"/Title": CITING_TITLE, "/Author": CITING_AUTHOR})
    add_pdf_page(writer, CITING_TITLE, [
        f"{CITING_AUTHOR}, 2026",
        "This fictional paper was created for the citation library tutorial.",
        "It refers to a fictional work by Taylor Example (2025).",
        "The bibliography is on the second PDF page.",
    ])
    add_pdf_page(writer, "references", [
        f"Example, T. (2025). {TARGET_TITLE}.",
    ])
    pdf = root / PDF_PATH
    with pdf.open("xb") as stream:
        writer.write(stream)
    # The generated PDF is complete. Let the usual inbox scan see it immediately.
    settled = time.time() - 60
    os.utime(pdf, (settled, settled))
    review = {
        "pdf": PDF_PATH,
        "title": CITING_TITLE,
        "authors": CITING_AUTHOR,
        "year": 2026,
        "surname": "Sample",
        "kind": "full_text",
        "verification": "Publisher verified",
        "links": [{"work_id": "W0001", "page": 2, "notes": "fictional demo reference"}],
    }
    with (root / "review.json").open("x", encoding="utf-8") as stream:
        json.dump(review, stream, indent=2)
        stream.write("\n")
    print(f"sample PDF with a reference on page 2: {pdf}")
    print(f"matching review: {root / 'review.json'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("library", type=Path, help="a new directory outside the checkout")
    root = parser.parse_args().library.expanduser().resolve()
    command = [sys.executable, "-B", str(CLI)]
    try:
        subprocess.run([*command, "init", str(root)], check=True)
        subprocess.run([
            *command, "--library", str(root), "add-work", "--title", TARGET_TITLE,
            "--year", "2025", "--authors", "Taylor Example",
        ], check=True)
    except subprocess.CalledProcessError as error:
        return error.returncode
    write_sample(root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
