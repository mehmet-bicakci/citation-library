"""Entry point for the bundled command-line engine and its worker processes."""
from pathlib import Path
import sys

# Keep the helpers' package paths (including the HTML template) while providing
# the same sibling imports as the source checkout.
from helpers import library_paths

sys.modules["library_paths"] = library_paths
from helpers import validate_citation_tracker

sys.modules["validate_citation_tracker"] = validate_citation_tracker
from helpers import intake

sys.modules["intake"] = intake
from helpers import harvest, library
from examples import prepare_demo
import citation_library


def main():
    if getattr(sys, "frozen", False):
        # The protected program directory includes the launcher and resources.
        bundle = Path(sys.executable).resolve().parents[3]
        if bundle.suffix == ".app":
            library_paths.PROJECT_ROOT = bundle

    if sys.argv[1:2] == ["-B"]:
        # The source CLI runs Python workers via sys.executable. In the app,
        # that executable is this engine. Dispatch only known bundled workers.
        workers = {
            "citation_library.py": citation_library.main,
            "harvest.py": harvest.main,
            "intake.py": intake.main,
            "library.py": library.main,
            "validate_citation_tracker.py": validate_citation_tracker.main,
        }
        sys.argv = sys.argv[2:]
        worker = workers.get(Path(sys.argv[0]).name) if sys.argv else None
        if worker is None:
            raise SystemExit("unknown citation worker")
        return worker()
    if sys.argv[1:2] == ["--demo"]:
        del sys.argv[1]
        return prepare_demo.main()
    if len(sys.argv) == 4 and sys.argv[1] == "--library" and sys.argv[3] == "refresh":
        sys.argv = [sys.argv[0], "--root", sys.argv[2]]
        return library.main()
    return citation_library.main()


if __name__ == "__main__":
    sys.exit(main())
