#!/usr/bin/env python3
"""Prepare stable inbox PDFs for AI verification without changing citation counts."""
import sys
sys.dont_write_bytecode = True
import argparse
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from library_paths import external_library
import re
import shutil
import stat
import subprocess
import tempfile
import time
import unicodedata
from urllib.parse import unquote
from zipfile import ZipFile

SCHEMA = 1
MAX_BYTES = 100 * 1024 * 1024
# Allow two weekly scans for interrupted copies. Never extend this on a rescan.
WAITING_REVIEW_SECONDS = 14 * 86400
MAX_PAGES = 600
MAX_TEXT = 2_000_000
DOI_RE = re.compile(r"10\.\d{4,9}/[^\s<>\"\u201c\u201d]+", re.I)
JOURNAL = "catalog/.intake-transaction.json"
RECOVERY_PARENT = Path("/tmp")
RECOVERY_PREFIX = "citation-intake-recovery-"


class IntakeError(Exception):
    pass


class BusyError(IntakeError):
    pass


class TargetChanged(IntakeError):
    def __init__(self, path, message):
        super().__init__(message)
        self.path = path


def digest(path):
    value = sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def source_hashes(root):
    return {"source_workbook_sha256": digest(root / "citation_tracker.xlsx"),
            "source_manifest_sha256": digest(root / "catalog/pdf_files.json")}


def review_fingerprint(tables, manifest):
    fields = ("Title", "DOI", "Authors", "Year", "Alternate_ID", "Output_Type")
    content = {name: {identifier: {key: row.get(key, "") for key in fields}
                      for identifier, row in tables[name].items()}
               for name in ("My Works", "Citing Works")}
    content["manifest"] = manifest
    return sha256(json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def require_finished_transaction(root):
    if (root / JOURNAL).exists() or (root / JOURNAL).is_symlink():
        raise IntakeError("an unfinished intake transaction needs recovery; run python3 -B helpers/intake.py --recover")


def load_sources(root):
    before = source_hashes(root)
    try:
        from validate_citation_tracker import Workbook
        errors = []
        with ZipFile(root / "citation_tracker.xlsx") as archive:
            book = Workbook(archive)
            tables = {name: book.records(name, errors) for name in
                      ("My Works", "Citing Works", "Citation Links")}
        if errors:
            raise IntakeError("the canonical workbook has structural errors")
    except ImportError:
        data = json.loads((root / "catalog/records.json").read_text(encoding="utf-8"))
        if data.get("source_sha256") != before["source_workbook_sha256"]:
            raise IntakeError("the workbook export is stale; refresh the library first")
        tables = data["tables"]
    manifest = json.loads((root / "catalog/pdf_files.json").read_text(encoding="utf-8"))
    if source_hashes(root) != before:
        raise IntakeError("the workbook or pdf catalogue changed; retry the scan")
    return tables, manifest, before


@contextmanager
def scan_lock(root):
    # Share the collector's existing lock so downloads cannot race an inbox scan.
    import fcntl
    try:
        root = external_library(root)
    except ValueError as error:
        raise IntakeError(str(error)) from error
    path = root / "catalog/search.lock"
    if path.is_symlink():
        raise IntakeError("the search lock must be a regular local file")
    with path.open("a+") as stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BusyError("another citation search or inbox scan is running") from None
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def norm(value):
    value = unicodedata.normalize("NFKD", str(value).casefold())
    return " ".join(re.findall(r"[^\W_]+", "".join(c for c in value if not unicodedata.combining(c))))


def doi(value):
    value = unquote(str(value or "")).strip().casefold()
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value)
    value = value.rstrip(".,;:)]}")
    return value if re.fullmatch(r"10\.\d{4,9}/\S+", value) else ""


def own_dois(front, metadata):
    # A reference-list DOI must never identify the citing PDF itself.
    front = re.split(r"(?im)^\s*(?:references|bibliography|kaynakça)\s*$", front, maxsplit=1)[0]
    values = {doi(m.group()) for m in DOI_RE.finditer(front)}
    for key, value in metadata.items():
        if "doi" in str(key).casefold():
            values.update(doi(m.group()) for m in DOI_RE.finditer(str(value)))
    return sorted(value for value in values if value)


