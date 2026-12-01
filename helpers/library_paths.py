"""Keep application data outside the reusable source checkout."""
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_PATHS = ("citation_tracker.xlsx", "Library.html", "catalog", "inbox", "pdfs", "sources")


def _inside_checkout(path):
    if path.is_relative_to(PROJECT_ROOT):
        return True
    # resolve() does not consistently canonicalize letter case on every
    # filesystem. Check real ancestor identity, including nonexistent children.
    for ancestor in (path, *path.parents):
        try:
            if ancestor.samefile(PROJECT_ROOT):
                return True
        except (FileNotFoundError, NotADirectoryError):
            continue
    return False


def _check_runtime_entries(root):
    def reject_symlink(path):
        if path.is_symlink():
            relative = path.relative_to(root)
            raise ValueError(
                f"library runtime entry must not be a symlink: {relative}; "
                "use an ordinary data file or directory outside the source checkout"
            )

    def cannot_inspect(error):
        raise ValueError("could not inspect library runtime paths; check directory access") from error

    for name in RUNTIME_PATHS:
        path = root / name
        reject_symlink(path)
        if path.is_dir():
            for directory, folders, files in os.walk(path, followlinks=False, onerror=cannot_inspect):
                for child in (*folders, *files):
                    reject_symlink(Path(directory) / child)


def external_library(root):
    """Return a resolved data path after checking the checkout/data boundary."""
    resolved = Path(root).expanduser().resolve()
    if _inside_checkout(resolved):
        raise ValueError(
            "choose a library folder outside the source checkout; "
            "keep library data separate from program files"
        )
    _check_runtime_entries(resolved)
    return resolved
