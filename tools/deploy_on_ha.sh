#!/usr/bin/env bash
# Run this ON Home Assistant (via the SSH app / terminal).
# Mode A (dev build): set GITHUB_TOKEN (and optional RUN_ID).
# Mode B (release): leave GITHUB_TOKEN empty to use the latest GitHub release.

set -e

REPO="patrickvorgers/open-energy-planner"
# Vul hier je GitHub-token in, of zet GITHUB_TOKEN als omgevingsvariabele.
GITHUB_TOKEN="${GITHUB_TOKEN:-}"
export GITHUB_TOKEN
CONTAINER_PATH="/app"  # path inside the container; auto-corrected if needed
CONTAINER=""  # auto-detected (name containing open-energy-planner/oep)
INTEGRATION_DIR="/config/custom_components/open_energy_planner"
STAGING="/tmp/oep-staging"
BUNDLE="/tmp/ha-app-repository.tar.gz"
SRC_DIR="$STAGING"

# Clean up any previous leftovers.
rm -rf /tmp/oep-* /tmp/runs.json /tmp/artifacts.json /tmp/installation-bundle.zip "$STAGING" "$BUNDLE" /tmp/oep-integration.zip

# Always get the latest release tag for the version number.
TAG=$(curl -fsSL "https://api.github.com/repos/${REPO}/releases/latest" \
      | grep '"tag_name"' | head -1 | sed -E 's/.*"([^"]+)".*/\1/')
VERSION="${TAG#v}"
if [ -z "$VERSION" ]; then VERSION="0.5.0"; fi
echo "Version: $VERSION"

