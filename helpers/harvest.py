#!/usr/bin/env python3
"""Collect source-reported incoming citations and openly offered PDFs for review.

The scholarly workbook remains authoritative. This program never edits it or
promotes an index result to a directly verified citation.
"""
import sys
sys.dont_write_bytecode = True
import argparse
import csv
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import ipaddress
import io
import json
import os
from pathlib import Path
from library_paths import external_library
import re
import socket
import sqlite3
import ssl
import tempfile
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit, unquote
from urllib.request import Request, build_opener, HTTPRedirectHandler, HTTPSHandler

LABELS = {"openalex": "OpenAlex", "semantic_scholar": "Semantic Scholar", "opencitations": "OpenCitations"}
HELD_RECEIPTS = ("downloaded", "duplicate", "duplicate_text")
DEFAULTS = {"schema_version": 1, "sources": list(LABELS), "max_pages": 20,
            "max_requests": 600, "run_seconds": 900, "request_timeout": 20,
            "max_pdfs": 25, "max_pdf_candidates": 50, "max_pdf_mb": 50, "request_interval": 1.1,
            "include_supplemental": True, "unpaywall_email": ""}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm(value):
    value = unicodedata.normalize("NFKD", str(value or "").casefold().replace("ı", "i"))
    return " ".join(re.sub(r"[^\w]+", " ", "".join(c for c in value if not unicodedata.combining(c))).split())


def doi(value):
    value = unquote(str(value or "")).strip().lower()
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value)
    value=value.rstrip(".,; ")
    return value if re.fullmatch(r"10\.\d{4,9}/\S+",value) else ""


def author_tokens(authors):
    # Author overlap corroborates an exact title and year; it never overrides DOI conflicts.
    result = set()
    for author in str(authors or "").split(";"):
        tokens = norm(author).split()
        if tokens:
            result.add(tokens[0] if "," in author else tokens[-1])
    return result


def strong_match(a, b):
    ad, bd = doi(a.get("doi", a.get("DOI", ""))), doi(b.get("doi", b.get("DOI", "")))
    if ad and bd:
        return ad == bd
    key = candidate_key(a)
    return key is not None and key == candidate_key(b)


def candidate_key(row):
    """Metadata-only joins need a complete matching byline, not one shared surname."""
    if (row.get("raw") or {}).get("is_authors_truncated"):
        return None
    title = norm(row.get("title", row.get("Title")))
    year = str(row.get("year", row.get("Year")) or "")
    if not title or not re.fullmatch(r"[0-9]{4}", year):
        return None
    authors = []
    for name in (row.get("authors", row.get("Authors")) or "").split(";"):
        if name.count(",") == 1:
            family, given = name.split(",")
            name = given + " " + family
        tokens = norm(name).split()
        if len(tokens) < 2 or not any(len(token) > 1 for token in tokens[:-1]):
            return None
        authors.append(tuple(tokens))
    return title, year, tuple(authors)


def ambiguous_candidates(store):
    """Separate candidates sharing a byline need an identifier or verified bytes."""
    seen, ambiguous = {}, set()
    for row in store.db.execute("SELECT id,title,authors,year FROM candidates WHERE id NOT IN (SELECT old_id FROM aliases)"):
        key = candidate_key(dict(row))
        if key is not None and key in seen:
            ambiguous.update((seen[key], row["id"]))
        elif key is not None:
            seen[key] = row["id"]
    return ambiguous


def compact_raw(provider, raw):
    """Keep source identity, citation proof and access metadata without topic/abstract caches."""
    if not isinstance(raw, dict):
        return raw
    def select(value, fields):
        return {key:value[key] for key in fields if key in value} if isinstance(value,dict) else value
    if provider == "openalex":
        kept = select(raw, ("id", "doi", "title", "display_name", "alternate_titles", "publication_year",
            "publication_date", "ids", "language", "type", "biblio", "parent_works", "child_works_count", "is_authors_truncated",
            "is_retracted", "is_pulled", "is_paratext", "referenced_works_count", "referenced_works",
            "cited_by_api_url", "created_date", "updated_date", "has_content", "content_urls"))
        if "authorships" in raw:
            kept["authorships"] = []
            for author in raw["authorships"] or []:
                item = select(author, ("author_position", "raw_author_name", "raw_orcid", "is_corresponding"))
                if isinstance(author,dict) and "author" in author:
                    item["author"] = select(author["author"], ("id", "display_name", "orcid", "observed_orcids"))
                kept["authorships"].append(item)
        def location(value):
            item = select(value, ("id", "doi", "is_oa", "landing_page_url", "pdf_url", "license", "license_id",
                "version", "is_accepted", "is_published", "raw_source_name", "raw_type"))
            if isinstance(value,dict) and "source" in value:
                item["source"] = select(value["source"], ("id", "display_name", "issn_l", "issn", "type",
                    "host_organization", "host_organization_name"))
            return item
        for key in ("primary_location", "best_oa_location"):
            if key in raw:kept[key] = location(raw[key])
        if "locations" in raw:kept["locations"] = [location(value) for value in raw["locations"] or []]
        if "open_access" in raw:
            kept["open_access"] = select(raw["open_access"], ("is_oa", "oa_status", "oa_url", "any_repository_has_fulltext"))
        return kept
    if provider == "semantic_scholar":
        kept = select(raw, ("paperId", "corpusId", "externalIds", "title", "year", "publicationDate",
            "publicationTypes", "venue", "journal", "url", "isOpenAccess", "openAccessPdf", "referenceCount"))
        if "authors" in raw:
            kept["authors"] = [select(author,("authorId", "name", "externalIds", "url")) for author in raw["authors"] or []]
        return kept
    if provider == "opencitations":
        return select(raw, ("oci", "citing", "cited", "creation", "timespan", "journal_sc", "author_sc"))
    if provider.startswith("import:"):
        return select(raw, ("title", "authors", "year", "doi", "url", "export_path", "export_sha256",
            "owner_assigned_work_id", "source_label", "not_independently_verified"))
    # Unknown provider formats are retained until their provenance contract is defined.
    return raw


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix="search-export-", suffix=".tmp", encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n"); stream.flush(); os.fsync(stream.fileno())
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class SearchError(Exception):
    def __init__(self, message, status="error"):
        super().__init__(message)
        self.status = status


class HTTPFailure(SearchError):
    def __init__(self, status, message=None):
        self.code = status
        super().__init__(message or f"HTTP {status}", "blocked" if status in (401, 403, 429) else "error")


def public_url(value):
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise SearchError("PDF URL is not a public HTTP(S) location")
    try:
        addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
        if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
            raise SearchError("PDF URL does not resolve exclusively to public addresses")
    except socket.gaierror:
        raise SearchError("PDF host could not be resolved")
    return value


