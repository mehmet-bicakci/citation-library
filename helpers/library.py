
"""Refresh the local citation browser from the validated workbook and PDF catalogue."""
import sys
sys.dont_write_bytecode = True
import argparse
from hashlib import sha256
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path
from library_paths import external_library
import json
import os
import subprocess
import tempfile
from urllib.parse import unquote, urlsplit
import webbrowser
from zipfile import BadZipFile, ZipFile
from validate_citation_tracker import Workbook, TABLES, check_joins, check_counts, check_pdf_files


def excel_date(value):
    if not value:
        return ""
    return (datetime(1899, 12, 30) + timedelta(days=float(value))).strftime("%Y-%m-%d")


def source_links(root, source):
    """Expose web sources and files inside this library as separate links."""
    links = []
    for value in source.replace(" | ", "\n").splitlines():
        value = value.strip()
        if not value:
            continue
        parsed = urlsplit(value)
        if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
            links.append({"url": value, "local": False})
            continue
        if parsed.scheme not in ("", "file"):
            continue
        candidate = Path(unquote(parsed.path))
        candidate = candidate if candidate.is_absolute() else root / candidate
        try:
            relative = candidate.resolve().relative_to(root.resolve())
        except ValueError:
            continue
        if candidate.is_file():
            links.append({"url": relative.as_posix(), "fragment": parsed.fragment, "local": True})
    return links


def search_data(root):
    """Read optional collector results without changing the registered records."""
    path = root / "catalog/search_results.json"
    empty = {"schema_version": 1, "generated": "", "latest_run": {},
             "providers": [], "coverage": [], "candidates": [], "runs": []}
    if not path.exists():
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            raise ValueError("The automatic-search results have an unsupported format.")
        if "candidates" not in data:
            data["history_unavailable"] = True
        for key in ("providers", "coverage", "candidates", "runs"):
            if not isinstance(data.get(key, []), list):
                raise ValueError("The automatic-search results need a " + key + " list.")
            data.setdefault(key, [])
        if not isinstance(data.get("latest_run", {}), dict):
            raise ValueError("The latest automatic-search run has an unsupported format.")
        data.setdefault("latest_run", {})
        source_hash = data.get("source_workbook_sha256")
        if source_hash and source_hash != sha256((root / "citation_tracker.xlsx").read_bytes()).hexdigest():
            data["source_warning"] = "The workbook changed after search reconciliation. Ask AI to reconcile the saved search findings before reviewing new-link counts."
        for candidate in data["candidates"]:
            if not isinstance(candidate, dict):
                raise ValueError("The automatic-search results contain an invalid candidate.")
            candidate["local_pdf"] = False
            value = candidate.get("pdf_path", "")
            if not isinstance(value, str) or not value:
                continue
            local = root / value
            try:
                relative = local.resolve().relative_to(root.resolve())
            except ValueError:
                continue
            if relative.parts and relative.parts[0] in ("inbox", "pdfs") and local.is_file():
                candidate["pdf_path"] = relative.as_posix()
                candidate["local_pdf"] = True
        return data
    except (OSError, ValueError, TypeError) as error:
        empty["load_error"] = str(error)
        return empty


