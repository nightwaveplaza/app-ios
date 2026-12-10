#!/bin/bash
set -euo pipefail

VIEW_ENV=${1:-prod}
PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT_DIR="$PROJECT_ROOT/NightwavePlaza/WebApp"
WORK_DIR=$(mktemp -d)
trap 'rm -rf "$WORK_DIR"' EXIT

# Both manifests carry url + sha256 of the bundle, prod just wraps it in a
# version list while dev is a flat descriptor of the latest snapshot.
BUNDLE_FILTER='select(.url | type == "string" and startswith("https://")) |
    select(.sha256 | type == "string" and test("^[a-fA-F0-9]{64}$"))'

case "$VIEW_ENV" in
    prod)
        MANIFEST_URL=https://assets.plaza.one/app/manifest-ios.json
        TARGET_FILTER=".versions | max_by(.view_version) | $BUNDLE_FILTER"
        ;;
    dev)
        MANIFEST_URL=https://assets.plaza.one/app/dev-manifest.json
        TARGET_FILTER="$BUNDLE_FILTER"
        ;;
    *)
        echo "Usage: $0 [prod|dev]" >&2
        exit 1
        ;;
esac

curl --fail --silent --show-error --location --retry 3 \
    "$MANIFEST_URL" -o "$WORK_DIR/manifest.json"
TARGET=$(jq -ce "$TARGET_FILTER" "$WORK_DIR/manifest.json")
BUNDLE_URL=$(jq -r '.url' <<< "$TARGET")
EXPECTED_HASH=$(jq -r '.sha256 | ascii_downcase' <<< "$TARGET")
if [ "$VIEW_ENV" = prod ]; then
    echo ">>> [AppView] Downloading version $(jq -r '.view_version' <<< "$TARGET")"
else
    echo ">>> [AppView] Downloading dev snapshot $(jq -r '.commit' <<< "$TARGET")"
fi

curl --fail --silent --show-error --location --retry 3 "$BUNDLE_URL" -o "$WORK_DIR/view.zip"
CALCULATED_HASH=$(shasum -a 256 "$WORK_DIR/view.zip" | awk '{print $1}')
if [ "$CALCULATED_HASH" != "$EXPECTED_HASH" ]; then
    echo ">>> [AppView] SHA-256 mismatch; existing bundle kept." >&2
    exit 1
fi

# Validate the download before replacing the last usable bundle.
unzip -q "$WORK_DIR/view.zip" -d "$WORK_DIR/unpacked"
test -s "$WORK_DIR/unpacked/index.html"
mkdir -p "$OUT_DIR"
find "$OUT_DIR" -mindepth 1 ! -name '.gitignore' -delete
cp -R "$WORK_DIR/unpacked/." "$OUT_DIR/"
echo ">>> [AppView] Bundle embedded successfully."