class MetadataRedirects(HTTPRedirectHandler):
    """Keep provider credentials on the original HTTPS origin across every hop."""
    @staticmethod
    def origin(url):
        try:
            target = urlsplit(url)
            port = target.port
        except ValueError:
            raise SearchError("Invalid metadata redirect destination") from None
        if target.scheme != "https" or not target.hostname or target.username is not None:
            raise SearchError("Metadata redirects require HTTPS without user information")
        return target.hostname, 443 if port is None else port

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self.origin(req.full_url) != self.origin(newurl):
            raise SearchError("Metadata redirect crossed the provider origin")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class PublicRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Client:
    def __init__(self, config):
        self.config = config; self.started = time.monotonic(); self.calls = 0; self.last = {}
        context=ssl.create_default_context()
        # Some Mac Python installations have no bundled CA file. Add system roots
        # while retaining certificate/hostname verification and configured roots.
        if not os.environ.get("SSL_CERT_FILE") and Path("/etc/ssl/cert.pem").is_file():
            context.load_verify_locations("/etc/ssl/cert.pem")
        self.opener = build_opener(HTTPSHandler(context=context), MetadataRedirects())
        self.pdf_opener = build_opener(HTTPSHandler(context=context), PublicRedirects())

    def remaining(self):
        return self.config["run_seconds"] - (time.monotonic() - self.started)

    def before(self, provider):
        if self.calls >= self.config["max_requests"] or self.remaining() <= 0:
            raise SearchError("Configured run budget reached; remaining coverage was not searched", "partial")
        delay = self.config["request_interval"] - (time.monotonic() - self.last.get(provider, 0))
        if delay > 0:
            time.sleep(min(delay, max(0, self.remaining())))
        self.calls += 1; self.last[provider] = time.monotonic()

    def json(self, provider, url, params=None, headers=None):
        self.before(provider)
        if params:
            url += ("&" if "?" in url else "?") + urlencode({k:v for k,v in params.items() if v is not None})
        request = Request(url, headers={"User-Agent":"citedwhere/1.0", "Accept":"application/json", **(headers or {})})
        try:
            with self.opener.open(request, timeout=min(self.config["request_timeout"], max(1, self.remaining()))) as response:
                data = response.read(20 * 1024 * 1024 + 1)
                if len(data) > 20 * 1024 * 1024:
                    raise SearchError("Metadata response exceeded the size limit", "partial")
                return json.loads(data)
        except HTTPError as error:
            raise HTTPFailure(error.code) from None
        except (URLError, TimeoutError, OSError, ValueError):
            raise SearchError("Metadata service unavailable or returned invalid JSON") from None

    def pdf(self, url):
        public_url(url); self.before("pdf")
        request = Request(url, headers={"User-Agent":"citedwhere/1.0", "Accept":"application/pdf"})
        limit = int(self.config["max_pdf_mb"] * 1024 * 1024)
        try:
            with self.pdf_opener.open(request, timeout=min(self.config["request_timeout"], max(1,self.remaining()))) as response:
                public_url(response.geturl())
                length = response.headers.get("Content-Length", "")
                if length.isdigit() and int(length) > limit:
                    raise SearchError("PDF exceeds configured size limit")
                chunks = []; size = 0
                while True:
                    if self.remaining()<=0:raise SearchError("Configured run budget reached during PDF download","partial")
                    block = response.read(min(128 * 1024, limit + 1 - size))
                    if not block: break
                    chunks.append(block); size += len(block)
                    if size > limit: raise SearchError("PDF exceeds configured size limit")
                content = b"".join(chunks)
                if not content.lstrip()[:8].startswith(b"%PDF-") or b"%%EOF" not in content[-4096:] or len(content) < 100:
                    raise SearchError("Response is not a complete PDF; no file saved")
                return content, response.geturl()
        except HTTPError as error:
            raise HTTPFailure(error.code) from None
        except URLError as error:
            if isinstance(error.reason, ssl.SSLCertVerificationError):
                raise SearchError("PDF connection failed TLS certificate verification") from None
            raise SearchError("PDF could not be downloaded") from None
        except (TimeoutError, OSError):
            raise SearchError("PDF could not be downloaded") from None


def openalex_paper(row):
    authors = "; ".join(a.get("author",{}).get("display_name","") for a in row.get("authorships",[]))
    locations = [row.get("best_oa_location"), row.get("primary_location"), *row.get("locations",[])]
    pdfs = [loc["pdf_url"] for loc in locations if loc and loc.get("is_oa") and loc.get("pdf_url")]
    return {"title":row.get("title") or row.get("display_name") or "", "authors":authors,
            "year":str(row.get("publication_year") or ""), "doi":doi(row.get("doi")),
            "url":row.get("doi") or row.get("id", ""), "provider_id":row.get("id", ""),
            "pdf_urls":list(dict.fromkeys(pdfs)), "raw":row}


def semantic_paper(row):
    return {"title":row.get("title", ""), "authors":"; ".join(a.get("name","") for a in row.get("authors",[])),
            "year":str(row.get("year") or ""), "doi":doi(row.get("externalIds",{}).get("DOI")),
            "url":row.get("url", ""), "provider_id":row.get("paperId", ""),
            "pdf_urls":[row["openAccessPdf"]["url"]] if row.get("openAccessPdf",{} ) and row["openAccessPdf"].get("url") else [], "raw":row}