if [ -n "${GITHUB_TOKEN:-}" ]; then
  if [ -z "${RUN_ID:-}" ]; then
    echo "Looking up latest successful Checks run on main..."
    echo "Looking up latest successful Checks run with installation-bundle-amd64..."
    RUNS_JSON="/tmp/runs.json"
    curl -fsSL -H "Authorization: Bearer ${GITHUB_TOKEN}" -H "Accept: application/vnd.github+json" \
         "https://api.github.com/repos/${REPO}/actions/workflows/checks.yaml/runs?branch=main&status=success&per_page=10" \
         -o "$RUNS_JSON"
    RUN_ID=$(python3 - "$RUNS_JSON" <<'PY' 2>/dev/null
import json,sys,urllib.request
GITHUB_TOKEN=__import__('os').environ.get('GITHUB_TOKEN','')
data=json.load(open(sys.argv[1]))
for run in data.get("workflow_runs",[]):
    rid=run["id"]
    req=urllib.request.Request(f"https://api.github.com/repos/patrickvorgers/open-energy-planner/actions/runs/{rid}/artifacts?per_page=100", headers={"Authorization":"Bearer "+GITHUB_TOKEN,"Accept":"application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req) as r:
            arts=json.load(r)
    except Exception:
        continue
    if any(a.get("name")=="installation-bundle-amd64" for a in arts.get("artifacts",[])):
        print(rid); break
PY
)
    rm -f "$RUNS_JSON"
    if [ -z "$RUN_ID" ]; then
      echo "No successful run with installation-bundle-amd64 found."
      exit 1
    fi
  fi
  echo "Dev mode: run $RUN_ID"
  API="https://api.github.com/repos/${REPO}"
  AUTH="Authorization: Bearer ${GITHUB_TOKEN}"

  ART_JSON="/tmp/artifacts.json"
  curl -fsSL -H "$AUTH" -H "Accept: application/vnd.github+json" \
       "${API}/actions/runs/${RUN_ID}/artifacts?per_page=100" -o "$ART_JSON"

  ART_ID=$(python3 - "$ART_JSON" <<'PY' 2>/dev/null
import json,sys
data=json.load(open(sys.argv[1]))
for a in data.get("artifacts",[]):
    if a.get("name")=="installation-bundle-amd64":
        print(a["id"]); break
PY
  )
  if [ -z "$ART_ID" ]; then
    echo "Artifact installation-bundle-amd64 not found. Beschikbare artifacts:"
    python3 - "$ART_JSON" <<'PY' 2>/dev/null || true
import json,sys
data=json.load(open(sys.argv[1]))
for a in data.get("artifacts",[]):
    print(" -", a.get("name"))
PY
    rm -f "$ART_JSON"
    exit 1
  fi
  echo "Artifact id: $ART_ID"

  ZIP="/tmp/installation-bundle.zip"
  curl -fsSL -H "$AUTH" -H "Accept: application/vnd.github+json" \
       "${API}/actions/artifacts/${ART_ID}/zip" -o "$ZIP"

  TMP="/tmp/oep-artifact"
  rm -rf "$TMP"; mkdir -p "$TMP"
  unzip -o -q "$ZIP" -d "$TMP"
  FOUND=$(find "$TMP" -name "ha-app-repository.tar.gz" | head -1)
  if [ -z "$FOUND" ]; then
    echo "ha-app-repository.tar.gz not found in artifact."
    rm -rf "$TMP" "$ZIP" "$ART_JSON"
    exit 1
  fi
  cp "$FOUND" "$BUNDLE"
  INT_ZIP=$(find "$TMP" -name "open_energy_planner.zip" | head -1)
  if [ -n "$INT_ZIP" ]; then
    cp "$INT_ZIP" /tmp/oep-integration.zip
  fi
  rm -rf "$TMP" "$ZIP" "$ART_JSON"
else
  echo "Release mode: using release $TAG"
  echo "Target release: $TAG"

  BASE="https://github.com/${REPO}/releases/download/${TAG}"
  CHECKSUMS="/tmp/SHA256SUMS"
  curl -fsSL -o "$BUNDLE" "${BASE}/ha-app-repository.tar.gz"
  curl -fsSL -o /tmp/oep-integration.zip "${BASE}/open_energy_planner.zip" 2>/dev/null || rm -f /tmp/oep-integration.zip
  curl -fsSL -o "$CHECKSUMS" "${BASE}/SHA256SUMS"
  cd /tmp
  grep "ha-app-repository.tar.gz" "$CHECKSUMS" | sha256sum -c -
  rm -f "$CHECKSUMS"
fi

echo "Extracting bundle..."
rm -rf "$STAGING"
mkdir -p "$STAGING"
tar -xzf "$BUNDLE" -C "$STAGING"

BI=$(find "$STAGING" -path "*/src/open_energy_planner/build-info.json" | head -1)
if [ -n "$BI" ]; then
  SRC_DIR=$(dirname "$(dirname "$(dirname "$BI")")")
fi

# Override version to the latest release tag (mandatory).
echo "Overriding version to $VERSION in app files..."
python3 - "$SRC_DIR" "$VERSION" <<'PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
ver = sys.argv[2]
for p in list(root.rglob("*.json")) + list(root.rglob("*.yaml")) + list(root.rglob("*.yml")):
    try:
        text = p.read_text(encoding="utf-8")
        data = json.loads(text)
    except Exception:
        continue
    if isinstance(data, dict) and "version" in data:
        data["version"] = ver
        p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY

NEW_BUILD=$(grep -rho '"build"[[:space:]]*:[[:space:]]*"[^"]*"' "$SRC_DIR" 2>/dev/null | head -1 | sed -E 's/.*"([^"]+)".*/\1/')
echo "New build: ${NEW_BUILD:-unknown}"

# Find the OEP container.
if [ -z "$CONTAINER" ]; then
  CONTAINER=$(docker ps -a --format '{{.Names}}' | grep -iE 'open.energy.planner|oep' | head -1)
fi
if [ -z "$CONTAINER" ]; then
  echo "OEP container not found."
  exit 1
fi
echo "Container: $CONTAINER"

echo "App path in container: $CONTAINER_PATH"

echo "=== current build-info ==="
docker exec "$CONTAINER" cat /app/src/open_energy_planner/build-info.json 2>/dev/null || true

echo "Cleaning old files in container..."
docker exec "$CONTAINER" find "$CONTAINER_PATH" -mindepth 1 -delete

echo "Copying files into container..."
docker cp "$SRC_DIR/." "$CONTAINER:$CONTAINER_PATH/"

echo "Cleaning up..."
rm -rf "$STAGING" "$BUNDLE"

echo "Restarting container..."
docker restart "$CONTAINER"

# Install the matching integration (custom_components).
if [ -f /tmp/oep-integration.zip ]; then
  echo "Installing integration to $INTEGRATION_DIR..."
  rm -rf "$INTEGRATION_DIR"
  mkdir -p "$INTEGRATION_DIR"
  unzip -o -q /tmp/oep-integration.zip -d "$INTEGRATION_DIR"
  python3 - "$INTEGRATION_DIR" "$VERSION" <<'PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
ver = sys.argv[2]
for p in list(root.rglob("*.json")) + list(root.rglob("*.yaml")) + list(root.rglob("*.yml")):
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        continue
    if isinstance(data, dict) and "version" in data:
        data["version"] = ver
        p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY
  rm -f /tmp/oep-integration.zip
  echo "Integration updated. Restart Home Assistant to load it."
fi

echo "Verifying..."
echo "=== build-info ==="
docker exec "$CONTAINER" cat /app/src/open_energy_planner/build-info.json 2>/dev/null || true
echo
echo "=== done ==="
echo "DEPLOY_DONE"
