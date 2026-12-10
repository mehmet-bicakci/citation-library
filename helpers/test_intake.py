"""Inbox identity, copy stability and transactional recovery tests; no live writes."""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
import io
import json
import os
import tempfile
import time
import subprocess
import unittest
from unittest.mock import patch
import intake as i
from reportlab.pdfgen import canvas


def pdf_bytes(title="Novel citing report", own="10.1234/citer", target="10.2345/owned"):
    stream = io.BytesIO(); document = canvas.Canvas(stream)
    document.setTitle(title); document.setAuthor("Jane Smith")
    document.drawString(40, 760, title); document.drawString(40, 740, "Jane Smith (2026)")
    document.drawString(40, 720, "https://doi.org/" + own)
    document.drawString(40, 700, "An academic report with enough extractable body text for the intake scanner.")
    document.showPage(); document.drawString(40, 760, "references")
    document.drawString(40, 740, "Example et al. (2025). Owned target article. doi:" + target)
    document.save(); return stream.getvalue()


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(); self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "library"; self.root.mkdir()
        for name in ("catalog", "inbox", "helpers"):
            (self.root / name).mkdir()
        (self.root / "citation_tracker.xlsx").write_bytes(b"old workbook")
        self.manifest = {"files": [], "groups": {"P01": "p01 target"}}
        self.write_manifest()
        self.tables = {"My Works": {"P01": {"Title": "Owned target article", "DOI": "10.2345/owned"}},
                       "Citing Works": {"C0001": {"Title": "Novel citing report", "DOI": "10.1234/citer", "Authors": "Jane Smith", "Alternate_ID": ""}},
                       "Citation Links": {}}
        self.loader = patch.object(i, "load_sources", side_effect=lambda root: (self.tables, self.manifest, i.source_hashes(root)))
        self.loader.start(); self.addCleanup(self.loader.stop)

    def write_manifest(self):
        (self.root / "catalog/pdf_files.json").write_text(json.dumps(self.manifest))

    def inbox(self, data=None, name="new.pdf"):
        path = self.root / "inbox" / name; path.write_bytes(data or pdf_bytes())
        os.utime(path, (time.time() - 60, time.time() - 60)); return path

    def scan(self, **kwargs):
        return i.scan(self.root, parser=i.inspect_pdf, **kwargs)

    def state(self):
        return json.loads((self.root / "catalog/intake.json").read_text())

    def plan(self):
        original = self.inbox(); content = original.read_bytes(); content_hash = i.digest(original)
        staging = Path(self.temporary.name) / "staging"; staging.mkdir()
        target = "pdfs/p01 target/2026/2026 - smith - novel citing report.pdf"
        manifest = {"files": [{"citer_id": "C0001", "kind": "full_text", "sha256": content_hash, "paths": [target]}], "groups": {"P01": "p01 target"}}
        sources = {target: content, "catalog/pdf_files.json": json.dumps(manifest).encode(), "citation_tracker.xlsx": b"new workbook"}
        writes = []
        for number, (name, data) in enumerate(sources.items()):
            source = staging / str(number); source.write_bytes(data)
            writes.append({"source": str(source), "target": name, "sha256": i.digest(source)})
        plan = {"schema_version": 1, "baseline": {name: i.digest(self.root / name) for name in ("citation_tracker.xlsx", "catalog/pdf_files.json")},
                "writes": writes, "remove_inbox": [{"path": "inbox/new.pdf", "sha256": content_hash}],
                "event": {"event": "test intake", "citer_id": "C0001"}}
        path = staging / "plan.json"; path.write_text(json.dumps(plan))
        return plan, path, original

    def save_plan(self, plan, path):
        path.write_text(json.dumps(plan))