class Provider:
    def __init__(self, name, client, config):
        self.name=name; self.client=client; self.config=config; self.blocked=None
        self.headers={}; self.params={}
        if name=="openalex" and os.environ.get("OPENALEX_API_KEY"):
            self.params["api_key"]=os.environ["OPENALEX_API_KEY"]
        if name=="semantic_scholar" and os.environ.get("SEMANTIC_SCHOLAR_API_KEY"):
            self.headers["x-api-key"]=os.environ["SEMANTIC_SCHOLAR_API_KEY"]
        if name=="opencitations" and os.environ.get("OPENCITATIONS_TOKEN"):
            self.headers["authorization"]=os.environ["OPENCITATIONS_TOKEN"]

    def get(self, url, params=None):
        if self.blocked: raise SearchError(self.blocked,"blocked")
        try:
            return self.client.json(self.name,url,{**self.params,**(params or {})},self.headers)
        except HTTPFailure as error:
            if error.code in (401,403,429): self.blocked=f"HTTP {error.code}; provider paused for this run"
            raise

    def resolve(self, work):
        identifier=doi(work.get("DOI")); target={"title":work["Title"],"authors":work["Authors"],"year":str(work["Year"]),"doi":identifier}
        override=self.config.get("target_overrides",{}).get(work["Work_ID"],{}).get(self.name)
        if override:return override
        if not identifier and any(token in norm(work.get("Output_Type", "")) for token in ("keynote","presentation","poster","conference","talk")):
            raise SearchError("Non-DOI presentation requires a verified provider-ID override; same-title journal versions are distinct works","needs_review")
        if self.name=="opencitations":
            return identifier or None
        if self.name=="openalex":
            if identifier:
                try: row=self.get("https://api.openalex.org/works/https://doi.org/"+quote(identifier,safe=""))
                except HTTPFailure as error:
                    if error.code==404:return None
                    raise
                record=openalex_paper(row)
                if doi(record["doi"])!=identifier: raise SearchError("DOI lookup returned a different work", "needs_review")
                return row["id"]
            rows=[openalex_paper(r) for r in self.get("https://api.openalex.org/works",{"search":work["Title"],"per_page":25}).get("results",[])]
        else:
            fields="title,authors,year,externalIds,url,openAccessPdf"
            if identifier:
                try: row=self.get("https://api.semanticscholar.org/graph/v1/paper/DOI:"+quote(identifier,safe=""),{"fields":fields})
                except HTTPFailure as error:
                    if error.code==404:return None
                    raise
                record=semantic_paper(row)
                if doi(record["doi"])!=identifier: raise SearchError("DOI lookup returned a different work", "needs_review")
                return row["paperId"]
            rows=[semantic_paper(r) for r in self.get("https://api.semanticscholar.org/graph/v1/paper/search",{"query":work["Title"],"limit":25,"fields":fields}).get("data",[])]
        possible = [r for r in rows if norm(r["title"]) == norm(target["title"])
                    and r["year"] == target["year"]]
        if not possible:
            return None
        identifiers = {r["provider_id"] for r in possible if strong_match(target, r)}
        if len(identifiers) != 1 or not all(identifiers):
            raise SearchError("Title and year match but no unique complete byline confirms the target",
                              "needs_review")
        return identifiers.pop()

    def citations(self, identifier):
        if self.name=="opencitations":
            rows=self.get("https://api.opencitations.net/index/v2/citations/doi:"+quote(identifier,safe=""))
            if not isinstance(rows,list):raise SearchError("Unexpected OpenCitations response shape","partial")
            for row in rows:
                citing=row.get("citing","")
                stable=re.search(r"(?:^|\s)(omid:\S+)",citing)
                provider_id=stable.group(1) if stable else citing
                match=re.search(r"(?:^|\s)doi:(\S+)",citing)
                citing_doi=doi(match.group(1) if match else citing if citing.startswith("10.") else "")
                if citing_doi:
                    yield {"title":"", "authors":"", "year":str(row.get("creation", ""))[:4],"doi":citing_doi,
                           "url":"https://doi.org/"+citing_doi,"provider_id":provider_id,"pdf_urls":[],"raw":row}
                else:
                    yield {"title":"", "authors":"", "year":str(row.get("creation", ""))[:4],"doi":"",
                           "url":"https://opencitations.net/", "provider_id":provider_id,"pdf_urls":[],"raw":row}
            return
        offset=0
        seen_ids = set()
        expected = None
        for page in range(1,self.config["max_pages"]+1):
            if self.name=="openalex":
                payload=self.get("https://api.openalex.org/works",{"filter":"cites:"+identifier.rsplit("/",1)[-1],"per_page":100,"page":page})
                if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
                    raise SearchError("Unexpected OpenAlex response shape", "partial")
                rows = payload["results"]
                meta = payload.get("meta")
                total = meta.get("count") if isinstance(meta, dict) else None
                # Save usable rows even when the reported total or page is inconsistent.
                for row in rows:
                    key = row.get("id") if isinstance(row, dict) else None
                    if not isinstance(key, str) or not key.strip() or key in seen_ids:
                        continue
                    seen_ids.add(key)
                    yield openalex_paper(row)
                if type(total) is not int or total < 0 or (expected is not None and total != expected):
                    raise SearchError("OpenAlex result total is missing or changed during paging", "partial")
                expected = total
                if len(seen_ids) != min(page * 100, total) or len(rows) != min(100, total - (page - 1) * 100):
                    raise SearchError(f"OpenAlex returned {len(seen_ids)} distinct works for {total} reported results on page {page}", "partial")
                if len(seen_ids) == total:
                    return
            else:
                payload=self.get("https://api.semanticscholar.org/graph/v1/paper/"+quote(identifier,safe="")+"/citations",{"fields":"title,authors,year,externalIds,url,openAccessPdf","limit":100,"offset":offset})
                if "data" not in payload:raise SearchError("Unexpected Semantic Scholar response shape","partial")
                rows=payload.get("data",[])
                for row in rows:
                    if row.get("citingPaper"):yield semantic_paper(row["citingPaper"])
                if "next" not in payload or payload["next"] is None:return
                next_offset=int(payload["next"])
                if next_offset<=offset:raise SearchError("Provider returned a non-advancing pagination offset","partial")
                offset=next_offset
        raise SearchError("Configured pagination limit reached; coverage is incomplete","partial")


SCHEMA="""
CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY,started TEXT NOT NULL,completed TEXT,status TEXT,summary TEXT);
CREATE TABLE IF NOT EXISTS coverage(run_id INTEGER,provider TEXT,work_id TEXT,status TEXT,count INTEGER,message TEXT,PRIMARY KEY(run_id,provider,work_id));
CREATE TABLE IF NOT EXISTS targets(provider TEXT,work_id TEXT,fingerprint TEXT,identifier TEXT,checked TEXT,PRIMARY KEY(provider,work_id));
CREATE TABLE IF NOT EXISTS candidates(id INTEGER PRIMARY KEY,doi TEXT NOT NULL DEFAULT '',title TEXT,authors TEXT,year TEXT,url TEXT,pdf_urls TEXT,first_seen TEXT,last_seen TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS unique_doi ON candidates(doi) WHERE doi<>'';
CREATE TABLE IF NOT EXISTS observations(candidate_id INTEGER,work_id TEXT,provider TEXT,provider_id TEXT,first_seen TEXT,last_seen TEXT,raw TEXT,PRIMARY KEY(candidate_id,work_id,provider));
CREATE TABLE IF NOT EXISTS pdfs(candidate_id INTEGER,url TEXT,final_url TEXT,checked TEXT,status TEXT,path TEXT,sha256 TEXT,message TEXT,PRIMARY KEY(candidate_id,url));
CREATE TABLE IF NOT EXISTS dispositions(candidate_id INTEGER,work_id TEXT,status TEXT,reason TEXT,checked TEXT,PRIMARY KEY(candidate_id,work_id));
CREATE TABLE IF NOT EXISTS imports(id INTEGER PRIMARY KEY,run_id INTEGER,path TEXT,sha256 TEXT,source_label TEXT,work_id TEXT,record_count INTEGER,checked TEXT);
CREATE TABLE IF NOT EXISTS aliases(old_id INTEGER PRIMARY KEY,new_id INTEGER NOT NULL);
"""


def load_sources(root):
    root=external_library(root)
    workbook=root/"citation_tracker.xlsx"; manifest_path=root/"catalog/pdf_files.json"
    digest=sha256(workbook.read_bytes()).hexdigest(); manifest_digest=sha256(manifest_path.read_bytes()).hexdigest()
    try:
        from validate_citation_tracker import Workbook,TABLES
        from zipfile import ZipFile
        errors=[]
        with ZipFile(workbook) as archive:
            book=Workbook(archive); tables={name:book.records(name,errors) for name in TABLES}
        if errors:raise SearchError("Canonical workbook tables did not validate")
    except ImportError:
        snapshot=json.loads((root/"catalog/records.json").read_text())
        if snapshot["source_sha256"]!=digest:raise SearchError("Refresh the library before searching; workbook snapshot is stale")
        tables=snapshot["tables"]
    return tables,json.loads(manifest_path.read_text()),(digest,manifest_digest)


