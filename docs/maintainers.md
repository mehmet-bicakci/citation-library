# maintaining the public software

the public repository and a researcher's personal library have different responsibilities. this repository owns the mechanism. a separate local library owns its publications, citing works, reference evidence, papers and provider settings. development changes do not merge those stores.

## bring forward a useful improvement

1. describe the behavior in general terms: the trigger, observed problem and intended result. omit personal publication details, local paths and configuration.
2. check the current public code. keep newer public fixes and avoid copying a private implementation wholesale.
3. build a minimal reproduction with fictional documents or an independently chosen public example in a temporary library outside the checkout.
4. adapt the mechanism to the public application's schema and commands. preserve existing ids and source history; evidence upgrades must not downgrade stronger proof.
5. run relevant regressions and the offline suites. check the first-citation walkthrough when the behavior affects it.
6. inspect the diff and staged files for private records, settings, identifiers, credentials, data files and commit metadata. publish code and synthetic/public test fixtures only.
7. commit/push the scoped improvement and record its commit, behavior and tests in the public development record. leave private operational outcomes in their private record.

applicable improvements include identity handling, reference-evidence refresh, duplicate prevention, guarded installation, recovery and usability. a change to an individual's citation records or personal preferences is not a software promotion. if an improvement depends on a private workflow, document the general requirement and adapt it deliberately rather than copying that installation.

## keep the routines distinct

a researcher's citation review searches and files papers in that researcher's library. the public github workflow tests the application with its public example. keep their inputs, counts, logs, status and notifications separate.

a library should remain outside the repository even when an assistant prepares it. the application and direct helpers reject operational data roots inside the checkout. the git ignore list is an additional convenience, not permission to put private data in the repository. runtime symbolic links inside the workbook, catalogue, inbox, pdfs, sources or generated view are rejected before writes. a library-root link may resolve to a real folder outside the checkout; immutable pdf hardlinks remain supported.

keep the sqlite search store, its journal files and its lock as ordinary files with a single link. sqlite and the lock writer update them in place. validation checks app-generated page targets against the filed pdf and checks the standard `pdf page n` locator against its link.

## verify a contribution

from the checkout, after installing the requirements:

```sh
python3 -m pip install -r requirements-dev.txt
python3 -m playwright install --only-shell chromium
python3 -B -m unittest discover -s helpers -p 'test_*.py'
python3 -B -m unittest discover -s tests -p 'test_*.py'
```

the first-citation walkthrough in the readme generates its own fictional input outside the checkout. live provider checks are separate: they use the documented public example and may be partial because of external access limits.

a public code update does not authorize publishing a tag or release, changing a private application's data model, or transferring its library. those actions need their own requested scope.