def notion_data(root, workbook_hash, manifest_hash, search_hash, searches):
    """Compare the last successful Notion sync with this local refresh."""
    result = {"page_url": "", "current": False, "last_synced_at": ""}
    try:
        config = json.loads((root / "catalog/search_config.json").read_text(encoding="utf-8"))
        settings = config.get("notion", {}) if isinstance(config, dict) else {}
        if not isinstance(settings, dict):
            return result
        value = settings.get("page_url", "")
        parsed = urlsplit(value) if isinstance(value, str) else None
        host = parsed.hostname.lower() if parsed and parsed.hostname else ""
        if not (parsed and parsed.scheme == "https" and not parsed.username and not parsed.password
                and (host in ("notion.so", "notion.com", "app.notion.com", "www.notion.so", "www.notion.com")
                     or host.endswith(".notion.site"))):
            return result
        result["page_url"] = value
        stamp = settings.get("last_synced_at")
        try:
            synced = datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
        except ValueError:
            synced = None
        if synced and synced.tzinfo:
            result["last_synced_at"] = stamp
        latest = searches.get("latest_run", {}).get("id")
        saved_run = settings.get("search_run_id")
        run_matches = (
            latest is None and saved_run is None
            or type(saved_run) in (int, str) and type(latest) in (int, str)
            and str(saved_run) == str(latest) and bool(str(latest).strip())
        )
        result["current"] = bool(
            settings.get("status") == "synced" and result["last_synced_at"]
            and settings.get("source_workbook_sha256") == workbook_hash
            and settings.get("source_manifest_sha256") == manifest_hash
            and settings.get("source_search_sha256") == search_hash and run_matches
        )
    except (OSError, ValueError, TypeError):
        pass
    return result


def intake_data(root, pending, history, workbook_hash, manifest_hash):
    """Describe the saved inbox scan; matches remain unverified hints."""
    result = {"enabled": False, "schedule_label": "", "last_scan": "",
              "scan_current": False, "items": [], "last_intake": None, "load_error": ""}
    try:
        config = json.loads((root / "catalog/search_config.json").read_text(encoding="utf-8"))
        settings = config.get("intake", {}) if isinstance(config, dict) else {}
        if isinstance(settings, dict):
            weekday = settings.get("weekday")
            hour, minute = settings.get("hour"), settings.get("minute", 0)
            zone = settings.get("time_zone")
            valid_schedule = (
                settings.get("schedule") == "weekly"
                and weekday in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
                and type(hour) is int and 0 <= hour <= 23
                and type(minute) is int and 0 <= minute <= 59
                and isinstance(zone, str) and bool(zone)
            )
            if valid_schedule and settings.get("enabled") is True:
                result["schedule_label"] = f"{weekday}s at {hour:02d}:{minute:02d} ({ZoneInfo(zone).key})"
                result["enabled"] = True
    except (OSError, ValueError, TypeError, ZoneInfoNotFoundError):
        pass
    result["last_intake"] = next((run for run in reversed(history)
        if any(word in (str(run.get("source", "")) + " " + str(run.get("scope", ""))).casefold()
               for word in ("inbox", "pdf intake", "autopilot"))), None)

    def clean(value, limit=600):
        return value[:limit] if isinstance(value, str) else ""

    def local_file(value):
        if not isinstance(value, str) or not value or chr(0) in value or chr(92) in value:
            return None
        parts = value.split("/")
        if parts[0] != "inbox" or any(part in ("", ".", "..") for part in parts):
            return None
        path = root / value
        try:
            path.resolve().relative_to(root.resolve())
            if not path.is_file() or path.is_symlink():
                return None
        except (OSError, ValueError, RuntimeError):
            return None
        return path

    queue, observations, by_path = {}, {}, {}
    queue_path = root / "catalog/intake.json"
    source_current = False
    try:
        queue = json.loads(queue_path.read_text(encoding="utf-8"))
        if not isinstance(queue, dict) or queue.get("schema_version") != 1:
            raise ValueError("unsupported inbox scan")
        if not isinstance(queue.get("items"), list) or not isinstance(queue.get("observations"), dict):
            raise ValueError("incomplete inbox scan")
        observations = queue["observations"]
        stamp = queue.get("generated")
        parsed = datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
        if parsed and parsed.tzinfo:
            result["last_scan"] = stamp
        source_current = bool(result["last_scan"]
            and queue.get("source_workbook_sha256") == workbook_hash
            and queue.get("source_manifest_sha256") == manifest_hash)
        for item in queue["items"]:
            if not isinstance(item, dict) or not isinstance(item.get("paths"), list):
                raise ValueError("unreadable inbox entry")
            for value in item["paths"]:
                if isinstance(value, str) and value not in by_path:
                    by_path[value] = item
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, OverflowError):
        result["load_error"] = "the saved inbox scan needs to be refreshed."
        source_current = False
        by_path = {}

    known_paths = {file.get("path") for file in pending}
    scan_paths = {value for value in by_path if local_file(value)}
    all_current = source_current and scan_paths == known_paths
    for file in pending:
        value = file.get("path")
        local = local_file(value)
        candidate = by_path.get(value)
        current = bool(source_current and candidate and local)
        if current:
            try:
                stat = local.stat()
                observed = observations.get(value, {})
                current = isinstance(observed, dict) and all(
                    observed.get(key) == actual for key, actual in (
                        ("size", stat.st_size), ("mtime_ns", stat.st_mtime_ns),
                        ("ctime_ns", stat.st_ctime_ns), ("device", stat.st_dev), ("inode", stat.st_ino)))
                digest = candidate.get("sha256")
                if current and candidate.get("status") != "waiting":
                    current = (isinstance(digest, str) and len(digest) == 64
                               and sha256(local.read_bytes()).hexdigest() == digest)
            except (OSError, ValueError, TypeError):
                current = False
        item = {"name": clean(file.get("name"), 300), "path": value if local else "",
                "current": current, "status": "waiting", "reason": "waiting for the next inbox scan",
                "pages": None, "metadata": {}, "existing_citers": [], "target_hints": []}
        if not local:
            item["status"] = "needs_review"
            item["reason"] = "this file needs a manual location check before it can be opened."
        elif candidate and not current:
            item["reason"] = "the file or library changed after this scan; refresh the inbox scan first."
        if current:
            status = candidate.get("status")
            item["status"] = status if status in ("ready", "needs_review", "waiting", "duplicate", "awaiting_info") else "needs_review"
            item["reason"] = clean(candidate.get("reason"))
            pages = candidate.get("pages")
            item["pages"] = pages if type(pages) is int and pages > 0 else None
            metadata = candidate.get("metadata", {})
            if isinstance(metadata, dict):
                item["metadata"] = {key: clean(metadata.get(key), 400) for key in ("title", "authors", "year", "doi")}
            existing = candidate.get("existing_citers", [])
            if isinstance(existing, list):
                item["existing_citers"] = [{"citer_id": clean(row.get("citer_id"), 20),
                    "reason": clean(row.get("reason"), 300)} for row in existing
                    if isinstance(row, dict) and isinstance(row.get("citer_id"), str)]
            hints = candidate.get("target_hints", [])
            if isinstance(hints, list):
                item["target_hints"] = [{"work_id": clean(row.get("work_id"), 20),
                    "reason": clean(row.get("reason"), 300),
                    "pdf_pages": [page for page in row.get("pdf_pages", []) if type(page) is int and page > 0][:30]
                        if isinstance(row.get("pdf_pages"), list) else []}
                    for row in hints if isinstance(row, dict) and isinstance(row.get("work_id"), str)]
        all_current = all_current and current
        result["items"].append(item)
    result["scan_current"] = bool(all_current)
    return result