def check_sources(root,fingerprints):
    current=(sha256((root/"citation_tracker.xlsx").read_bytes()).hexdigest(),sha256((root/"catalog/pdf_files.json").read_bytes()).hexdigest())
    if current!=fingerprints:raise SearchError("Workbook or PDF catalogue changed during search; stop and rerun")


@contextmanager
def run_lock(root):
    # flock is released by the OS after crashes; the visible lock file has no stale-PID trap.
    import fcntl
    root=external_library(root)
    path=root/"catalog/search.lock"; path.parent.mkdir(parents=True,exist_ok=True)
    with path.open("a+") as stream:
        try:fcntl.flock(stream.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise SearchError("Another citation search is running") from None
        stream.seek(0);stream.truncate();stream.write(str(os.getpid()));stream.flush()
        try:yield
        finally:fcntl.flock(stream.fileno(),fcntl.LOCK_UN)


class Store:
    def __init__(self,path,recover_interrupted=True):
        self.db=sqlite3.connect(path);self.db.row_factory=sqlite3.Row;self.db.executescript(SCHEMA)
        if recover_interrupted:
            self.db.execute("UPDATE runs SET status='interrupted',completed=? WHERE completed IS NULL",(now(),))
        self.db.commit()

    def merge(self,old_id,new_id):
        """Converging provider ID + DOI proves identity; retain an ID redirect."""
        if old_id==new_id:return
        for row in self.db.execute("SELECT * FROM observations WHERE candidate_id=?",(old_id,)).fetchall():
            self.db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?) ON CONFLICT(candidate_id,work_id,provider) DO UPDATE SET first_seen=MIN(first_seen,excluded.first_seen),last_seen=MAX(last_seen,excluded.last_seen)",(new_id,row["work_id"],row["provider"],row["provider_id"],row["first_seen"],row["last_seen"],row["raw"]))
        self.db.execute("DELETE FROM observations WHERE candidate_id=?",(old_id,))
        for row in self.db.execute("SELECT * FROM pdfs WHERE candidate_id=?",(old_id,)).fetchall():
            current=self.db.execute("SELECT * FROM pdfs WHERE candidate_id=? AND url=?",(new_id,row["url"])).fetchone()
            quality=lambda receipt:(receipt["status"] in HELD_RECEIPTS,receipt["checked"])
            if current is None or quality(row)>quality(current):
                self.db.execute("INSERT OR REPLACE INTO pdfs VALUES(?,?,?,?,?,?,?,?)",(new_id,row["url"],row["final_url"],row["checked"],row["status"],row["path"],row["sha256"],row["message"]))
        self.db.execute("DELETE FROM pdfs WHERE candidate_id=?",(old_id,))
        for row in self.db.execute("SELECT * FROM dispositions WHERE candidate_id=?",(old_id,)).fetchall():
            current=self.db.execute("SELECT checked FROM dispositions WHERE candidate_id=? AND work_id=?",(new_id,row["work_id"])).fetchone()
            if current is None or row["checked"]>current["checked"]:
                self.db.execute("INSERT OR REPLACE INTO dispositions VALUES(?,?,?,?,?)",(new_id,row["work_id"],row["status"],row["reason"],row["checked"]))
        self.db.execute("DELETE FROM dispositions WHERE candidate_id=?",(old_id,))
        old=self.db.execute("SELECT * FROM candidates WHERE id=?",(old_id,)).fetchone();new=self.db.execute("SELECT * FROM candidates WHERE id=?",(new_id,)).fetchone()
        urls=list(dict.fromkeys(json.loads(old["pdf_urls"])+json.loads(new["pdf_urls"])))
        self.db.execute("UPDATE candidates SET first_seen=MIN(first_seen,?),last_seen=MAX(last_seen,?),pdf_urls=? WHERE id=?",(old["first_seen"],old["last_seen"],json.dumps(urls),new_id))
        self.db.execute("UPDATE aliases SET new_id=? WHERE new_id=?",(new_id,old_id))
        self.db.execute("INSERT OR REPLACE INTO aliases VALUES(?,?)",(old_id,new_id))

    def add(self,paper,work_id,provider,stamp):
        existing=None
        if paper["doi"]:existing=self.db.execute("SELECT * FROM candidates WHERE doi=?",(doi(paper["doi"]),)).fetchone()
        if paper["provider_id"]:
            matches=self.db.execute("SELECT DISTINCT c.* FROM candidates c JOIN observations o ON c.id=o.candidate_id WHERE o.provider=? AND o.provider_id=?",(provider,paper["provider_id"])).fetchall()
            if len(matches)==1 and not (paper["doi"] and matches[0]["doi"] and paper["doi"]!=matches[0]["doi"]):
                if existing and existing["id"]!=matches[0]["id"]:
                    self.merge(matches[0]["id"],existing["id"])
                    existing=self.db.execute("SELECT * FROM candidates WHERE id=?",(existing["id"],)).fetchone()
                elif existing is None:existing=matches[0]
        if existing is None and paper["title"]:
            key = candidate_key(paper)
            if key is not None:
                matches = [row for row in self.db.execute(
                    "SELECT * FROM candidates WHERE id NOT IN (SELECT old_id FROM aliases)")
                    if candidate_key(dict(row)) == key]
                # Count every version first. A conflicting DOI cannot make an
                # otherwise ambiguous metadata-only match unique.
                if len(matches) == 1 and not (paper["doi"] and matches[0]["doi"]):
                    # Distinct native IDs can be separate versions even with identical metadata.
                    # Import IDs are derived from text and are not native provider IDs.
                    conflict = provider in LABELS and paper["provider_id"] and self.db.execute(
                        "SELECT 1 FROM observations WHERE candidate_id=? AND provider=? "
                        "AND provider_id<>'' AND provider_id<>? LIMIT 1",
                        (matches[0]["id"], provider, paper["provider_id"])).fetchone()
                    if not conflict:
                        existing = matches[0]
        if existing:
            cid=existing["id"]
            urls=list(dict.fromkeys(json.loads(existing["pdf_urls"])+paper["pdf_urls"]))
            self.db.execute("UPDATE candidates SET doi=?,title=?,authors=?,year=?,url=?,pdf_urls=?,last_seen=? WHERE id=?",
                (paper["doi"] or existing["doi"],paper["title"] or existing["title"],paper["authors"] or existing["authors"],paper["year"] or existing["year"],paper["url"] or existing["url"],json.dumps(urls),stamp,cid))
        else:
            cursor=self.db.execute("INSERT INTO candidates(doi,title,authors,year,url,pdf_urls,first_seen,last_seen) VALUES(?,?,?,?,?,?,?,?)",(paper["doi"],paper["title"],paper["authors"],paper["year"],paper["url"],json.dumps(paper["pdf_urls"]),stamp,stamp));cid=cursor.lastrowid
        self.db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?) ON CONFLICT(candidate_id,work_id,provider) DO UPDATE SET provider_id=excluded.provider_id,last_seen=excluded.last_seen,raw=excluded.raw",(cid,work_id,provider,paper["provider_id"],stamp,stamp,json.dumps(compact_raw(provider,paper["raw"]),ensure_ascii=False,separators=(',',':'))))
        self.db.commit();return cid