def first_author_surname(authors):
    first = str(authors or "").split(";")[0].strip()
    return first.split(",")[0].strip() if "," in first else (first.split()[-1] if first else "")


def identity_hints(metadata, front, tables, content_hash, manifest):
    exact = sorted({x["citer_id"] for x in manifest.get("files", [])
                    if x.get("sha256") == content_hash and x.get("citer_id")})
    if exact:
        return [{"citer_id": value, "reason": "identical sha256 in the pdf catalogue"} for value in exact], True
    hints = []
    front_norm = norm(front)
    for identifier, record in tables["Citing Works"].items():
        canonical = doi(record.get("DOI"))
        aliases = [doi(x) for x in re.findall(r"(?i)(?:^|[;|\s])doi:(10\.\d{4,9}/[^;|\s]+)", record.get("Alternate_ID", ""))]
        if any(value in metadata["front_dois"] for value in [canonical, *aliases] if value):
            hints.append({"citer_id": identifier, "reason": "doi in front matter; ai identity check required"})
            continue
        title = norm(record.get("Title", ""))
        surname = norm(first_author_surname(record.get("Authors", "")))
        if len(title) >= 30 and title in front_norm and surname and surname in front_norm.split():
            hints.append({"citer_id": identifier, "reason": "title and first-author surname in front matter; ai identity check required"})
    return hints, False


def inspect_pdf(path, tables, manifest, content_hash):
    from pypdf import PdfReader
    reader = PdfReader(path, strict=False)
    if reader.is_encrypted and not reader.decrypt(""):
        return {"status": "needs_review", "reason": "password-protected pdf; unlock a copy before intake",
                "pages": 0, "metadata": {}, "existing_citers": [], "target_hints": [],
                "readiness": {"stable": True, "complete": True, "encrypted": True}}
    pages = len(reader.pages)
    if pages < 1:
        raise ValueError("the pdf has no readable pages")
    raw_metadata = {str(k): str(v) for k, v in (reader.metadata or {}).items()}
    selected = list(range(min(pages, MAX_PAGES)))
    if pages > MAX_PAGES:
        selected = list(range(3)) + list(range(max(3, pages - 15), pages))
    extracted = []
    text_size = 0
    extraction_errors = 0
    for number in selected:
        try:
            text = reader.pages[number].extract_text() or ""
        except Exception:
            text = ""
            extraction_errors += 1
        text = text[:max(0, MAX_TEXT - text_size)]
        extracted.append((number + 1, text))
        text_size += len(text)
        if text_size >= MAX_TEXT:
            break
    front = "\n".join(text for number, text in extracted if number <= 2)
    title = raw_metadata.get("/Title", "").strip()[:700]
    author = raw_metadata.get("/Author", "").strip()[:700]
    years = re.findall(r"\b(?:19|20)\d{2}\b", front[:2000])
    metadata = {"title": title, "authors": author, "year": years[0] if years else "",
                "front_dois": own_dois(front, raw_metadata)}
    metadata["doi"] = metadata["front_dois"][0] if len(metadata["front_dois"]) == 1 else ""
    existing, duplicate = identity_hints(metadata, front, tables, content_hash, manifest)
    targets = []
    for identifier, record in tables["My Works"].items():
        target_doi = doi(record.get("DOI"))
        title_norm = norm(record.get("Title", ""))
        hits, methods = [], set()
        for number, text in extracted:
            if target_doi and target_doi in re.sub(r"\s+", "", text.casefold()):
                hits.append(number); methods.add("doi appears in text")
            elif len(title_norm) >= 30 and title_norm in norm(text):
                hits.append(number); methods.add("title appears in text")
        if hits:
            targets.append({"work_id": identifier, "reason": "; ".join(sorted(methods)) + "; inspect the actual reference",
                            "pdf_pages": sorted(set(hits))})
    status, reason = "ready", "ready for ai reference and metadata verification"
    if duplicate:
        status, reason = "duplicate", "identical bytes already catalogued; verify the retained copy before removing the inbox copy"
    elif len(existing) > 1:
        status, reason = "needs_review", "more than one existing citing record matches; resolve identity before filing"
    elif text_size < 80:
        status, reason = "needs_review", "little or no extractable text; ai visual review or ocr is needed"
    elif pages > MAX_PAGES or text_size >= MAX_TEXT or extraction_errors:
        status, reason = "needs_review", "text extraction was bounded or incomplete; inspect the relevant pages before filing"
    return {"status": status, "reason": reason, "pages": pages, "metadata": metadata,
            "existing_citers": existing, "target_hints": targets,
            "readiness": {"stable": True, "complete": True, "encrypted": bool(reader.is_encrypted),
                          "text_truncated": pages > MAX_PAGES or text_size >= MAX_TEXT,
                          "text_extraction_errors": extraction_errors}}