def discovery_history(searches, links):
    """Match saved provider observations only to the same registered pair."""
    latest = searches.get("latest_search", searches.get("latest_run"))
    if (not isinstance(latest, dict) or type(latest.get("id")) is not int
            or (isinstance(latest.get("summary"), dict) and "imported_records" in latest["summary"])
            or not searches.get("source_workbook_sha256") or searches.get("source_warning")
            or searches.get("load_error") or searches.get("history_unavailable")
            or not isinstance(searches.get("candidates"), list)):
        return None

    providers = {"openalex", "semantic_scholar", "opencitations"}
    checked = {r["provider"] for r in searches.get("coverage", [])
               if isinstance(r, dict) and r.get("run_id") == latest["id"]
               and isinstance(r.get("work_id"), str) and r["work_id"]
               and isinstance(r.get("provider"), str) and r["provider"] in providers}
    if not checked:
        return None

    pairs = {(r["Citer_ID"], r["Cited_Work_ID"]): r["Link_ID"] for r in links}
    seen = {key: set() for key in pairs.values()}
    for row in searches["candidates"]:
        if not isinstance(row, dict) or not isinstance(row.get("observations"), list):
            return None
        for obs in row["observations"]:
            if not isinstance(obs, dict) or not isinstance(obs.get("provider"), str) or not obs["provider"]:
                return None
            provider = obs["provider"]
            if provider not in providers:
                continue
            work = obs.get("work_id")
            if not isinstance(work, str) or not work:
                return None
            checked.add(provider)
            citer = row.get("known_citer_id")
            if isinstance(citer, str) and (key := pairs.get((citer, work))):
                seen[key].add(provider)
    return {"providers": sorted(checked), "seen": {key: sorted(ids) for key, ids in seen.items()}}


