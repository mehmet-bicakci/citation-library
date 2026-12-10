"""Verify a relocated app against a disposable fictional library."""
import json
from pathlib import Path
import plistlib
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


def check(app, scratch):
    moved = scratch / "relocated" / app.name
    subprocess.run(["ditto", str(app), str(moved)], check=True)
    subprocess.run(["codesign", "--verify", "--deep", "--strict", str(moved)], check=True)
    info = plistlib.loads((moved / "Contents/Info.plist").read_bytes())
    icon = moved / "Contents/Resources" / info["CFBundleIconFile"]
    assert icon.read_bytes() == Path(__file__).with_name("citedwhere.icns").read_bytes()
    engine = moved / "Contents/Resources/engine/citations"
    root = scratch / "fictional library"

    def run(*args):
        result = subprocess.run(
            [engine, *args], cwd=scratch, capture_output=True, text=True, timeout=90,
            env={"PATH": "/usr/bin:/bin", "TMPDIR": str(scratch), "HOME": str(scratch)},
        )
        if result.returncode:
            raise RuntimeError(result.stdout + result.stderr)
        return result.stdout

    run("--demo", root)
    scope = ["--library", root]
    scan = json.loads(run(*scope, "scan"))
    assert scan["ready"] == 1
    queue = json.loads((root / "catalog/intake.json").read_text())
    assert any(hint["work_id"] == "W0001" and 2 in hint["pdf_pages"]
               for hint in queue["items"][0]["target_hints"])
    original = next((root / "inbox").glob("*.pdf")).read_bytes()
    run(*scope, "apply", root / "review.json")
    assert "1 citing works, 1 citation links, 1 directly verified links" in run(*scope, "validate")
    assert not list((root / "inbox").rglob("*.pdf"))
    run(*scope, "refresh")
    html = (root / "Library.html").read_text()
    assert "<title>citedwhere</title>" in html
    snapshot = re.search(r'<script type="application/json" id="library-data">(.*?)</script>', html, re.S)
    data = json.loads(snapshot.group(1))
    proof = data["citations"][0]["links"][0]["evidence"][0]
    assert proof["locator"] == "pdf page 2"
    source = proof["sources"][0]
    assert source["local"] and source["fragment"] == "page=2"
    assert (root / source["url"]).read_bytes() == original
    assert json.loads(run(*scope, "recover"))["status"] == "no_recovery_needed"
    print("relocated app verified one fictional citation and its page 2 evidence")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="citation-app-test-") as folder:
        check(Path(sys.argv[1]).resolve(), Path(folder).resolve())