def inspect_worker(path, tables, manifest, content_hash):
    # Bound malformed/expensive extraction without putting full text on disk.
    payload = json.dumps({"tables": tables, "manifest": manifest, "sha256": content_hash})
    result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--inspect", str(path)],
                            input=payload, capture_output=True, text=True, timeout=45)
    if result.returncode:
        message = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "pdf parsing failed"
        raise ValueError(message[:240])
    return json.loads(result.stdout)


def signature(path):
    value = path.lstat()
    return {"size": value.st_size, "mtime_ns": value.st_mtime_ns, "ctime_ns": value.st_ctime_ns,
            "device": value.st_dev, "inode": value.st_ino}


def safe_inbox_file(root, path):
    inbox = root / "inbox"
    try:
        relative = path.relative_to(inbox)
        if inbox.is_symlink() or path.is_symlink() or any(parent.is_symlink() for parent in path.parents if parent != root):
            return False
        return bool(relative.parts) and path.resolve().is_relative_to(inbox.resolve()) and stat.S_ISREG(path.lstat().st_mode)
    except (OSError, ValueError):
        return False


def pending_item(relative, state, reason, current):
    return {"id": "pending:" + sha256(relative.encode()).hexdigest(), "sha256": "", "paths": [relative],
            "size": current.get("size", 0), "pages": 0, "status": state, "reason": reason,
            "metadata": {}, "existing_citers": [], "target_hints": [],
            "readiness": {"stable": False, "complete": False, "encrypted": False}}