def crossref(client,paper):
    if paper["title"] or not paper["doi"]:return paper
    try:row=client.json("crossref","https://api.crossref.org/works/"+quote(paper["doi"],safe=""))["message"]
    except SearchError:return paper
    if doi(row.get("DOI"))!=paper["doi"]:return paper
    paper=dict(paper);paper["title"]=(row.get("title") or [""])[0]
    paper["authors"]="; ".join(" ".join(filter(None,[a.get("given"),a.get("family")])) for a in row.get("author",[]))
    dates=row.get("published",{}).get("date-parts",[[]])[0]
    if dates:paper["year"]=str(dates[0])
    paper["metadata_source"]="Crossref"
    return paper


def known_citer(paper,tables,ambiguous=()):
    identifier=doi(paper.get("doi",paper.get("DOI","")))
    if identifier:
        # Only explicit registered identifier fields establish a DOI alias.
        # A sentence such as "Possible republication DOI... pending review"
        # is deliberately not parsed as an assessed identity decision.
        exact=[]
        for row in tables["Citing Works"].values():
            identifiers={doi(row.get("DOI",""))}
            identifiers.update(doi(part.strip()) for part in re.split(r"[;|\n]",row.get("Alternate_ID","") or ""))
            if identifier in identifiers:exact.append(row["Citer_ID"])
        if exact:return exact[0] if len(exact)==1 else ""
    key = candidate_key(paper)
    if key is None or paper.get("id") in ambiguous:
        return ""
    matches = [row for row in tables["Citing Works"].values() if candidate_key(row) == key]
    if len(matches) != 1 or (identifier and doi(matches[0].get("DOI"))):
        return ""
    return matches[0]["Citer_ID"]


def receipt_citer(receipts,manifest,tables):
    """Resolve exact held bytes when an index supplies translated/stale metadata.

    A successful receipt is necessary: a failed attempt's suggested URL or path
    is not identity evidence. Ambiguous catalogue assignments remain unresolved.
    """
    hashes={receipt["sha256"] for receipt in receipts
            if receipt["status"] in HELD_RECEIPTS and receipt.get("sha256")}
    matches={entry.get("citer_id") for entry in manifest["files"]
             if entry.get("sha256") in hashes and entry.get("citer_id") in tables["Citing Works"]}
    return next(iter(matches)) if len(matches)==1 else ""


def filename(paper):
    first=paper["authors"].split(";")[0].strip()
    surname=first.split(",")[0].strip() if "," in first else first.split()[-1] if first else "unknown author"
    title=paper["title"] or paper["doi"] or "untitled"
    stem=re.sub(r"[\x00-\x1f/\\:*?\"<>|]"," ",f"{paper['year'] or 'undated'} - {surname} - {title}")
    stem=unicodedata.normalize("NFC"," ".join(stem.split()).strip(". ").lower())
    while len((stem+".pdf").encode("utf-8"))>235:
        stem=stem.rsplit(" ",1)[0] if " " in stem else stem[:-1]
    return stem+".pdf"


def download_pdfs(root,store,client,config,tables,manifest,fingerprints):
    ambiguous = ambiguous_candidates(store)
    count=0;attempts=0;checked=0
    knownhashes = {}
    fullids = set()
    for entry in manifest["files"]:
        held = next((path for path in entry["paths"] if (root / path).is_file()), None)
        if held:
            knownhashes[entry["sha256"]] = held
            if entry["kind"] == "full_text":
                fullids.add(entry.get("citer_id"))
    for path in (root/"inbox").rglob("*.pdf"):
        knownhashes.setdefault(sha256(path.read_bytes()).hexdigest(),path.relative_to(root).as_posix())
    rows=store.db.execute("SELECT * FROM candidates WHERE id NOT IN (SELECT old_id FROM aliases)").fetchall()
    # Try explicit open PDF links before spending the lookup budget on DOI-only rows.
    queue=sorted(((row,json.loads(row["pdf_urls"])) for row in rows),key=lambda item:(not item[1],item[0]["id"]))
    email=os.environ.get("UNPAYWALL_EMAIL") or config.get("unpaywall_email","")
    for row, urls in queue:
        if count>=config["max_pdfs"] or checked>=config.get("max_pdf_candidates",DEFAULTS["max_pdf_candidates"]) or client.remaining()<=0:
            break
        paper=dict(row);known=known_citer(paper,tables,ambiguous)
        if known in fullids:continue
        targets={r[0] for r in store.db.execute("SELECT DISTINCT work_id FROM observations WHERE candidate_id=?",(row["id"],))}
        excluded={r[0] for r in store.db.execute("SELECT work_id FROM dispositions WHERE candidate_id=? AND status='excluded'",(row["id"],))}
        if targets and targets<=excluded:continue
        receipts = [
            dict(receipt) for receipt in store.db.execute(
                "SELECT path, sha256, status FROM pdfs WHERE candidate_id=? AND status IN (?,?,?)",
                (row["id"], *HELD_RECEIPTS),
            )
        ]
        if any((root / receipt["path"]).is_file() for receipt in receipts):
            continue
        # A search index may describe the journal article while its downloaded
        # bytes identify the reviewed repository copy now held under pdfs/.
        if not known and receipt_citer(receipts, manifest, tables) in fullids:
            continue
        if not urls and not (email and row["doi"]):
            continue
        checked+=1
        if not urls:
            try:
                oa=client.json("unpaywall","https://api.unpaywall.org/v2/"+quote(row["doi"],safe=""),{"email":email})
                locations=[oa.get("best_oa_location"),*oa.get("oa_locations",[])]
                urls=list(dict.fromkeys(loc["url_for_pdf"] for loc in locations if loc and loc.get("url_for_pdf")))
            except SearchError:pass
        if not urls:continue
        attempts+=1
        for url in urls[:3]:
            if urlsplit(url).scheme not in ("http","https"):continue
            stamp=now();status="error";relative="";digest="";final="";message=""
            try:
                content,final=client.pdf(url);digest=sha256(content).hexdigest()
                check_sources(root,fingerprints)
                if digest in knownhashes:
                    relative=knownhashes[digest];status="duplicate"
                else:
                    folder=root/"inbox/automatic";folder.mkdir(parents=True,exist_ok=True)
                    path=folder/filename(paper)
                    if path.exists():path=path.with_name(path.stem+" - "+digest[:8]+".pdf")
                    with tempfile.NamedTemporaryFile("wb",dir=folder,prefix="pdf-download-",suffix=".tmp",delete=False) as stream:
                        temporary=Path(stream.name);stream.write(content);stream.flush();os.fsync(stream.fileno())
                    try:os.replace(temporary,path)
                    finally:temporary.unlink(missing_ok=True)
                    relative=path.relative_to(root).as_posix();knownhashes[digest]=relative;status="downloaded";count+=1
            except SearchError as error:message=str(error)
            store.db.execute("INSERT INTO pdfs VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(candidate_id,url) DO UPDATE SET final_url=excluded.final_url,checked=excluded.checked,status=excluded.status,path=excluded.path,sha256=excluded.sha256,message=excluded.message",(row["id"],url,final,stamp,status,relative,digest,message));store.db.commit()
            if status in ("downloaded","duplicate"):break
    return count,attempts


