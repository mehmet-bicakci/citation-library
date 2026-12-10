"""Operational commands must never use runtime data inside the source checkout."""
import sys
sys.dont_write_bytecode = True
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import citation_library as cli
import library_paths
import harvest
import intake
import library
import validate_citation_tracker as validator


class CheckoutBoundaryTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="citation-boundary-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / "checkout"
        self.project.mkdir()
        self.patch = patch.object(library_paths, "PROJECT_ROOT", self.project)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_resolved_inside_paths_rejected_and_sibling_allowed(self):
        for path in (self.project, self.project / "data", self.project / "nested/library"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "outside"):
                library_paths.external_library(path)
        alias = self.root / "alias"
        alias.symlink_to(self.project, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "outside"):
            library_paths.external_library(alias / "library")
        sibling = self.root / "checkout-library"
        self.assertEqual(library_paths.external_library(sibling), sibling)

    def test_existing_ancestor_identity_blocks_nonexistent_alias_children(self):
        alias = self.root / "CHECKOUT"
        original_samefile = Path.samefile

        def samefile(candidate, other):
            if candidate == alias and other == self.project:
                return True
            return original_samefile(candidate, other)

        with patch.object(Path, "samefile", autospec=True, side_effect=samefile):
            with self.assertRaisesRegex(ValueError, "outside"):
                library_paths.external_library(alias / "not-created/library")
        self.assertFalse((alias / "not-created").exists())

    def test_case_alias_rejected_on_case_insensitive_filesystems(self):
        alias = self.project.with_name(self.project.name.swapcase())
        if not alias.exists() or not alias.samefile(self.project):
            self.skipTest("the temporary filesystem is case-sensitive")
        with self.assertRaisesRegex(ValueError, "outside"):
            library_paths.external_library(alias / "not-created/library")
        self.assertFalse((alias / "not-created").exists())

    def test_runtime_directory_symlink_blocks_writers(self):
        library_root = self.root / "library"
        library_root.mkdir()
        target = self.project / "runtime-catalog"
        target.mkdir()
        (library_root / "catalog").symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            with harvest.run_lock(library_root):
                self.fail("the writer acquired a lock through a runtime symlink")
        with self.assertRaisesRegex(ValueError, "symlink"):
            library.refresh(library_root)
        self.assertEqual(list(target.iterdir()), [])

    def test_runtime_leaf_symlinks_are_rejected_without_target_changes(self):
        for number, relative in enumerate((
            "citation_tracker.xlsx", "Library.html", "catalog/search.lock",
            "catalog/search.sqlite3", "catalog/records.json", "catalog/intake.json",
            "catalog/import_log.jsonl", "catalog/.intake-transaction.json",
        )):
            with self.subTest(path=relative):
                library_root = self.root / f"library-{number}"
                library_root.mkdir()
                entry = library_root / relative
                entry.parent.mkdir(parents=True, exist_ok=True)
                target = self.project / f"runtime-file-{number}"
                target.write_bytes(b"fictional preserved bytes")
                entry.symlink_to(target)
                with self.assertRaisesRegex(ValueError, "symlink"):
                    library_paths.external_library(library_root)
                with self.assertRaisesRegex(ValueError, "symlink"):
                    with harvest.run_lock(library_root):
                        self.fail("the writer acquired a lock with a runtime leaf symlink")
                self.assertEqual(target.read_bytes(), b"fictional preserved bytes")

    def test_nested_runtime_directory_symlink_is_not_followed(self):
        library_root = self.root / "nested-library"
        (library_root / "inbox").mkdir(parents=True)
        target = self.project / "capture"
        target.mkdir()
        (library_root / "inbox/automatic").symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            library_paths.external_library(library_root)
        self.assertEqual(list(target.iterdir()), [])

    def test_resolved_external_root_alias_and_pdf_hardlinks_are_allowed(self):
        library_root = self.root / "outside-library"
        (library_root / "pdfs").mkdir(parents=True)
        source = self.root / "fictional-source.pdf"
        source.write_bytes(b"fictional immutable pdf bytes")
        held = library_root / "pdfs/fictional-held.pdf"
        held.hardlink_to(source)
        alias = self.root / "outside-alias"
        alias.symlink_to(library_root, target_is_directory=True)
        self.assertEqual(library_paths.external_library(alias), library_root)
        self.assertTrue(source.samefile(held))

    def test_mutable_catalogue_hardlinks_are_rejected_before_search_writes(self):
        library_root = self.root / "hardlink-library"
        (library_root / "catalog").mkdir(parents=True)
        original = self.project / "synthetic-control"
        original.write_bytes(b"fictional control bytes")
        for name in ("search.lock", "search.sqlite3", "search.sqlite3-journal",
                     "search.sqlite3-wal", "search.sqlite3-shm"):
            with self.subTest(name=name):
                linked = library_root / "catalog" / name
                linked.hardlink_to(original)
                try:
                    with self.assertRaisesRegex(ValueError, "hardlink"):
                        with harvest.run_lock(library_root):
                            self.fail("the writer acquired a lock with a mutable hardlink")
                    self.assertEqual(original.read_bytes(), b"fictional control bytes")
                finally:
                    linked.unlink()

    def test_every_operational_cli_command_rejects_before_dispatch(self):
        commands = [
            ["open"], ["scan"], ["search"], ["validate"], ["reconcile"], ["recover"],
            ["apply", str(self.root / "unused-review.json")],
            ["add-work", "--title", "fictional title", "--authors", "A. Example", "--year", "2026"],
        ]
        inside = self.project / "library"
        for command in commands:
            error = StringIO()
            with (self.subTest(command=command), patch.object(sys, "argv",
                  ["citation_library.py", "--library", str(inside), *command]),
                  patch.object(cli, "run_helper") as helper,
                  patch.object(cli, "read_state") as state,
                  redirect_stderr(error)):
                self.assertEqual(cli.main(), 1)
                self.assertIn("outside", error.getvalue())
                helper.assert_not_called()
                state.assert_not_called()
                self.assertFalse(inside.exists())

    def test_init_rejects_inside_checkout_before_creating_data(self):
        inside = self.project / "library"
        with (patch.object(sys, "argv", ["citation_library.py", "init", str(inside)]),
              patch.object(cli, "make_workbook") as writer, redirect_stderr(StringIO())):
            self.assertEqual(cli.main(), 1)
            writer.assert_not_called()
        self.assertFalse(inside.exists())

    def test_documented_direct_helper_entrypoints_reject_inside_roots(self):
        inside = self.project / "library"
        cases = [
            (harvest, ["--root", str(inside), "--status"], 2),
            (harvest, ["--root", str(inside), "--compact"], 2),
            (harvest, ["--root", str(inside), "--reconcile"], 2),
            (intake, ["--root", str(inside), "--scan"], 2),
            (intake, ["--root", str(inside), "--recover"], 2),
            (intake, ["--root", str(inside), "--install-plan", str(self.root / "unused.json")], 2),
            (library, ["--root", str(inside)], 1),
            (validator, ["--root", str(inside)], 1),
        ]
        for module, arguments, status in cases:
            error = StringIO()
            with (self.subTest(module=module.__name__, arguments=arguments),
                  patch.object(sys, "argv", [module.__file__, *arguments]),
                  redirect_stderr(error), redirect_stdout(StringIO())):
                self.assertEqual(module.main(), status)
                self.assertIn("outside", error.getvalue())
                self.assertFalse(inside.exists())

    def test_internal_pdf_worker_rejects_checkout_files(self):
        error = StringIO()
        with (patch.object(sys, "argv", [
                "intake.py", "--inspect", str(self.project / "inbox/unused.pdf")]),
              patch.object(intake, "inspect_pdf") as reader, redirect_stderr(error)):
            self.assertEqual(intake.main(), 2)
            reader.assert_not_called()
            self.assertIn("outside", error.getvalue())

    def test_validator_rejects_checkout_workbook_even_with_external_root(self):
        error = StringIO()
        with (patch.object(sys, "argv", [
                "validate_citation_tracker.py", str(self.project / "citation_tracker.xlsx"),
                "--root", str(self.root / "outside-library")]),
              redirect_stderr(error)):
            self.assertEqual(validator.main(), 1)
            self.assertIn("outside", error.getvalue())


if __name__ == "__main__":
    unittest.main()