class ScanTests(Fixture):
    def test_front_doi_identity_and_reference_target(self):
        self.inbox(); self.assertEqual(self.scan()["ready"], 1)
        row = self.state()["items"][0]
        self.assertEqual(row["metadata"]["front_dois"], ["10.1234/citer"])
        self.assertEqual([x["citer_id"] for x in row["existing_citers"]], ["C0001"])
        self.assertEqual(row["target_hints"][0]["pdf_pages"], [2])

    def test_novel_document_remains_ready_without_existing_citer(self):
        self.inbox(pdf_bytes(title="An entirely new research article", own="10.9999/new")); self.scan()
        row = self.state()["items"][0]
        self.assertEqual(row["status"], "ready"); self.assertEqual(row["existing_citers"], [])

    def test_only_exact_bytes_are_duplicate(self):
        path = self.inbox(); self.manifest["files"] = [{"sha256": i.digest(path), "citer_id": "C0001"}]; self.write_manifest()
        self.assertEqual(self.scan()["duplicate"], 1)

    def test_newly_copied_file_waits_then_becomes_ready(self):
        path = self.inbox(); os.utime(path, None)
        self.assertEqual(self.scan()["waiting"], 1)
        self.assertEqual(self.scan(now=time.time() + 20)["ready"], 1)

    def test_incomplete_pdf_is_retained(self):
        path = self.inbox(b"%PDF-1.4 unfinished")
        self.assertEqual(self.scan()["waiting"], 1); self.assertTrue(path.exists())

    def test_file_changed_during_inspection_is_not_ready(self):
        path = self.inbox()
        def mutate(path, *args):
            value = i.inspect_pdf(path, *args); path.write_bytes(path.read_bytes() + b"changed"); return value
        self.assertEqual(i.scan(self.root, parser=mutate)["waiting"], 1)

    def test_identical_rescan_does_not_rewrite_state(self):
        self.inbox(); self.scan(); path = self.root / "catalog/intake.json"
        before = path.read_bytes(), path.stat().st_mtime_ns
        with patch.object(i, "inspect_pdf", side_effect=AssertionError("must use cache")):
            self.assertEqual(self.scan()["status"], "unchanged")
        self.assertEqual(before, (path.read_bytes(), path.stat().st_mtime_ns))

    def test_replacement_under_same_filename_resets_identity(self):
        path = self.inbox(); self.scan(); previous = self.state()["items"][0]["sha256"]
        path.write_bytes(pdf_bytes(title="A replacement article", own="10.9999/replacement")); os.utime(path, (time.time()-60, time.time()-60))
        self.scan(); self.assertNotEqual(previous, self.state()["items"][0]["sha256"])

    def test_identical_inbox_copies_share_one_queue_item(self):
        path = self.inbox(); self.inbox(path.read_bytes(), "copy.PDF")
        self.assertEqual(self.scan()["items"], 1); self.assertEqual(len(self.state()["items"][0]["paths"]), 2)

    def test_source_change_refuses_queue_publication(self):
        self.inbox()
        def mutate(path, *args):
            value = i.inspect_pdf(path, *args); (self.root/"citation_tracker.xlsx").write_bytes(b"changed"); return value
        with self.assertRaises(i.IntakeError):
            i.scan(self.root, parser=mutate)
        self.assertFalse((self.root/"catalog/intake.json").exists())

    def test_symlink_pdf_is_not_read(self):
        outside = Path(self.temporary.name)/"outside.pdf"; outside.write_bytes(pdf_bytes())
        (self.root/"inbox/linked.pdf").symlink_to(outside)
        with self.assertRaisesRegex(i.IntakeError, "symlink"):
            self.scan()
        self.assertFalse((self.root / "catalog/intake.json").exists())
        self.assertTrue(outside.is_file())

    def test_queue_symlink_is_rejected(self):
        outside = Path(self.temporary.name)/"other.json"; outside.write_text("{}")
        (self.root/"catalog/intake.json").symlink_to(outside)
        with self.assertRaises(i.IntakeError): self.scan()
        self.assertEqual(outside.read_text(), "{}")

    def test_review_is_quiet_and_only_semantic_change_reopens_it(self):
        self.inbox(); self.scan(); identifier = self.state()["items"][0]["sha256"]
        i.review(self.root, identifier, "need the owner's cited-work mapping")
        self.assertEqual(self.scan()["actionable"], 0)
        self.assertEqual(self.state()["items"][0]["status"], "awaiting_info")
        (self.root/"citation_tracker.xlsx").write_bytes(b"check log only change")
        self.assertEqual(self.scan()["awaiting_info"], 1)
        self.tables["My Works"]["P02"] = {"Title": "A newly tracked publication", "DOI": "10.4567/new"}
        self.assertEqual(self.scan()["ready"], 1)

    def test_stable_relocated_review_rechecks_bytes_and_context(self):
        original = self.inbox()
        self.scan()
        i.review(self.root, i.digest(original), "needs a better copy")
        moved = self.inbox(original.read_bytes(), name="moved.pdf")
        original.unlink()
        with patch.object(i, "inspect_pdf", side_effect=AssertionError("already reviewed")):
            self.assertEqual(self.scan()["actionable"], 0)
        row = self.state()["items"][0]
        self.assertEqual(row["reason"], "needs a better copy")
        self.assertEqual(row["paths"], ["inbox/moved.pdf"])
        self.inbox(pdf_bytes(title="Different document"), name=moved.name)
        self.assertEqual(self.scan()["ready"], 1)

    def waiting_copy(self):
        original = self.inbox()
        self.scan()
        i.review(self.root, i.digest(original), "needs a better copy")
        moved = original.with_name("copy.pdf")
        moved.write_bytes(original.read_bytes())
        original.unlink()
        now = moved.stat().st_mtime
        self.assertEqual(self.scan(now=now)["waiting"], 1)
        self.assertEqual(self.state()["items"][0]["sha256"], "")
        return moved, now

    def test_waiting_copy_recovers_review_only_after_stabilizing(self):
        moved, now = self.waiting_copy()
        with patch.object(i, "inspect_pdf", side_effect=AssertionError("already reviewed")):
            self.assertEqual(self.scan(now=now + 5)["status"], "unchanged")
            self.assertEqual(self.scan(now=now + 20)["awaiting_info"], 1)
        item = self.state()["items"][0]
        self.assertEqual(item["paths"], ["inbox/copy.pdf"])
        self.assertEqual(item["sha256"], i.digest(moved))
        self.assertEqual(item["reason"], "needs a better copy")
        self.assertNotIn("waiting_reviews", self.state())

    def test_waiting_copy_reopens_changed_content(self):
        moved, now = self.waiting_copy()
        moved.write_bytes(pdf_bytes(title="Different document"))
        self.assertEqual(self.scan(now=now + 20)["ready"], 1)
        self.assertNotIn("waiting_reviews", self.state())

    def test_waiting_copy_drops_review_on_context_change(self):
        moved, now = self.waiting_copy()
        self.tables["My Works"]["P02"] = {"Title": "Another work", "DOI": "10.4567/new"}
        self.assertEqual(self.scan(now=now + 5)["waiting"], 1)
        self.assertNotIn("waiting_reviews", self.state())
        self.assertEqual(self.scan(now=now + 20)["ready"], 1)

    def test_waiting_copy_forgets_orphaned_review(self):
        moved, now = self.waiting_copy()
        moved.unlink()
        self.assertEqual(self.scan(now=now + 5)["items"], 0)
        self.assertNotIn("waiting_reviews", self.state())

    def test_incomplete_copy_does_not_extend_review_indefinitely(self):
        moved, now = self.waiting_copy()
        moved.write_bytes(b"%PDF-1.4 unfinished")
        self.assertEqual(self.scan(now=now + 20)["waiting"], 1)
        self.assertIn("waiting_reviews", self.state())
        self.assertEqual(self.scan(now=now + 31 * 86400)["waiting"], 1)
        self.assertNotIn("waiting_reviews", self.state())

    def test_parser_failure_keeps_hash_for_review(self):
        self.inbox()
        def fail(*args): raise ValueError("damaged page stream")
        self.assertEqual(i.scan(self.root, parser=fail)["needs_review"], 1)
        identifier = self.state()["items"][0]["sha256"]
        self.assertEqual(len(identifier), 64); i.review(self.root, identifier, "need a readable replacement")

    def test_shared_lock_prevents_concurrent_scan(self):
        with i.scan_lock(self.root):
            with self.assertRaises(i.BusyError): self.scan()


