# citedwhere

find papers that cite your work, verify references on the page, and organize pdfs in a local library.

**[download citedwhere v1.0 for mac](https://github.com/mehmet-bicakci/citedwhere/releases/download/v1.0/citedwhere-v1.0-macos-arm64.zip)** · apple silicon · macos 14 or later

unzip the download and move `citedwhere.app` to applications. the app includes python. macos may block first launch because the app is ad hoc signed and lacks apple notarization.

## get started

- **try the demo** to review a sample reference on pdf page 2. choose **apply review**, select `review.json`, then choose **scan and browse**.
- **new library** creates a folder for your workbook, inbox and papers. **open library** connects to an existing folder.
- **search for citations** checks openalex, semantic scholar and opencitations. review each candidate before [filing the paper](#collect-and-review-papers).

## install

for a source installation on macos or linux, use git and python 3.11 or later.

```sh
git clone https://github.com/mehmet-bicakci/citedwhere.git
cd citedwhere
python3 --version
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

## try your first citation

start with an offline demo. the setup script creates a temporary library outside the checkout, tracks one fictional article, and puts a two-page citing pdf and its matching review file in that library. this walkthrough uses no provider accounts or api keys.

```sh
demo_dir="$(mktemp -d)/citation-demo"
.venv/bin/python examples/prepare_demo.py "$demo_dir"
.venv/bin/python citedwhere.py --library "$demo_dir" scan
```

the scan should show one ready pdf. open the pdf from the demo's `inbox/` folder and check the reference on pdf page 2. the supplied `review.json` points to that page and to the tracked work, `W0001`. then file it and validate the library:

```sh
.venv/bin/python citedwhere.py --library "$demo_dir" apply "$demo_dir/review.json"
.venv/bin/python citedwhere.py --library "$demo_dir" validate
.venv/bin/python citedwhere.py --library "$demo_dir" open
```

validation should report **1 citing work, 1 citation link, and 1 directly verified link**. the inbox is now empty and the pdf is filed under the tracked work and year. in the browser, find the citing article and open its evidence to see the page link. if no browser opens, open `Library.html` directly from the demo folder printed by the setup script.

## start your own library

choose a new folder outside the checkout. use your publication details and add `--doi "10.…"` when you know the doi. the command prints the work id, which you’ll use when reviewing a citation.

```sh
.venv/bin/python citedwhere.py init ~/my-citations
.venv/bin/python citedwhere.py --library ~/my-citations add-work \
  --title "your publication title" --year 2025 --authors "Your Name; Coauthor Name"
.venv/bin/python citedwhere.py --library ~/my-citations open
```

## collect and review papers

1. put a citing pdf in your library's `inbox/` folder or use a [database search](#search-access-and-imports).
2. run the inbox scan. the scanner gives newly copied files time to finish. if it reports a waiting file, wait about 15 seconds and scan again. open the browser's inbox view for suggested work ids and pdf pages.
3. check the citing paper's title, authors, year, version, and actual reference. save a review file as `~/my-citations/review.json` and apply it. keep unresolved files in the inbox until you have enough evidence.

```sh
.venv/bin/python citedwhere.py --library ~/my-citations scan
.venv/bin/python citedwhere.py --library ~/my-citations apply ~/my-citations/review.json
.venv/bin/python citedwhere.py --library ~/my-citations validate
```

use this example as a template. set `pdf` to the path relative to your library folder, including `inbox/`. change the other fields to match what you inspected. count pdf pages from 1.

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

applying a review files the pdf under each cited work and publication year, updates the workbook and catalogue, and records the reference page. the installer checks the resulting library before removing the inbox original. when the citation is already verified, a distinct local reference or corrected page can refresh its evidence without adding a citation link. weaker evidence does not replace stronger proof, and applying identical evidence again does not duplicate it.

## search access and imports

configure providers in your library's `catalog/search_config.json`. coverage depends on provider access and rate limits. partial and blocked searches are recorded alongside the results already collected.

```sh
.venv/bin/python citedwhere.py --library ~/my-citations search
```

| provider | environment variable |
| --- | --- |
| openalex | `OPENALEX_API_KEY` |
| semantic scholar | `SEMANTIC_SCHOLAR_API_KEY` |
| opencitations | `OPENCITATIONS_TOKEN` |
| unpaywall, optional open pdf lookup | `UNPAYWALL_EMAIL`, or `unpaywall_email` in local settings |

openalex and semantic scholar can supply open pdf links. opencitations supplies citation relationships, and optional unpaywall access can look up open pdfs for doi-only results. the collector checks each file before saving it to `inbox/automatic/`. review the paper and its references before adding it as a verified citation.

### compare saved searches with registered citations

in **automatic searches**, expand **discovery gaps**. each registered pair of citing source and tracked work counts once across saved searches. imported lists and unresolved candidates do not count as provider matches. use **provider history** to check a single database. select a work in the sidebar to narrow the comparison.

**gaps on completed works** shows known links absent from the selected history even though a provider finished a query for the target in the latest search. a completed query can return zero results. **check identity** flags works that need a title, byline or version check. expand a work and then a link to inspect its evidence without changing the review queue. an empty queue can coexist with gaps.

the comparison uses saved results only. a later file import preserves the last provider search. if the workbook has changed, reconcile saved results before relying on the comparison.

### try a live search with a public example

track the published [f3dasm paper](https://joss.theoj.org/papers/10.21105/joss.06912) in a separate temporary library. this search sends only the public example to the configured providers and starts with one pdf download allowed.

```sh
live_dir="$(mktemp -d)/citation-live-demo"
.venv/bin/python citedwhere.py init "$live_dir"
.venv/bin/python citedwhere.py --library "$live_dir" add-work \
  --title "f3dasm: Framework for Data-Driven Design and Analysis of Structures and Materials" \
  --year 2024 --authors "M. P. van der Schelling; B. P. Ferreira; M. A. Bessa" \
  --doi 10.21105/joss.06912
.venv/bin/python helpers/harvest.py --root "$live_dir" --work-id W0001 --max-pdfs 1
.venv/bin/python citedwhere.py --library "$live_dir" open
```

look for provider coverage and the download status in the browser's automatic searches view. live results vary with provider access and repository availability. an exit code of 1 means some providers were unavailable or only partly searched. successful results and downloads are still saved. `--max-pdfs` limits new pdfs saved. `--max-pdf-candidates` limits how many candidates can be checked, so one unavailable link does not use up the download allowance.

### import citation exports

for a search with no pdf downloads or an import of a citing export for a particular tracked work, use the collector directly.

```sh
.venv/bin/python helpers/harvest.py --root ~/my-citations --no-download
.venv/bin/python helpers/harvest.py --root ~/my-citations \
  --import-file citations.ris --import-source "citation export" --work-id W0001
```

use the collector's `--status` to see the latest run and `--help` for other options. the main command's `reconcile` matches already collected candidates against updated records and refreshes the browser view.

## weekly maintenance

keep the library folder outside this checkout so your workbook, papers, source exports, and settings stay out of git. the workbook is the master copy and the browser is a generated view. the [weekly review guide](docs/weekly-review.md) covers assistant scheduling, unresolved pdfs, recovery, and an optional notion overview.

<details>
<summary>build and test the app</summary>

to build from source on an apple silicon mac with the xcode command line tools, use the virtual environment from the [source installation](#install). activate it with `source .venv/bin/activate`, install `python -m pip install pyinstaller==6.22.3`, and run `bash mac/build.sh ../citation-build` followed by `python mac/smoke.py "../citation-build/citedwhere.app"`.

see the [maintainer guide](docs/maintainers.md) for contribution guidelines.

to run the offline search and intake tests:

```sh
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -B -m unittest discover -s helpers -p 'test_*.py'
.venv/bin/python -m playwright install --only-shell chromium
.venv/bin/python -B -m unittest discover -s tests -p 'test_*.py'
```

## linux workflow check

github actions runs the offline suite and a full workflow check on ubuntu with python 3.11 and 3.12 for pull requests and pushes to `main`. both versions run the fictional first-citation demo and check its page 2 evidence link. the browser workflow uses public bibliographic samples from materials engineering, health sciences, and psycholinguistics. it serves fixed openalex responses and generated pdfs, so the check runs without provider accounts or live searches.

it checks that the collector downloads each pdf, the review files it under the right work and year, and the workbook and chromium point to the exact evidence page. a repeat search must skip the filed pdfs and preserve the existing records. the [workflow file](.github/workflows/linux-workflow.yml) contains the commands for running the same check locally.

## weekly live openalex check

a separate [github actions workflow](.github/workflows/weekly-openalex.yml) runs on mondays at 08:37 berlin time, on manual request, and when its own files change on `main`. it searches openalex for citations to the public f3dasm paper, downloads one available open pdf, and checks its receipt and readability. it uses a fresh temporary library without api keys or private data. a failed run can indicate a provider or repository outage. github can [disable scheduled runs](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule) after 60 days of inactivity in a public repository.

failed runs on `main` open an issue assigned to the repository owner or post a mention on the existing alert issue. the issue names the failing stage and links to the run. it distinguishes openalex search, pdf download or validation, and workflow setup or execution. close the alert issue once it is resolved.

to run the same live check locally after installing the library's dependencies:

```sh
.venv/bin/python -B tests/live_openalex.py
```

</details>
