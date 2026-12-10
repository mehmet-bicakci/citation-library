#!/bin/bash
# Build an ad-hoc signed Apple silicon app in a fresh output directory.
set -euo pipefail

output=${1:?usage: bash mac/build.sh OUTPUT_DIRECTORY}
mkdir -p "$output"
output=$(cd "$output" && pwd -P)
cd "$(dirname "$0")/.."
app="$output/citedwhere.app"
if [[ -e "$app" || -L "$app" ]]; then
    echo "choose a fresh output folder" >&2
    exit 1
fi

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export PYINSTALLER_CONFIG_DIR="$work/cache"
python -m PyInstaller --clean --console --onedir --name citations --target-architecture arm64 \
    --exclude-module PIL --exclude-module reportlab --exclude-module charset_normalizer \
    --paths "$PWD" --add-data "$PWD/helpers/library.html:helpers" --add-data "$PWD/README.md:." \
    --add-data "$PWD/docs:docs" --workpath "$work/build" --specpath "$work" --distpath "$work/dist" \
    mac/engine.py

contents="$work/citedwhere.app/Contents"
mkdir -p "$contents/MacOS" "$contents/Resources/licenses"
mv "$work/dist/citations" "$contents/Resources/engine"
cp mac/citedwhere.icns "$contents/Resources/citedwhere.icns"
cp LICENSE "$contents/Resources/licenses/citedwhere.txt"
python - "$contents/Resources/licenses" <<'PY'
from importlib.metadata import distribution
from pathlib import Path
import shutil
import sys
import sysconfig

licenses = Path(sys.argv[1])
shutil.copyfile(Path(sysconfig.get_path("stdlib")) / "LICENSE.txt", licenses / "python.txt")
for name in ("openpyxl", "et_xmlfile", "pypdf", "pyinstaller"):
    dependency = distribution(name)
    notices = [p for p in dependency.files if p.name.lower().startswith(("licence", "license", "copying"))]
    if not notices:
        raise SystemExit(f"missing license for {name}")
    for notice in notices:
        shutil.copyfile(dependency.locate_file(notice), licenses / f"{name}-{notice.name.lower()}")
PY

swiftc -parse-as-library -O -framework SwiftUI -framework AppKit \
    -target arm64-apple-macosx14.0 -module-cache-path "$work/swift-cache" \
    mac/App.swift -o "$contents/MacOS/citedwhere"
# Keep the original bundle identifier so upgrades retain the selected library.
cat > "$contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>citedwhere</string>
  <key>CFBundleIconFile</key><string>citedwhere.icns</string>
  <key>CFBundleIdentifier</key><string>com.github.mehmet-bicakci.citation-library</string>
  <key>CFBundleName</key><string>citedwhere</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundleVersion</key><string>4</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST
codesign --force --sign - "$work/citedwhere.app"
codesign --verify --deep --strict "$work/citedwhere.app"
mv "$work/citedwhere.app" "$app"