def library_data(root):
    errors = []
    with ZipFile(root / "citation_tracker.xlsx") as archive:
        book = Workbook(archive)
        records = {name: book.records(name, errors) for name in TABLES}
        check_joins(records, errors)
        counts, _ = check_counts(book, records, errors)
        dashboard = book.grid(book.sheets["Dashboard"], errors)
    check_pdf_files(root, records, errors, dashboard)
    if errors:
        raise ValueError("\n".join(errors))
    manifest = json.loads((root / "catalog/pdf_files.json").read_text(encoding="utf-8"))
    works = []
    for work in records["My Works"].values():
        group = manifest["groups"].get(work["Work_ID"])
        works.append({
            "id": work["Work_ID"], "title": work["Title"],
            "year": work["Year"], "group": group or work["Title"] or work["Work_ID"],
            "doi": work["DOI"], "url": work["Canonical_URL"],
        })
    citations = []
    for citer in records["Citing Works"].values():
        incoming = []
        for link in records["Citation Links"].values():
            if link["Citer_ID"] != citer["Citer_ID"]:
                continue
            evidence = [
                {"id": proof["Evidence_ID"], "url": proof["Source_URL"],
                 "sources": source_links(root, proof["Source_URL"]),
                 "locator": proof["Locator"], "grade": proof["Evidence_Tier"],
                 "notes": proof["Evidence_Notes"],
                 "checked": excel_date(proof["Checked_On"])}
                for proof in records["Evidence"].values()
                if proof["Link_ID"] == link["Link_ID"]
            ]
            incoming.append({
                "id": link["Link_ID"], "work": link["Cited_Work_ID"],
                "grade": link["Verification"], "overlap": link["Author_Overlap"],
                "context": link["Citation_Context"], "primary": link["Primary_Evidence_ID"],
                "action": link["Next_Action"], "evidence": evidence,
            })
        files = [
            {"kind": entry["kind"], "format": entry.get("format", ""),
             "paths": entry["paths"], "notes": entry.get("notes", "")}
            for entry in manifest["files"] if entry.get("citer_id") == citer["Citer_ID"]
        ]
        retrieval = records["PDF Retrieval"].get(citer["Citer_ID"], {})
        citations.append({
            "id": citer["Citer_ID"], "title": citer["Title"],
            "authors": citer["Authors"], "year": citer["Year"],
            "doi": citer["DOI"], "url": citer["Canonical_URL"],
            "venue": citer["Venue"], "notes": citer["Metadata_Notes"],
            "links": incoming, "files": files,
            "status": retrieval.get("Download status", "Not recorded"),
            "pdf_url": retrieval.get("Direct PDF URL", ""),
        })
    queue = [
        {"id": row["Queue_ID"], "title": row["Candidate_Title"],
         "authors": row["Authors"], "year": row["Year"],
         "status": row["Status"], "work": row["Proposed_Work_ID"],
         "action": row["Required_Action"], "notes": row["Notes"]}
        for row in records["Review Queue"].values()
        if row["Status"] not in ("Resolved", "Excluded")
    ]
    pending = []
    for path in sorted((root / "inbox").rglob("*")):
        if path.is_file() and path.suffix.lower() == ".pdf":
            pending.append({"name": path.name, "path": path.relative_to(root).as_posix()})
    history = [
        {"id": row["Run_ID"], "date": excel_date(row["Checked_On"]),
         "source": row["Source"], "scope": row["Scope"],
         "result": row["Result_and_Metrics"], "limits": row["Limitations"]}
        for row in records["Check Log"].values()
    ]
    searches = search_data(root)
    return {
        "_source_records": records, "root": str(root),
        "generated": datetime.now().astimezone().isoformat(timespec="seconds"),
        "last_check": max((run["date"] for run in history), default=""),
        "counts": counts, "works": works, "citations": citations,
        "queue": queue, "pending": pending, "history": history[::-1],
        "search_data": searches,
        "discovery": discovery_history(searches, records["Citation Links"].values()),
        "intake": intake_data(root, pending, history,
            sha256((root / "citation_tracker.xlsx").read_bytes()).hexdigest(),
            sha256((root / "catalog/pdf_files.json").read_bytes()).hexdigest()),
    }


