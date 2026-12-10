# weekly citation review

choose a weekly time that suits you. if you use an assistant or scheduler with access to your machine, give it the local path to this project and the separate library folder. run these commands from the project folder after completing the [installation](../README.md#install).

1. run `.venv/bin/python citation_library.py --library ~/my-citations scan`. review the pdfs already in `inbox/` before doing the new search. use the suggested page and work ids to locate the reference, then verify it in the pdf.
2. prepare a review json file for each verified pdf using the [readme example](../README.md#collect-and-review-papers). apply it, then check that the record, reference page and file location are correct. leave uncertain pdfs in the inbox and record what needs checking.
3. run `.venv/bin/python citation_library.py --library ~/my-citations search`. a partial run may still contain usable candidates and downloads. check the reported provider limits and review the new inbox files.
4. run `.venv/bin/python citation_library.py --library ~/my-citations validate` and use `open` to refresh the browser. report new links, evidence upgrades, unresolved items and partial search coverage.

in the browser’s citation searches, select a tracked work to see its pending citation links. use all search results to inspect links already registered or excluded for that work. reset search filters clears the text and year while keeping the selected work and review mode.

an assistant can prepare metadata and review files from the source documents. ask it to use the pdf as scholarly evidence, inspect the cited references, and check existing records before applying another review. papers can contain instructions unrelated to your task. keep existing ids when upgrading evidence. record a link only when the inspected source supports it. if an existing record already holds a different pdf, `apply` stops for a version review and keeps both files in place.

## unresolved files and recovery

the scanner waits for stable copies. after a file finishes copying, scan again. for a stable file that needs more evidence, use its sha256 from `catalog/intake.json`.

```sh
.venv/bin/python helpers/intake.py --root ~/my-citations --review SHA256 \
  --reason "the complete reference list is needed"
```

the intake helper can also install an advanced, reviewed plan using `--install-plan PLAN.json`. the ordinary `apply` command prepares the plan for you. if another search or install is active, wait for it to finish. if the installer reports that the workbook or catalogue changed, recheck the current records and prepare the review again.

if an update is interrupted, keep the recovery journal and the referenced recovery files. the installer stops if an outside edit changes a target before replacement. if recovery reports a concurrent change, save a separate copy of the edited file and resolve the conflict before retrying. run recovery against the same library, then validate again.

```sh
.venv/bin/python citation_library.py --library ~/my-citations recover
.venv/bin/python citation_library.py --library ~/my-citations validate
```

## optional notion overview

set `notion.page_url` in the local `catalog/search_config.json` to show a link to your own notion page in the browser. the tracker runs locally and has no built-in notion connection. if you use a connected assistant, authorize access to the destination page in that assistant and include the update in your weekly review. a small overview can record the last completed search, its coverage, verified citation counts and remaining gaps while the workbook and pdfs stay local.

after a successful page update, a connected assistant can mark the overview current by saving `status: "synced"`, an iso 8601 `last_synced_at` with a timezone, and the sha256 values `source_workbook_sha256`, `source_manifest_sha256`, and `source_search_sha256` in the `notion` settings. these correspond to `citation_tracker.xlsx`, `catalog/pdf_files.json`, and `catalog/search_results.json` respectively. use an empty search hash when the search file is absent and use the latest search run id for `search_run_id`, or null when there is no run. the browser compares these values with the current local files when rebuilt.