class InstallTests(Fixture):
    def test_install_then_identical_retry_has_one_event(self):
        plan, path, original = self.plan()
        def check(root):
            self.assertTrue(original.exists()); self.assertEqual((root/"citation_tracker.xlsx").read_bytes(), b"new workbook"); return "validated"
        result = i.install_plan(self.root, path, check)
        self.assertEqual(result["status"], "installed"); self.assertFalse(original.exists())
        self.assertEqual(i.install_plan(self.root, path, check)["status"], "already_installed")
        self.assertEqual(len((self.root/"catalog/import_log.jsonl").read_text().splitlines()), 1)

    def test_validator_failure_rolls_back_and_keeps_original(self):
        plan, path, original = self.plan(); before = {name:(self.root/name).read_bytes() for name in plan["baseline"]}
        def fail(root):
            self.assertTrue(original.exists()); raise ValueError("intended validation failure")
        with self.assertRaises(i.IntakeError): i.install_plan(self.root, path, fail)
        self.assertTrue(original.exists()); self.assertFalse((self.root/plan["writes"][0]["target"]).exists())
        for name, content in before.items(): self.assertEqual((self.root/name).read_bytes(), content)
        self.assertFalse((self.root/"catalog/import_log.jsonl").exists())

    def test_stale_baseline_rejects_before_writes(self):
        plan, path, original = self.plan(); (self.root/"citation_tracker.xlsx").write_bytes(b"external edit")
        with self.assertRaises(i.IntakeError): i.install_plan(self.root, path, lambda root: "ok")
        self.assertTrue(original.exists()); self.assertEqual((self.root/"citation_tracker.xlsx").read_bytes(), b"external edit")

    def test_install_preserves_workbook_edited_after_journaling(self):
        plan, path, original = self.plan()
        workbook = self.root / "citation_tracker.xlsx"
        journal_path = self.root / i.JOURNAL
        edited = b"concurrent fictional workbook"
        write_journal = i.atomic_json

        def edit_after_journal(target, payload):
            write_journal(target, payload)
            workbook.write_bytes(edited)

        with patch.object(i, "atomic_json", side_effect=edit_after_journal):
            with self.assertRaisesRegex(i.IntakeError, "recovery retained"):
                i.install_plan(self.root, path, lambda root: "ok")
        self.assertEqual(workbook.read_bytes(), edited)
        self.assertTrue(original.is_file())
        self.assertTrue(journal_path.is_file())

        workbook.write_bytes(b"old workbook")
        self.assertEqual(i.recover_transaction(self.root)["status"], "recovered")
        self.assertFalse((self.root / plan["writes"][0]["target"]).exists())
        self.assertFalse(journal_path.exists())

    def test_install_preserves_identical_target_created_after_journaling(self):
        plan, path, original = self.plan()
        write = plan["writes"][0]
        target = self.root / write["target"]
        added = Path(write["source"]).read_bytes()
        write_journal = i.atomic_json

        def add_after_journal(journal_path, payload):
            write_journal(journal_path, payload)
            if not target.exists():
                target.parent.mkdir(parents=True)
                target.write_bytes(added)

        with patch.object(i, "atomic_json", side_effect=add_after_journal):
            with self.assertRaisesRegex(i.IntakeError, "recovery retained"):
                i.install_plan(self.root, path, lambda root: "ok")
        self.assertEqual(target.read_bytes(), added)
        self.assertTrue(original.is_file())
        self.assertEqual((self.root / "citation_tracker.xlsx").read_bytes(), b"old workbook")
        with self.assertRaisesRegex(i.IntakeError, "preserve a concurrent change"):
            i.recover_transaction(self.root)
        self.assertEqual(target.read_bytes(), added)

        target.unlink()
        self.assertEqual(i.recover_transaction(self.root)["status"], "recovered")

    def test_replacement_checks_current_hash_after_copying(self):
        source = self.root.parent / "staged"
        target = self.root / "citation_tracker.xlsx"
        source.write_bytes(b"reviewed workbook")
        expected, previous = i.digest(source), i.digest(target)
        copy_bytes = i.shutil.copyfileobj

        def edit_during_copy(incoming, output, length):
            copy_bytes(incoming, output, length)
            target.write_bytes(b"concurrent fictional workbook")

        with patch.object(i.shutil, "copyfileobj", side_effect=edit_during_copy):
            with self.assertRaisesRegex(i.IntakeError, "changed before replacement"):
                i.replace_bytes(source, target, expected, previous)
        self.assertEqual(target.read_bytes(), b"concurrent fictional workbook")
        self.assertEqual(list(self.root.glob(".citation-install-*")), [])

    def test_mismatched_recovery_copy_stops_before_journaling(self):
        plan, path, original = self.plan()
        workbook = self.root / "citation_tracker.xlsx"
        copy_file = i.shutil.copyfile

        def copy_wrong_workbook(source, destination):
            copy_file(source, destination)
            if source == workbook.resolve():
                destination.write_bytes(b"unexpected workbook bytes")

        with patch.object(i.shutil, "copyfile", side_effect=copy_wrong_workbook):
            with self.assertRaisesRegex(i.IntakeError, "changed while preparing its recovery copy"):
                i.install_plan(self.root, path, lambda root: "ok")
        self.assertEqual(workbook.read_bytes(), b"old workbook")
        self.assertTrue(original.is_file())
        self.assertFalse((self.root / i.JOURNAL).exists())
        self.assertFalse((self.root / plan["writes"][0]["target"]).exists())

    def test_new_target_collision_never_overwrites(self):
        plan, path, original = self.plan(); target=self.root/plan["writes"][0]["target"]; target.parent.mkdir(parents=True); target.write_bytes(b"unrelated existing file")
        with self.assertRaises(i.IntakeError): i.install_plan(self.root, path, lambda root: "ok")
        self.assertEqual(target.read_bytes(), b"unrelated existing file"); self.assertTrue(original.exists())

    def test_unsafe_target_is_rejected(self):
        plan, path, original = self.plan(); plan["writes"][0]["target"]="../escape.pdf"; self.save_plan(plan,path)
        with self.assertRaises(i.IntakeError): i.install_plan(self.root, path, lambda root: "ok")
        self.assertTrue(original.exists()); self.assertFalse((self.root.parent/"escape.pdf").exists())

    def test_changed_inbox_hash_is_not_deleted(self):
        plan, path, original = self.plan(); original.write_bytes(b"new inbox bytes")
        with self.assertRaises(i.IntakeError): i.install_plan(self.root, path, lambda root: "ok")
        self.assertEqual(original.read_bytes(), b"new inbox bytes")

    def test_pdf_without_retained_catalogue_copy_cannot_be_removed(self):
        plan, path, original = self.plan(); manifest = Path(plan["writes"][1]["source"]); manifest.write_text('{"files":[]}'); plan["writes"][1]["sha256"]=i.digest(manifest); self.save_plan(plan,path)
        with self.assertRaises(i.IntakeError): i.install_plan(self.root, path, lambda root: "ok")
        self.assertTrue(original.exists()); self.assertEqual((self.root/"citation_tracker.xlsx").read_bytes(), b"old workbook")

    def test_failure_during_removal_restores_log_and_installed_files(self):
        plan, path, original = self.plan(); (self.root/"catalog/import_log.jsonl").write_text('{"event":"before"}\n')
        real_unlink = Path.unlink
        def fail_unlink(target, *args, **kwargs):
            if target.resolve() == original.resolve(): raise OSError("simulated permission failure")
            return real_unlink(target, *args, **kwargs)
        with patch.object(Path, "unlink", fail_unlink):
            with self.assertRaises(i.IntakeError): i.install_plan(self.root, path, lambda root: "ok")
        self.assertTrue(original.exists()); self.assertEqual((self.root/"catalog/import_log.jsonl").read_text(), '{"event":"before"}\n')
        self.assertEqual((self.root/"citation_tracker.xlsx").read_bytes(), b"old workbook")

    def test_symlink_in_destination_is_rejected(self):
        plan, path, original = self.plan(); outside=Path(self.temporary.name)/"outside"; outside.mkdir(); (self.root/"pdfs").symlink_to(outside,target_is_directory=True)
        with self.assertRaises(i.IntakeError): i.install_plan(self.root, path, lambda root: "ok")
        self.assertTrue(original.exists()); self.assertEqual(list(outside.iterdir()), [])

    def test_process_interruption_has_explicit_recovery_in_another_session(self):
        plan, path, original = self.plan()
        original_pdf = original.read_bytes()
        original_manifest = (self.root / "catalog/pdf_files.json").read_bytes()
        first_temp = Path(self.temporary.name) / "first-session"
        second_temp = Path(self.temporary.name) / "second-session"
        first_temp.mkdir()
        second_temp.mkdir()
        command = "import intake,os,sys; intake.install_plan(sys.argv[1],sys.argv[2],validator=lambda root:os._exit(19))"
        result = subprocess.run([sys.executable, "-B", "-c", command, str(self.root), str(path)],
                                cwd=Path(__file__).parent, env=dict(os.environ, TMPDIR=str(first_temp)),
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 19, result.stderr)
        journal_path = self.root / i.JOURNAL
        recovery = Path(json.loads(journal_path.read_text())["recovery_path"])
        self.addCleanup(i.shutil.rmtree, recovery, ignore_errors=True)
        self.assertEqual((self.root / "citation_tracker.xlsx").read_bytes(), b"new workbook")
        with self.assertRaises(i.IntakeError):
            self.scan()
        result = subprocess.run([sys.executable, "-B", str(Path(i.__file__)), "--root", str(self.root), "--recover"],
                                env=dict(os.environ, TMPDIR=str(second_temp)), capture_output=True,
                                text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads(result.stdout)["status"], "recovered")
        self.assertEqual((self.root / "citation_tracker.xlsx").read_bytes(), b"old workbook")
        self.assertEqual((self.root / "catalog/pdf_files.json").read_bytes(), original_manifest)
        self.assertEqual(original.read_bytes(), original_pdf)
        self.assertFalse((self.root / plan["writes"][0]["target"]).exists())
        self.assertFalse(journal_path.exists())
        self.assertFalse(recovery.exists())

    def test_recovery_preserves_concurrent_changes(self):
        plan, path, original = self.plan()
        command = "import intake,os,sys; intake.install_plan(sys.argv[1],sys.argv[2],validator=lambda root:os._exit(19))"
        subprocess.run([sys.executable,"-B","-c",command,str(self.root),str(path)],cwd=Path(__file__).parent,capture_output=True)
        workbook=self.root/"citation_tracker.xlsx"; workbook.write_bytes(b"concurrent research update")
        with self.assertRaises(i.IntakeError): i.recover_transaction(self.root)
        self.assertEqual(workbook.read_bytes(),b"concurrent research update"); self.assertTrue((self.root/i.JOURNAL).exists())
        journal=json.loads((self.root/i.JOURNAL).read_text()); workbook.write_bytes(b"new workbook")
        i.recover_transaction(self.root)
        self.assertFalse(Path(journal["recovery_path"]).exists())

    def test_keyboard_interrupt_rolls_back(self):
        plan,path,original=self.plan()
        def interrupt(root): raise KeyboardInterrupt()
        with self.assertRaises(i.IntakeError): i.install_plan(self.root,path,interrupt)
        self.assertTrue(original.exists()); self.assertFalse((self.root/i.JOURNAL).exists())
        self.assertEqual((self.root/"citation_tracker.xlsx").read_bytes(),b"old workbook")


if __name__ == "__main__":
    unittest.main()
