# citedwhere development

this checkout contains reusable software, documentation and tests. user libraries are separate data folders outside the checkout. this is not a maintainer's active personal citation collection.

## on-demand development review

“improve citedwhere” or “improve the public citation library” starts the same review as a scheduled development pass. read [the maintainer guide](docs/maintainers.md), check the current branch, open issues and actual workflow results, and consider both incoming proposals and independent user needs. reproduce the highest-impact justified change, implement and verify it, then report the decision and remaining risk. respect the publication boundaries below.

## boundaries

- never commit or use someone's private workbook, pdfs, inbox, catalogue, source exports, search database, evidence, receipts, settings, contact details, notion identifiers or personal filesystem paths.
- use fictional documents or independently selected public papers for tests and demonstrations. keep generated libraries and downloaded papers in temporary folders outside this checkout.
- do not run this application against a maintainer's active private collection to test a change, and do not silently migrate that collection.
- private citation outcomes belong in that collection's own records. public code changes, commits, workflow runs and release decisions belong in the public development record. a passing public example is not a citation update for a private user.

## adapting improvements

validated improvements from a private installation may be adapted here as general mechanisms. inspect the current public implementation first; it may already contain the capability or a newer fix. transfer the smallest useful behavior, not a folder or personal configuration.

reproduce the behavior with fictional data, preserve existing evidence and ids, and use the public application's own schema and paths. keep any useful prior public improvements. document private-specific changes that do not apply. validate the public implementation separately.

before committing or pushing, review the complete diff, staged paths and file content for personal data. ignored files are not a privacy boundary. check author/committer metadata as well as file contents. do not copy private values into a public regression, commit message, issue, pull request, log or workflow artifact.

## validation

run the relevant regression and the offline suites using the installed requirements:

```sh
python3 -m pip install -r requirements-dev.txt
python3 -m playwright install --only-shell chromium
python3 -B -m unittest discover -s helpers -p 'test_*.py'
python3 -B -m unittest discover -s tests -p 'test_*.py'
```

verify the fictional first-citation walkthrough when intake, filing, evidence or startup changes affect it. keep live network tests separate and use only the documented public example. never infer that push or manual tests prove the weekly schedule fired.

after tests, commit and push a scoped code change when authorized, then check its remote commit and available ci outcome. tags and releases require their own requested scope. do not publish a release or change a private library merely because a development test passed.

see `docs/maintainers.md` for the promotion checklist and `docs/weekly-review.md` for a researcher's library routine.