def export(root,store,tables,manifest,fingerprints=None):
    runs=[]
    for r in store.db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 52"):
        row=dict(r);row["summary"]=json.loads(row["summary"] or "{}");runs.append(row)
    latest = runs[0] if runs else {}
    # Keep the CLI activity receipt, but get provider coverage independently of
    # the 52-entry history window. Only file imports have an imports row.
    search = store.db.execute("""
        SELECT * FROM runs
        WHERE id NOT IN (SELECT run_id FROM imports WHERE run_id IS NOT NULL)
        ORDER BY id DESC LIMIT 1
    """).fetchone()
    latest_search = dict(search) if search else {}
    if latest_search:
        latest_search["summary"] = json.loads(latest_search["summary"] or "{}")
    coverage = [dict(row) for row in store.db.execute(
        "SELECT * FROM coverage WHERE run_id=? ORDER BY provider,work_id",
        (latest_search.get("id"),))]
    providers=[]
    for source,label in LABELS.items():
        rows=[r for r in coverage if r["provider"]==source]
        statuses={r["status"] for r in rows}
        status="not_run" if not rows else "complete" if statuses<={"complete","not_found","unsupported"} else "partial"
        providers.append({"id":source,"label":label,"status":status,"message":"; ".join(dict.fromkeys(r["message"] for r in rows if r["message"]))})
    candidates=[]
    ambiguous = ambiguous_candidates(store)
    fullfiles={entry.get("citer_id"):entry for entry in manifest["files"] if entry["kind"]=="full_text"}
    for record in store.db.execute("SELECT * FROM candidates WHERE id NOT IN (SELECT old_id FROM aliases) ORDER BY last_seen DESC,id"):
        row=dict(record);cid=row["id"];known=known_citer(row,tables,ambiguous)
        receipts=[dict(r) for r in store.db.execute("SELECT * FROM pdfs WHERE candidate_id=? ORDER BY checked DESC",(cid,))]
        identity_basis="metadata" if known else "unresolved"
        if not known:
            known=receipt_citer(receipts,manifest,tables)
            if known:identity_basis="pdf_sha256"
        canonical=tables["Citing Works"].get(known,{})
        observations=[dict(r) for r in store.db.execute("SELECT work_id,provider,provider_id,first_seen,last_seen FROM observations WHERE candidate_id=? ORDER BY work_id,provider",(cid,))]
        work_ids=sorted({o["work_id"] for o in observations})
        links=sorted({r["Cited_Work_ID"] for r in tables["Citation Links"].values() if r["Citer_ID"]==known})
        dispositions=[dict(r) for r in store.db.execute("SELECT work_id,status,reason,checked FROM dispositions WHERE candidate_id=?",(cid,))]
        excluded={d["work_id"] for d in dispositions if d["status"]=="excluded"}
        pending=sorted(set(work_ids)-set(links)-excluded)
        held=next((r for r in receipts if r["status"] in HELD_RECEIPTS and (root/r["path"]).is_file()),None)
        fullfile=fullfiles.get(known)
        partials=[entry for entry in manifest["files"] if entry.get("citer_id")==known and entry["kind"]!="full_text" and any((root/path).is_file() for path in entry["paths"])] if known else []
        partials.sort(key=lambda entry:{"excerpt":0,"preview":1,"citation_screenshot":2}.get(entry["kind"],3))
        partialfile=partials[0] if partials else None
        row.update({"id":f"H{cid:05d}","work_ids":work_ids,"sources":sorted({o["provider"] for o in observations}),
                    "observations":observations,"known_citer_id":known,"known_link_work_ids":links,
                    "identity_basis":identity_basis,
                    "identity_notes":"Exact downloaded bytes match the held canonical PDF. Index metadata is retained separately and may differ in title, year or identifiers." if identity_basis=="pdf_sha256" else "",
                    "matched_canonical_metadata":{key:canonical[key] for key in ("Citer_ID","Title","Authors","Year","DOI") if key in canonical},
                    "review_status":"already_registered" if set(work_ids)<=set(links) else "excluded" if not pending else "new_link" if known else "new_work",
                    "pending_work_ids":pending,"dispositions":dispositions,
                    "pdf_status":"held_full_text" if fullfile else "held_"+partialfile["kind"] if partialfile else held["status"] if held else "consolidated_duplicate" if any(r["status"]=="consolidated_container" for r in receipts) else "download_failed" if receipts else "not_acquired",
                    "pdf_path":fullfile["paths"][0] if fullfile else next(path for path in partialfile["paths"] if (root/path).is_file()) if partialfile else held["path"] if held else "", "pdf_receipts":receipts})
        row.pop("pdf_urls",None);candidates.append(row)
    payload={"schema_version":1,"generated":now(),"latest_run":latest,"latest_search":latest_search,
             "providers":providers,"coverage":coverage,"candidates":candidates,"runs":runs,
             "candidate_id_redirects":{f"H{r['old_id']:05d}":f"H{r['new_id']:05d}" for r in store.db.execute("SELECT * FROM aliases")},
             "source_workbook_sha256":fingerprints[0] if fingerprints else sha256((root/"citation_tracker.xlsx").read_bytes()).hexdigest(),
             "notes":"Source-reported candidates. Confirmed workbook citation counts are unchanged. PDF files require identity and reference inspection."}
    atomic_json(root/"catalog/search_results.json",payload);return payload


def provider_order(db, source, works):
    """Offer the next request to the least recently attempted target for this source."""
    # The first 429 is an attempt. Rows skipped after it must keep their place.
    attempts = dict(db.execute("""
        SELECT work_id, MAX(run_id) FROM coverage
        WHERE provider = ? AND message NOT LIKE '%provider paused for this run%'
          AND message NOT LIKE 'Configured run budget reached%'
          AND status <> 'unsupported' AND message NOT LIKE 'Non-DOI presentation requires%'
        GROUP BY work_id
    """, (source,)))
    return sorted(works, key=lambda work: attempts.get(work["Work_ID"], -1))