def refresh(root):
    root = external_library(root)
    before = sha256((root / "citation_tracker.xlsx").read_bytes()).hexdigest()
    manifest_before = sha256((root / "catalog/pdf_files.json").read_bytes()).hexdigest()
    search_path = root / "catalog/search_results.json"
    search_before = sha256(search_path.read_bytes()).hexdigest() if search_path.exists() else ""
    data = library_data(root)
    search_after = sha256(search_path.read_bytes()).hexdigest() if search_path.exists() else ""
    if before != sha256((root / "citation_tracker.xlsx").read_bytes()).hexdigest() or manifest_before != sha256((root / "catalog/pdf_files.json").read_bytes()).hexdigest() or search_before != search_after:
        raise ValueError("The workbook, catalogue or search results changed during refresh. Run the refresh again.")
    data["notion"] = notion_data(root, before, manifest_before, search_before, data["search_data"])
    source_records = data.pop("_source_records")
    snapshot = {
        "schema_version": 1,
        "generated": data["generated"],
        "source_workbook": "citation_tracker.xlsx",
        "source_sha256": before,
        "source_manifest_sha256": manifest_before,
        "tables": source_records,
    }
    helper = Path(__file__).resolve()
    project = helper.parent.parent
    data["project_root"] = str(project)
    guide = project / "README.md"
    data["guide_url"] = guide.as_uri() if guide.is_file() else ""
    template = helper.with_suffix(".html").read_text(encoding="utf-8")
    if template.count("__LIBRARY_DATA__") != 1:
        raise ValueError("The library template must contain one data placeholder.")
    embedded = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    html = template.replace("__LIBRARY_DATA__", embedded)
    target = root / "Library.html"
    with tempfile.NamedTemporaryFile("w", dir=root, prefix="library-refresh-", suffix=".tmp", encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(html)
    try:
        os.replace(temporary, target)
        if hasattr(os, "chflags"):
            import stat
            os.chflags(target, target.stat().st_flags & ~stat.UF_HIDDEN)
    finally:
        temporary.unlink(missing_ok=True)
    snapshot_path = root / "catalog/records.json"
    with tempfile.NamedTemporaryFile("w", dir=snapshot_path.parent, prefix="records-refresh-", suffix=".tmp", encoding="utf-8", delete=False) as stream:
        temporary_snapshot = Path(stream.name)
        json.dump(snapshot, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    try:
        os.replace(temporary_snapshot, snapshot_path)
    finally:
        temporary_snapshot.unlink(missing_ok=True)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--open", action="store_true", help="Open the refreshed library in the default browser.")
    args = parser.parse_args()
    try:
        target = refresh(args.root.resolve())
    except (OSError, ValueError, KeyError, IndexError, BadZipFile) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(f"Refreshed {target}")
    if args.open:
        if sys.platform == "darwin":
            subprocess.run(["open", str(target)], check=True)
        else:
            webbrowser.open(target.as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