def atomic_json(path, value):
    if path.is_symlink():
        raise IntakeError("the intake queue must be a regular local file")
    fd, temporary = tempfile.mkstemp(prefix=".intake-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n"); stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def scan(root, min_age=15, now=None, parser=inspect_worker):
    root = Path(root).resolve()
    if (root / "catalog").is_symlink() or not (root / "catalog").is_dir():
        raise IntakeError("the library needs its own local catalog folder")
    queue_path = root / "catalog/intake.json"
    if queue_path.is_symlink():
        raise IntakeError("the intake queue must be a regular local file")
    with scan_lock(root):
        require_finished_transaction(root)
        tables, manifest, hashes = load_sources(root)
        review_hash = review_fingerprint(tables, manifest)
        previous = json.loads(queue_path.read_text(encoding="utf-8")) if queue_path.exists() else {}
        if previous and (not isinstance(previous, dict) or previous.get("schema_version") != SCHEMA):
            raise IntakeError("the saved intake queue has an unsupported format")
        cache = {path: entry for entry in previous.get("items", []) for path in entry["paths"]}
        # A stable rename or restore changes the file signature, not the review.
        reviewed = {row["sha256"]: row for row in previous.get("items", [])
                    if row.get("status") == "awaiting_info" and row.get("sha256")
                    and row.get("review_source_sha256") == review_hash}
        observations, items = {}, {}
        moment = time.time() if now is None else now
        # A rename may be observed before the destination is stable. Carry its
        # review separately: a waiting file has no proved identity or decision.
        deferred = {entry["item"]["sha256"]: entry
                    for entry in previous.get("waiting_reviews", [])
                    if entry["expires"] > moment
                    and entry["item"].get("review_source_sha256") == review_hash
                    and entry["item"].get("status") == "awaiting_info"}
        inbox = root / "inbox"
        if inbox.is_symlink():
            raise IntakeError("the inbox must be a real local folder")
        paths = sorted(path for path in inbox.rglob("*") if path.suffix.casefold() == ".pdf" and not path.name.startswith("._")) if inbox.exists() else []
        for path in paths:
            relative = path.relative_to(root).as_posix()
            try:
                current = signature(path)
            except OSError:
                continue  # A concurrent move is picked up by the next scan.
            observations[relative] = current
            if not safe_inbox_file(root, path):
                item = pending_item(relative, "needs_review", "symlink or non-regular pdf; use an ordinary file in the inbox", current)
            elif moment - current["mtime_ns"] / 1_000_000_000 < min_age:
                item = pending_item(relative, "waiting", "waiting for a stable completed file copy", current)
            elif current["size"] > MAX_BYTES:
                item = pending_item(relative, "needs_review", "pdf is larger than the 100 mb intake limit; inspect it manually", current)
            elif (((cache.get(relative, {}).get("status") != "awaiting_info"
                    and previous.get("source_workbook_sha256") == hashes["source_workbook_sha256"]
                    and previous.get("source_manifest_sha256") == hashes["source_manifest_sha256"])
                   or (cache.get(relative, {}).get("status") == "awaiting_info"
                       and cache.get(relative, {}).get("review_source_sha256") == review_hash))
                  and previous.get("observations", {}).get(relative) == current
                  and cache.get(relative, {}).get("status") not in (None, "waiting")):
                item = deepcopy(cache[relative]); item["paths"] = [relative]
            else:
                item = pending_item(relative, "needs_review", "pdf could not be read; keep the original for review", current)
                try:
                    with path.open("rb") as stream:
                        header = stream.read(8); stream.seek(max(0, current["size"] - 4096)); tail = stream.read()
                    if not header.startswith(b"%PDF-") or b"%%EOF" not in tail:
                        item.update(status="waiting", reason="pdf is incomplete or not a pdf; wait for copying to finish, or replace the damaged file")
                    else:
                        content_hash = digest(path)
                        item.update(id=content_hash, sha256=content_hash)
                        prior = reviewed.get(content_hash)
                        if not prior and content_hash in deferred:
                            prior = deferred[content_hash]["item"]
                        if prior:
                            item = deepcopy(prior)
                            item["paths"] = [relative]
                        else:
                            item.update(parser(path, tables, manifest, content_hash))
                    if signature(path) != current:
                        item = pending_item(relative, "waiting", "file changed during inspection; retry after copying finishes", current)
                except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                    item["reason"] = "pdf needs manual review: " + str(error).splitlines()[0][:240]
            existing = items.get(item["id"])
            if existing:
                existing["paths"] = sorted(set(existing["paths"] + item["paths"]))
            else:
                items[item["id"]] = item
        if source_hashes(root) != hashes:
            raise IntakeError("the workbook or pdf catalogue changed during intake; no queue was saved")
        value = {"schema_version": SCHEMA, **hashes, "review_source_sha256": review_hash,
                 "items": sorted(items.values(), key=lambda x: x["paths"][0]),
                 "observations": observations}
        waiting = {path for row in items.values() if row["status"] == "waiting"
                   for path in row["paths"]}
        if waiting:
            # Drop each decision once all possible destinations settle or leave.
            # The next scan still requires the exact digest and review context.
            for identifier, row in reviewed.items():
                if identifier not in items:
                    deferred[identifier] = {"item": row, "paths": sorted(waiting),
                                            "expires": moment + WAITING_REVIEW_SECONDS}
            retained = []
            for identifier, entry in deferred.items():
                paths_left = waiting.intersection(entry["paths"])
                if identifier not in items and paths_left:
                    retained.append({**entry, "paths": sorted(paths_left)})
            if retained:
                value["waiting_reviews"] = retained
        comparable = {k: v for k, v in previous.items() if k != "generated"}
        changed = value != comparable
        if changed:
            value["generated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            atomic_json(queue_path, value)
        else:
            value = previous
        summary = {"status": "changed" if changed else "unchanged", "items": len(value["items"]),
                   **{status: sum(x["status"] == status for x in value["items"])
                      for status in ("ready", "needs_review", "waiting", "duplicate", "awaiting_info")},
                   "queue_path": "catalog/intake.json"}
        summary["actionable"] = summary["ready"] + summary["needs_review"] + summary["duplicate"]
        return summary


def review(root, identifier, reason):
    root = Path(root).resolve()
    if not re.fullmatch(r"[a-f0-9]{64}", identifier) or not reason.strip():
        raise IntakeError("review needs an exact pdf sha256 and a reason")
    with scan_lock(root):
        require_finished_transaction(root)
        path = root / "catalog/intake.json"
        if path.is_symlink():
            raise IntakeError("the intake queue must be a regular local file")
        value = json.loads(path.read_text(encoding="utf-8"))
        hashes = source_hashes(root)
        if any(value.get(key) != expected for key, expected in hashes.items()):
            raise IntakeError("the intake sources changed; scan before recording a review")
        matches = [item for item in value["items"] if item.get("sha256") == identifier]
        if len(matches) != 1:
            raise IntakeError("the pdf is not uniquely present in the intake queue")
        item = matches[0]
        for name in item["paths"]:
            candidate = relative_target(root, name, inbox=True)
            if not safe_inbox_file(root, candidate) or digest(candidate) != identifier:
                raise IntakeError("the inbox pdf changed; scan before recording a review")
        item.update(status="awaiting_info", reason=reason.strip()[:1500],
                    review_source_sha256=value["review_source_sha256"],
                    reviewed_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        value["generated"] = item["reviewed_at"]
        atomic_json(path, value)
    return {"status": "awaiting_info", "sha256": identifier, "reason": item["reason"]}


def relative_target(root, name, inbox=False):
    if not isinstance(name, str) or not name or "\\" in name or "\x00" in name:
        raise IntakeError("invalid library-relative path")
    path = Path(name)
    if path.is_absolute() or any(part in (".", "..") for part in path.parts) or path.as_posix() != name:
        raise IntakeError("paths must stay inside the library")
    if inbox:
        allowed = len(path.parts) > 1 and path.parts[0] == "inbox" and path.suffix.casefold() == ".pdf"
    else:
        allowed = name in ("citation_tracker.xlsx", "catalog/pdf_files.json") or (
            len(path.parts) > 1 and path.parts[0] == "pdfs" and path.suffix == ".pdf" and name == name.lower())
    if not allowed:
        raise IntakeError("the install plan contains a path outside its permitted files")
    target = root / path
    for candidate in [target, *target.parents]:
        if candidate == root:
            break
        if candidate.is_symlink():
            raise IntakeError("symlinks are not allowed in install paths")
    if not target.resolve().is_relative_to(root):
        raise IntakeError("an install path escapes the library")
    return target


def check_current_hash(target, expected, message):
    try:
        mode = target.lstat().st_mode
    except FileNotFoundError:
        actual = None
    else:
        if not stat.S_ISREG(mode):
            raise TargetChanged(target, message)
        actual = digest(target)
    if actual != expected:
        raise TargetChanged(target, message)


def replace_bytes(source, target, expected, previous_hash):
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o644
    fd, temporary = tempfile.mkstemp(prefix=".citation-install-", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as output, source.open("rb") as incoming:
            shutil.copyfileobj(incoming, output, 1024 * 1024)
            output.flush(); os.fsync(output.fileno())
        if digest(Path(temporary)) != expected:
            raise IntakeError("a staged source changed during installation")
        os.chmod(temporary, mode)
        check_current_hash(target, previous_hash, "a target changed before replacement: " + target.name)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def validate_live(root):
    result = subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("validate_citation_tracker.py")), "--root", str(root)],
                            capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise IntakeError("installed validation failed: " + (result.stdout + result.stderr).strip()[-2000:])
    return result.stdout.strip()


def recover_transaction(root, locked=False):
    root = Path(root).resolve()
    if not locked:
        with scan_lock(root):
            return recover_transaction(root, locked=True)
    path = root / JOURNAL
    if path.is_symlink():
        raise IntakeError("the transaction journal must be an ordinary local file")
    if not path.exists():
        return {"status": "no_recovery_needed"}
    journal = json.loads(path.read_text(encoding="utf-8"))
    if journal.get("schema_version") != 1:
        raise IntakeError("the transaction journal has an unsupported format")
    recovery = Path(journal.get("recovery_path", ""))
    if (not recovery.is_absolute() or recovery.is_symlink()
            or recovery.resolve().is_relative_to(root) or not recovery.name.startswith(RECOVERY_PREFIX)):
        raise IntakeError("the transaction recovery location is invalid")
    # Older journals may refer to a session-specific temporary directory.
    parent = recovery.parent.resolve()
    if parent != RECOVERY_PARENT.resolve() and parent != Path(tempfile.gettempdir()).resolve():
        raise IntakeError("the transaction recovery location is invalid; for an older transaction, "
                          "retry with TMPDIR set to its original temporary directory")
    actions = []
    records = [(row, False) for row in journal["targets"]] + [(row, True) for row in journal["inbox"]]
    records.append((journal["log"], False))
    for row, is_inbox in records:
        if row["path"] == "catalog/import_log.jsonl":
            target = root / row["path"]
            if target.is_symlink() or (root / "catalog").is_symlink():
                raise IntakeError("the import log recovery path is invalid")
        else:
            target = relative_target(root, row["path"], inbox=is_inbox)
        current = digest(target) if target.is_file() else None
        allowed = {row["old_sha256"]}
        # A rejected replacement did not create the file, even if its bytes match the plan.
        if row["path"] != journal.get("unwritten_target"):
            allowed.add(row.get("new_sha256"))
        if is_inbox:
            allowed.add(None)
        if target.exists() and not target.is_file() or current not in allowed:
            raise IntakeError("recovery stopped to preserve a concurrent change: " + row["path"])
        old = row["old_sha256"]
        backup = None
        if current != old and old is not None:
            name = row.get("backup", "")
            if Path(name).name != name or not name:
                raise IntakeError("invalid recovery backup name")
            backup = recovery / name
            if backup.is_symlink() or not backup.is_file() or digest(backup) != old:
                raise IntakeError("a required recovery backup is missing or changed: " + row["path"])
        actions.append((target, current, old, backup))
    # Every current and recovery hash is checked before restoring any file.
    for target, current, old, backup in reversed(actions):
        if current == old:
            continue
        if old is None:
            check_current_hash(target, current, "a file changed during recovery: " + target.name)
            target.unlink()
        else:
            replace_bytes(backup, target, old, current)
    for name in sorted(journal.get("created_dirs", []), key=lambda p: len(Path(p).parts), reverse=True):
        candidate = root / name
        if not candidate.resolve().is_relative_to(root) or candidate.is_symlink():
            continue
        try:
            candidate.rmdir()
        except OSError:
            pass
    path.unlink()
    if recovery.exists():
        shutil.rmtree(recovery)
    return {"status": "recovered", "transaction_id": journal["transaction_id"]}


def install_plan(root, plan_path, validator=validate_live):
    """Commit an AI-reviewed staged plan; this function never authors a workbook."""
    root = Path(root).resolve()
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    if not isinstance(plan, dict) or plan.get("schema_version") != 1:
        raise IntakeError("the install plan must use schema_version 1")
    baseline, writes, removals, event = (plan.get(key) for key in ("baseline", "writes", "remove_inbox", "event"))
    if not isinstance(baseline, dict) or not isinstance(writes, list) or not isinstance(removals, list) or not isinstance(event, dict):
        raise IntakeError("the install plan needs baseline, writes, remove_inbox and event")
    if not {"citation_tracker.xlsx", "catalog/pdf_files.json"}.issubset(baseline):
        raise IntakeError("workbook and pdf catalogue baselines are required")
    transaction = sha256(json.dumps(plan, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    if (root / "catalog").is_symlink():
        raise IntakeError("the catalog must be a real local folder")
    with scan_lock(root):
        require_finished_transaction(root)
        targets, seen = [], set()
        for row in writes:
            if not isinstance(row, dict):
                raise IntakeError("invalid planned write")
            target = relative_target(root, row.get("target"))
            if row["target"] in seen:
                raise IntakeError("duplicate target in the install plan")
            seen.add(row["target"])
            source = Path(row.get("source", ""))
            expected = row.get("sha256", "")
            if not source.is_absolute() or source.is_symlink() or not source.is_file() or source.resolve().is_relative_to(root):
                raise IntakeError("staged sources must be ordinary files outside the library")
            if not re.fullmatch(r"[a-f0-9]{64}", expected) or digest(source) != expected:
                raise IntakeError("a staged source hash does not match the plan")
            if target.exists() and not target.is_file():
                raise IntakeError("a target is not an ordinary file")
            targets.append((row["target"], source, target, expected))
        remove_targets, remove_seen = [], set()
        for row in removals:
            if not isinstance(row, dict):
                raise IntakeError("invalid inbox removal")
            target = relative_target(root, row.get("path"), inbox=True)
            expected = row.get("sha256", "")
            if row["path"] in remove_seen or not re.fullmatch(r"[a-f0-9]{64}", expected):
                raise IntakeError("invalid or repeated inbox removal")
            remove_seen.add(row["path"])
            remove_targets.append((row["path"], target, expected))
        log_path = root / "catalog/import_log.jsonl"
        if log_path.is_symlink():
            raise IntakeError("the import log must be a regular local file")
        log_existed = log_path.exists()
        log_before = log_path.read_bytes() if log_existed else b""
        log_before_hash = sha256(log_before).hexdigest() if log_existed else None
        logged = any(json.loads(line).get("transaction_id") == transaction for line in log_before.splitlines() if line.strip())
        if logged:
            if all(target.is_file() and digest(target) == expected for _, _, target, expected in targets) and all(not target.exists() for _, target, _ in remove_targets):
                return {"status": "already_installed", "transaction_id": transaction, "writes": 0, "inbox_removed": 0}
            raise IntakeError("a previously installed plan no longer matches the library; do not replay it")
        for name, expected in baseline.items():
            target = relative_target(root, name)
            if not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected) or not target.is_file() or digest(target) != expected:
                raise IntakeError("a library baseline changed; restage the reviewed update")
        for name, _, target, _ in targets:
            if target.exists() and name not in baseline:
                raise IntakeError("target collision: an existing file has no reviewed baseline")
        for _, target, expected in remove_targets:
            if not safe_inbox_file(root, target) or digest(target) != expected:
                raise IntakeError("an inbox source changed; the original was retained")
        # Recovery must remain reachable from a fresh shell with a different TMPDIR.
        recovery_parent = RECOVERY_PARENT.resolve()
        if recovery_parent.is_relative_to(root):
            raise IntakeError("the recovery folder must be outside the citation library")
        recovery = Path(tempfile.mkdtemp(prefix=RECOVERY_PREFIX, dir=recovery_parent))
        backups, deleted, created_dirs = {}, [], []
        journal_path = root / JOURNAL
        try:
            def save_backup(target, expected):
                saved = recovery / (str(len(backups)) + ".recovery")
                shutil.copyfile(target, saved)
                if digest(saved) != expected:
                    raise IntakeError("a file changed while preparing its recovery copy: " + target.name)
                backups[target] = saved

            for name, _, target, _ in targets:
                if name in baseline:
                    save_backup(target, baseline[name])
            for _, target, expected in remove_targets:
                save_backup(target, expected)
            if log_existed:
                saved = recovery / "old-log"; saved.write_bytes(log_before); backups[log_path] = saved
            # Recheck all baselines after recovery copies, before the first mutation.
            if any(digest(relative_target(root, name)) != expected for name, expected in baseline.items()):
                raise IntakeError("a library baseline changed during preparation")
            record = {**event, "transaction_id": transaction,
                      "installed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            log_data = log_before + (b"\n" if log_before and not log_before.endswith(b"\n") else b"") + json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
            log_source = recovery / "new-log"; log_source.write_bytes(log_data)
            for _, _, target, _ in targets:
                missing = [p for p in target.parents if p != root and not p.exists()]
                created_dirs.extend(missing)
            def receipt(name, target, previous, expected):
                return {"path": name, "old_sha256": previous,
                        "new_sha256": expected, "backup": backups[target].name if target in backups else None}
            journal = {"schema_version": 1, "transaction_id": transaction, "recovery_path": str(recovery),
                       "targets": [receipt(name, target, baseline.get(name), expected)
                                   for name, _, target, expected in targets],
                       "inbox": [receipt(name, target, expected, None) for name, target, expected in remove_targets],
                       "log": receipt("catalog/import_log.jsonl", log_path, log_before_hash, sha256(log_data).hexdigest()),
                       "created_dirs": [directory.relative_to(root).as_posix() for directory in set(created_dirs)]}
            atomic_json(journal_path, journal)
            for name, source, target, expected in targets:
                replace_bytes(source, target, expected, baseline.get(name))
            validation = validator(root)
            retained = json.loads((root / "catalog/pdf_files.json").read_text(encoding="utf-8"))
            for _, source, expected in remove_targets:
                held = [relative_target(root, name) for entry in retained.get("files", [])
                        if entry.get("sha256") == expected for name in entry.get("paths", [])]
                if not any(path.is_file() and digest(path) == expected for path in held):
                    raise IntakeError("an inbox source has no identical retained catalogued pdf; original was retained")
            if any(not target.is_file() or digest(target) != expected for _, _, target, expected in targets):
                raise IntakeError("an installed target changed during validation")
            if (log_path.read_bytes() if log_path.exists() else b"") != log_before:
                raise IntakeError("the import log changed during installation")
            for _, target, expected in remove_targets:
                if not safe_inbox_file(root, target) or digest(target) != expected:
                    raise IntakeError("an inbox source changed after validation; no source was removed")
            replace_bytes(log_source, log_path, sha256(log_data).hexdigest(), log_before_hash)
            for _, target, expected in remove_targets:
                if digest(target) != expected:
                    raise IntakeError("an inbox source changed immediately before removal")
                target.unlink(); deleted.append(target)
            journal_path.unlink()
            shutil.rmtree(recovery)
            return {"status": "installed", "transaction_id": transaction, "writes": len(targets),
                    "inbox_removed": len(deleted), "validation": validation}
        except BaseException as error:
            if journal_path.exists():
                if isinstance(error, TargetChanged):
                    journal["unwritten_target"] = error.path.relative_to(root).as_posix()
                    atomic_json(journal_path, journal)
                    raise IntakeError(
                        f"installation stopped; {error}; recovery retained at {recovery}. "
                        "resolve the conflict and run --recover"
                    ) from error
                try:
                    recover_transaction(root, locked=True)
                except BaseException as recovery_error:
                    raise IntakeError(f"installation stopped; run --recover after resolving the conflict; recovery retained at {recovery}: {recovery_error}") from error
            elif recovery.exists():
                shutil.rmtree(recovery)
            raise IntakeError("installation rolled back; original inbox retained: " + (str(error) or type(error).__name__)) from error


def ensure_pdf_runtime():
    try:
        import pypdf  # noqa: F401
    except ImportError:
        raise IntakeError(
            "pdf reading requires pypdf. install the project dependencies with "
            "python3 -m pip install -r requirements.txt"
        ) from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--scan", action="store_true", help="prepare the current inbox queue")
    parser.add_argument("--quiet", action="store_true", help="emit nothing when no ai action is pending")
    parser.add_argument("--min-age", type=float, default=15, help="minimum stable file age in seconds")
    parser.add_argument("--review", metavar="SHA256", help="mark a checked pdf as awaiting more information")
    parser.add_argument("--reason", help="what information is needed for a reviewed pdf")
    parser.add_argument("--install-plan", type=Path, help="install an ai-reviewed staged update transaction")
    parser.add_argument("--recover", action="store_true", help="recover an interrupted intake transaction")
    parser.add_argument("--inspect", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.inspect:
            external_library(args.inspect.resolve().parent)
            ensure_pdf_runtime()
            payload = json.load(sys.stdin)
            result = inspect_pdf(args.inspect, payload["tables"], payload["manifest"], payload["sha256"])
            print(json.dumps(result, ensure_ascii=False)); return 0
        args.root = external_library(args.root)
        if args.min_age < 0:
            raise IntakeError("minimum stable file age cannot be negative")
        if sum(bool(value) for value in (args.scan, args.review, args.install_plan, args.recover)) > 1:
            raise IntakeError("choose one intake action")
        if args.install_plan:
            print(json.dumps(install_plan(args.root, args.install_plan), ensure_ascii=False)); return 0
        if args.recover:
            print(json.dumps(recover_transaction(args.root), ensure_ascii=False)); return 0
        if args.review:
            print(json.dumps(review(args.root, args.review, args.reason or ""), ensure_ascii=False)); return 0
        ensure_pdf_runtime()
        summary = scan(args.root, args.min_age)
        if not args.quiet or summary["actionable"]:
            print(json.dumps(summary, ensure_ascii=False))
        return 0
    except BusyError as error:
        if not args.quiet:
            print(json.dumps({"status": "busy", "reason": str(error)}))
        return 3
    except Exception as error:
        print(json.dumps({"status": "error", "reason": str(error)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