def run(root,config,client=None):
    tables,manifest,fingerprints=load_sources(root);check_sources(root,fingerprints)
    unknown=set(config.get("work_ids",[]))-set(tables["My Works"])
    if unknown:raise SearchError("Unknown Work_ID: "+", ".join(sorted(unknown)))
    works = [
        work for work in tables["My Works"].values()
        if (config.get("include_supplemental", True) or work["Track_Group"] == "Primary")
        and (not config.get("work_ids") or work["Work_ID"] in config["work_ids"])
    ]
    if not works:
        raise SearchError("No tracked works match this search. Add a work in My Works or change the selected works.")
    client = client or Client(config)
    with run_lock(root):
        store=Store(root/"catalog/search.sqlite3")
        stamp=now();rid=store.db.execute("INSERT INTO runs(started,status,summary) VALUES(?, 'running','{}')",(stamp,)).lastrowid;store.db.commit()
        count_before=store.db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]
        errors=0;observations=0
        try:
            for source in config["sources"]:
                provider=Provider(source,client,config)
                for work in provider_order(store.db, source, works):
                    print(f"Searching {LABELS[source]} · {work['Work_ID']}…",file=sys.stderr,flush=True)
                    count=0;status="complete";message=""
                    try:
                        if provider.blocked:raise SearchError(provider.blocked,"blocked")
                        check_sources(root,fingerprints)
                        override = config.get("target_overrides", {}).get(work["Work_ID"], {}).get(source)
                        identity = [work["DOI"], work["Title"], work["Authors"], work["Year"],
                                    work.get("Output_Type"), override]
                        if source in ("openalex", "semantic_scholar") and not doi(work["DOI"]) and not override:
                            identity.append("complete-byline-v1")
                        fingerprint=sha256(json.dumps(identity,ensure_ascii=False).encode()).hexdigest()
                        cached=store.db.execute("SELECT * FROM targets WHERE provider=? AND work_id=?",(source,work["Work_ID"])).fetchone()
                        fresh=cached and (datetime.now(timezone.utc)-datetime.fromisoformat(cached["checked"])).total_seconds()<30*86400
                        use_cache=fresh and cached["fingerprint"]==fingerprint
                        identifier=cached["identifier"] if use_cache else provider.resolve(work)
                        if not identifier:
                            status="unsupported" if source=="opencitations" and not doi(work["DOI"]) else "not_found"
                            message="No DOI; this provider requires a DOI" if status=="unsupported" else "Target not found with corroborated identity; no claim of zero citations"
                        else:
                            checked=cached["checked"] if use_cache else now()
                            store.db.execute("INSERT INTO targets VALUES(?,?,?,?,?) ON CONFLICT(provider,work_id) DO UPDATE SET fingerprint=excluded.fingerprint,identifier=excluded.identifier,checked=excluded.checked",(source,work["Work_ID"],fingerprint,identifier,checked));store.db.commit()
                            for paper in provider.citations(identifier):
                                paper=crossref(client,paper);check_sources(root,fingerprints)
                                store.add(paper,work["Work_ID"],source,now());count+=1;observations+=1
                    except SearchError as error:
                        status=error.status;message=str(error);errors+=1
                    store.db.execute("INSERT INTO coverage VALUES(?,?,?,?,?,?)",(rid,source,work["Work_ID"],status,count,message));store.db.commit()
                    print(f"  {status}: {count} source-reported links"+(f" · {message}" if message else ""),file=sys.stderr,flush=True)
            downloaded=attempted=0
            if config["max_pdfs"]>0:
                downloaded,attempted=download_pdfs(root,store,client,config,tables,manifest,fingerprints)
            summary={"new_candidates":store.db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]-count_before,"source_observations":observations,"pdfs_downloaded":downloaded,"pdf_candidates_attempted":attempted,"coverage_errors":errors,"requests":client.calls,"targets":len(works),"sources":config["sources"]}
            check_sources(root,fingerprints)
            status="partial" if errors else "complete"
            store.db.execute("UPDATE runs SET completed=?,status=?,summary=? WHERE id=?",(now(),status,json.dumps(summary),rid));store.db.commit()
            data=export(root,store,tables,manifest,fingerprints)
            return data,1 if errors else 0
        except BaseException:
            store.db.execute("UPDATE runs SET completed=?,status=? WHERE id=?",(now(),"interrupted",rid));store.db.commit()
            export(root,store,tables,manifest,fingerprints)
            raise
        finally:store.db.close()


def parse_import(path):
    content=path.read_bytes()
    if content.startswith((b"\xff\xfe",b"\xfe\xff")):
        text=content.decode("utf-16")
    else:
        try:text=content.decode("utf-8-sig")
        except UnicodeDecodeError:text=content.decode("cp1252")
    rows=[]
    if path.suffix.lower()==".ris" or re.match(r"\s*TY\s+-",text):
        record={};last=""
        for line in text.splitlines()+["ER  -"]:
            match=re.match(r"^([A-Z0-9]{2})\s{1,2}-\s?(.*)$",line)
            if not match:
                if last and line.strip():record[last][-1]+=" "+line.strip()
                continue
            tag,value=match.groups();last=tag
            if tag=="ER":
                if record:rows.append({"title":(record.get("TI") or record.get("T1") or [""])[0],"authors":"; ".join(record.get("AU",record.get("A1",[]))),"year":(record.get("PY") or record.get("Y1") or [""])[0],"doi":(record.get("DO") or [""])[0],"url":(record.get("UR") or [""])[0]})
                record={};last=""
            else:record.setdefault(tag,[]).append(value)
    else:
        try:dialect=csv.Sniffer().sniff(text[:8192],delimiters=",\t;")
        except csv.Error:dialect=csv.excel
        for raw in csv.DictReader(io.StringIO(text),dialect=dialect):
            values={norm(k).replace(" ",""):v for k,v in raw.items() if k is not None}
            rows.append({"title":values.get("title",values.get("articletitle","")),"authors":values.get("authors",values.get("author","")),"year":values.get("year",values.get("publicationyear","")),"doi":values.get("doi",""),"url":values.get("articleurl",values.get("url",values.get("link","")))})
    papers=[]
    for row in rows:
        row={key:str(value or "") for key,value in row.items()}
        if not (row["title"].strip() or doi(row["doi"])):continue
        year=re.search(r"\b(?:19|20)\d{2}\b",row["year"] or "")
        row.update({"doi":doi(row["doi"]),"year":year.group(0) if year else "","pdf_urls":[],"raw":dict(row)})
        row["provider_id"]="export:"+sha256(json.dumps([row["title"],row["authors"],row["year"],row["doi"]],ensure_ascii=False).encode()).hexdigest()
        papers.append(row)
    return papers


def import_file(root,path,label,work_id):
    tables,manifest,fingerprints=load_sources(root)
    if work_id not in tables["My Works"]:raise SearchError("Unknown Work_ID: "+work_id)
    papers=parse_import(path)
    if not papers:raise SearchError("The export contains no recognizable CSV/RIS citation records")
    raw=path.read_bytes();digest=sha256(raw).hexdigest()
    safe=re.sub(r"[^\w. -]","_",path.name)
    while len(safe.encode())>190:safe=safe[:-1]
    relative="sources/search-imports/"+digest[:12]+" - "+safe
    with run_lock(root):
        store=Store(root/"catalog/search.sqlite3")
        try:
            check_sources(root,fingerprints)
            target=root/relative;target.parent.mkdir(parents=True,exist_ok=True)
            if not target.exists():
                with tempfile.NamedTemporaryFile("wb",dir=target.parent,prefix="search-import-",suffix=".tmp",delete=False) as stream:
                    temporary=Path(stream.name);stream.write(raw);stream.flush();os.fsync(stream.fileno())
                try:os.replace(temporary,target)
                finally:temporary.unlink(missing_ok=True)
            stamp=now();source="import:"+label.strip()
            rid=store.db.execute("INSERT INTO runs(started,completed,status,summary) VALUES(?,?,?,?)",(stamp,stamp,"complete",json.dumps({"imported_records":len(papers),"source":label,"work_id":work_id,"note":"Owner-supplied export; citation-target mapping requires review"}))).lastrowid
            for paper in papers:
                paper["raw"].update({"export_path":relative,"export_sha256":digest,"owner_assigned_work_id":work_id,"source_label":label,"not_independently_verified":True})
                store.add(paper,work_id,source,stamp)
            store.db.execute("INSERT INTO coverage VALUES(?,?,?,?,?,?)",(rid,source,work_id,"complete",len(papers),"Owner-supplied citing export; target assignment and references require inspection"))
            store.db.execute("INSERT INTO imports(run_id,path,sha256,source_label,work_id,record_count,checked) VALUES(?,?,?,?,?,?,?)",(rid,relative,digest,label,work_id,len(papers),stamp));store.db.commit()
            check_sources(root,fingerprints)
            return export(root,store,tables,manifest,fingerprints)
        finally:store.db.close()


