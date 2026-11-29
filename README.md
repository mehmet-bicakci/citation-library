# citation library

collect papers that cite your work, verify each reference, and keep the pdfs and citation records in one local library. the browser view opens from a file on your computer. each new library starts empty.

the collector checks openalex, semantic scholar, and opencitations. it keeps search results separate from verified citations and can download available open pdfs into the inbox. you can also drop in a pdf or import a citation export.

## get started

from the project folder on macos or linux, with python 3.11 or newer:

```sh
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
python3 citation_library.py init ~/my-citations
```

add a publication you want to track. this example uses a fictional title. substitute your own details and supply `--doi` when you know it.

```sh
python3 citation_library.py --library ~/my-citations add-work \
  --title "a sample research article" --year 2025 --authors "Jane Smith; Alex Chen"
python3 citation_library.py --library ~/my-citations open
```

`open` rebuilds `Library.html` from your files and opens it in your browser. the command that adds a work prints the id to use when reviewing citations to that work.

## collect and review papers

1. run the search or put a pdf you already have in your library's `inbox/` folder.
2. run the inbox scan. suggested matches help you find the right page and work to check.
3. read the actual reference and check the citing paper's title, author list, publication year, and version. prepare a review file and apply it. keep unresolved files in the inbox until you have enough evidence.

```sh
python3 citation_library.py --library ~/my-citations search
python3 citation_library.py --library ~/my-citations scan
python3 citation_library.py --library ~/my-citations apply review.json
python3 citation_library.py --library ~/my-citations validate
```

here is a fictional review file for an inbox pdf that cites your first work. change every field to reflect what you inspected. the page is the pdf page number starting at 1.

```json
{
  "pdf": "inbox/sample citing article.pdf",
  "title": "a sample citing article",
  "authors": "Alex Chen; Sam Lee",
  "year": 2026,
  "surname": "chen",
  "kind": "full_text",
  "verification": "Publisher verified",
  "links": [
    {"work_id": "W0001", "page": 3, "notes": "reference list on pdf page 3"}
  ]
}
```

optional fields include `doi`, `source_url`, and `venue`, and each link can include `notes` and `overlap`. use `kind: "excerpt"` when you have only part of the publication and choose the verification grade the evidence supports. available grades are `Publisher verified`, `Institution verified`, and `Excerpt only`. add a link for each work you verified in that pdf.

applying a review files the pdf under each cited work and publication year, updates the workbook and catalogue, and records the reference page. the installer checks the resulting library before removing the inbox original.

## search access and imports

configure providers in your library's `catalog/search_config.json`. coverage depends on provider access and rate limits. partial and blocked searches are recorded alongside the results already collected.

| provider | environment variable |
| --- | --- |
| openalex | `OPENALEX_API_KEY` |
| semantic scholar | `SEMANTIC_SCHOLAR_API_KEY` |
| opencitations | `OPENCITATIONS_TOKEN` |
| unpaywall, optional open pdf lookup | `UNPAYWALL_EMAIL`, or `unpaywall_email` in local settings |

for a search with no pdf downloads or an import of a citing export for a particular tracked work, use the collector directly.

```sh
python3 helpers/harvest.py --root ~/my-citations --no-download
python3 helpers/harvest.py --root ~/my-citations \
  --import-file citations.ris --import-source "citation export" --work-id W0001
```

use the collector's `--status` to see the latest run and `--help` for other options. the main command's `reconcile` matches already collected candidates against updated records and refreshes the browser view.

## weekly maintenance

keep the library folder outside this checkout so your workbook, papers, source exports, and settings stay out of git. the workbook is the master copy and the browser is a generated view. the [weekly review guide](docs/weekly-review.md) covers assistant scheduling, unresolved pdfs, recovery, and an optional notion overview.

to run the offline search and intake tests:

```sh
python3 -m pip install -r requirements-dev.txt
python3 -B -m unittest discover -s helpers -p 'test_*.py'
```