def reconcile(root,review=None):
    tables,manifest,fingerprints=load_sources(root)
    with run_lock(root):
        store=Store(root/"catalog/search.sqlite3")
        try:
            if review:
                cid,work_id,status,reason=review
                if not re.fullmatch(r"H\d+",cid):raise SearchError("Candidate ID must look like H00001")
                cid=int(cid[1:])
                if not store.db.execute("SELECT 1 FROM observations WHERE candidate_id=? AND work_id=?",(cid,work_id)).fetchone():raise SearchError("That candidate has no reported link to the selected Work_ID")
                store.db.execute("INSERT INTO dispositions VALUES(?,?,?,?,?) ON CONFLICT(candidate_id,work_id) DO UPDATE SET status=excluded.status,reason=excluded.reason,checked=excluded.checked",(cid,work_id,status,reason,now()));store.db.commit()
            check_sources(root,fingerprints)
            return export(root,store,tables,manifest,fingerprints)
        finally:store.db.close()


def compact(root):
    """Compact cached observations without searches, new runs or lost review/history rows."""
    path=root/"catalog/search.sqlite3"
    if not path.exists():return {"status":"no_search_store","observations_compacted":0}
    tables,manifest,fingerprints=load_sources(root)
    before=path.stat().st_size
    with run_lock(root):
        store=Store(path,recover_interrupted=False)
        try:
            changed=invalid=raw_before=raw_after=0
            for row in store.db.execute("SELECT rowid,provider,raw FROM observations").fetchall():
                original=row["raw"] or ""
                raw_before+=len(original.encode("utf-8"))
                try:packed=json.dumps(compact_raw(row["provider"],json.loads(original)),ensure_ascii=False,separators=(',',':'))
                except (ValueError,TypeError):
                    invalid+=1;raw_after+=len(original.encode("utf-8"));continue
                raw_after+=len(packed.encode("utf-8"))
                if packed!=original:
                    store.db.execute("UPDATE observations SET raw=? WHERE rowid=?",(packed,row["rowid"]));changed+=1
            check_sources(root,fingerprints);store.db.commit()
            store.db.execute("VACUUM")
            export(root,store,tables,manifest,fingerprints)
            return {"status":"compacted","observations_compacted":changed,"unparsed_observations_retained":invalid,
                    "raw_bytes_before":raw_before,"raw_bytes_after":raw_after,
                    "database_bytes_before":before,"database_bytes_after":path.stat().st_size}
        finally:store.db.close()


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",type=Path,default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--sources",help="Comma-separated openalex,semantic_scholar,opencitations")
    parser.add_argument("--work-id",action="append",default=[])
    parser.add_argument("--max-pdfs",type=int,help="Maximum number of new PDFs to save")
    parser.add_argument("--max-pdf-candidates",type=int,help="Maximum number of papers to check for PDF downloads")
    parser.add_argument("--no-download",action="store_true")
    parser.add_argument("--timeout",type=float,help="Per-request timeout in seconds")
    parser.add_argument("--run-seconds",type=float)
    parser.add_argument("--status",action="store_true",help="Show the latest exported run without network requests")
    parser.add_argument("--reconcile",action="store_true",help="Refresh candidate/workbook matching without network requests")
    parser.add_argument("--compact",action="store_true",help="Trim provider caches and compact the search store without searches or history loss")
    parser.add_argument("--import-file",type=Path,help="Import an incoming-citations CSV/RIS export, with exactly one --work-id")
    parser.add_argument("--import-source",default="Owner-supplied export",help="Database label for an imported CSV/RIS export")
    parser.add_argument("--review",help="Candidate ID such as H00001 to adjudicate with --work-id and --disposition")
    parser.add_argument("--disposition",choices=["excluded","pending","needs_review"])
    parser.add_argument("--reason",default="")
    args=parser.parse_args(argv);root=args.root.resolve()
    try:
        root=external_library(root)
        if args.status:
            path=root/"catalog/search_results.json"
            print(json.dumps(json.loads(path.read_text())["latest_run"] if path.exists() else {"status":"not_run"},ensure_ascii=False,indent=2));return 0
        if args.compact:
            print(json.dumps(compact(root),ensure_ascii=False,indent=2));return 0
        if args.import_file:
            if len(args.work_id)!=1:raise SearchError("An imported citing export needs exactly one --work-id identifying your cited work")
            data=import_file(root,args.import_file,args.import_source,args.work_id[0]);print(json.dumps(data["latest_run"],ensure_ascii=False,indent=2));return 0
        if args.reconcile or args.review:
            review=None
            if args.review:
                if len(args.work_id)!=1 or not args.disposition or not args.reason.strip():raise SearchError("A review needs exactly one --work-id, --disposition and a meaningful --reason")
                review=(args.review,args.work_id[0],args.disposition,args.reason)
            data=reconcile(root,review);print(json.dumps({"candidates":len(data["candidates"]),"pending":sum(bool(r["pending_work_ids"]) for r in data["candidates"])},indent=2));return 0
        config={**DEFAULTS}
        path=root/"catalog/search_config.json"
        if path.exists():config.update(json.loads(path.read_text()))
        if args.sources:config["sources"]=[s.strip() for s in args.sources.split(",") if s.strip()]
        if not config["sources"] or set(config["sources"])-set(LABELS):raise SearchError("Unknown or empty provider selection")
        config["work_ids"]=args.work_id
        if args.max_pdfs is not None:config["max_pdfs"]=args.max_pdfs
        if args.max_pdf_candidates is not None:config["max_pdf_candidates"]=args.max_pdf_candidates
        if args.no_download:config["max_pdfs"]=0
        if args.timeout is not None:config["request_timeout"]=args.timeout
        if args.run_seconds is not None:config["run_seconds"]=args.run_seconds
        for field in ("max_pages","max_requests","run_seconds","request_timeout","max_pdf_mb","max_pdf_candidates"):
            if config[field]<=0:raise SearchError(f"{field} must be positive")
        if config["max_pdfs"]<0:raise SearchError("max_pdfs cannot be negative")
        data,status=run(root,config)
        print(json.dumps(data["latest_run"],ensure_ascii=False,indent=2));return status
    except (OSError,ValueError,KeyError,SearchError,sqlite3.Error) as error:
        # Do not echo request URLs or credentials; API exceptions are deliberately sanitized.
        print("Citation search stopped: "+str(error),file=sys.stderr);return 2


if __name__=="__main__":
    sys.exit(main())
