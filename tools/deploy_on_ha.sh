#!/usr/bin/env bash
# Run this ON Home Assistant (via the SSH app / terminal).
# Mode A (dev build): set GITHUB_TOKEN (and optional RUN_ID).
# Mode B (release): leave GITHUB_TOKEN empty to use the latest GitHub release.
# Optional: set CONTAINER to force the target container name.

set -euo pipefail

REPO="patrickvorgers/open-energy-planner"
GITHUB_TOKEN="${GITHUB_TOKEN:-}"
export GITHUB_TOKEN
CONTAINER_PATH="/app"
CONTAINER="${CONTAINER:-}"
INTEGRATION_DIR="/config/custom_components/open_energy_planner"

TMP_DIR="$(mktemp -d /tmp/oep-deploy.XXXXXX)"
cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT
BUNDLE="$TMP_DIR/ha-app-repository.tar.gz"
INTEGRATION_ZIP="$TMP_DIR/open_energy_planner.zip"
STAGING="$TMP_DIR/staging"
ART_JSON="$TMP_DIR/artifacts.json"
RUNS_JSON="$TMP_DIR/runs.json"
CHECKSUMS="$TMP_DIR/SHA256SUMS"

# Always get the latest release tag for the version number.
# This is an operator requirement: a dev build must show the latest release version.
TAG=$(curl -fsSL "https://api.github.com/repos/${REPO}/releases/latest" \
      | grep '"tag_name"' | head -1 | sed -E 's/.*"([^"]+)".*/\1/')
VERSION="${TAG#v}"
if [ -z "$VERSION" ]; then VERSION="0.5.0"; fi
echo "Version: $VERSION"

if [ -n "$GITHUB_TOKEN" ]; then
  API="https://api.github.com/repos/${REPO}"
  AUTH="Authorization: Bearer ${GITHUB_TOKEN}"
  if [ -z "${RUN_ID:-}" ]; then
    echo "Looking up latest successful Checks run with installation-bundle-amd64..."
    RUN_ID=$(python3 - "$RUNS_JSON" <<'PY'
import json, os, sys, urllib.request

TOKEN = os.environ.get("GITHUB_TOKEN", "")
REPO = "patrickvorgers/open-energy-planner"
HEADERS = {"Authorization": "Bearer " + TOKEN, "Accept": "application/vnd.github+json"}


def get(url):
    request = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(request) as response:
        return json.load(response)


for page in range(1, 21):
    runs = get(
        f"https://api.github.com/repos/{REPO}/actions/workflows/checks.yaml/runs"
        f"?branch=main&status=success&per_page=30&page={page}"
    )
    rows = runs.get("workflow_runs", [])
    for run in rows:
        run_id = run["id"]
        try:
            artifacts = get(
                f"https://api.github.com/repos/{REPO}/actions/runs/{run_id}/artifacts"
                "?per_page=100"
            )
        except Exception:
            continue
        if any(a.get("name") == "installation-bundle-amd64" for a in artifacts.get("artifacts", [])):
            print(run_id)
            sys.exit(0)
    if len(rows) < 30:
        break
PY
) || true
    if [ -z "$RUN_ID" ]; then
      echo "No successful run with installation-bundle-amd64 found."
      exit 1
    fi
  fi
  echo "Dev mode: run $RUN_ID"

  curl -fsSL -H "$AUTH" -H "Accept: application/vnd.github+json" \
       "${API}/actions/runs/${RUN_ID}/artifacts?per_page=100" -o "$ART_JSON"

  ART_ID=$(python3 - "$ART_JSON" <<'PY'
import json, sys
data = json.load(open(sys.argv[1]))
for artifact in data.get("artifacts", []):
    if artifact.get("name") == "installation-bundle-amd64":
        print(artifact["id"])
        break
PY
)
  if [ -z "$ART_ID" ]; then
    echo "Artifact installation-bundle-amd64 not found. Available artifacts:"
    python3 - "$ART_JSON" <<'PY' || true
import json, sys
data = json.load(open(sys.argv[1]))
for artifact in data.get("artifacts", []):
    print(" -", artifact.get("name"))
PY
    exit 1
  fi
  echo "Artifact id: $ART_ID"

  ZIP="$TMP_DIR/installation-bundle.zip"
  curl -fsSL -H "$AUTH" -H "Accept: application/vnd.github+json" \
       "${API}/actions/artifacts/${ART_ID}/zip" -o "$ZIP"

  ART_DIR="$TMP_DIR/artifact"
  mkdir -p "$ART_DIR"
  unzip -o -q "$ZIP" -d "$ART_DIR"
  FOUND=$(find "$ART_DIR" -name "ha-app-repository.tar.gz" | head -1)
  if [ -z "$FOUND" ]; then
    echo "ha-app-repository.tar.gz not found in artifact."
    exit 1
  fi
  cp "$FOUND" "$BUNDLE"
  INT_FOUND=$(find "$ART_DIR" -name "open_energy_planner.zip" | head -1)
  if [ -z "$INT_FOUND" ]; then
    echo "open_energy_planner.zip not found in artifact."
    exit 1
  fi
  cp "$INT_FOUND" "$INTEGRATION_ZIP"
else
  echo "Release mode: using release $TAG"
  BASE="https://github.com/${REPO}/releases/download/${TAG}"
  curl -fsSL -o "$BUNDLE" "${BASE}/ha-app-repository.tar.gz"
  curl -fsSL -o "$INTEGRATION_ZIP" "${BASE}/open_energy_planner.zip"
  curl -fsSL -o "$CHECKSUMS" "${BASE}/SHA256SUMS"
  (cd "$TMP_DIR" && grep "ha-app-repository.tar.gz" "$CHECKSUMS" | sha256sum -c -)
fi

echo "Extracting bundle..."
mkdir -p "$STAGING"
tar -xzf "$BUNDLE" -C "$STAGING"

BI=$(find "$STAGING" -path "*/src/open_energy_planner/build-info.json" | head -1)
SRC_DIR="$STAGING"
if [ -n "$BI" ]; then
  SRC_DIR=$(dirname "$(dirname "$(dirname "$BI")")")
fi

# Override version to the latest release tag (operator requirement, also for dev builds).
echo "Overriding version to $VERSION in app files..."
set_version() {
  python3 - "$1" "$VERSION" <<'PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
version = sys.argv[2]
for path in list(root.rglob("*.json")) + list(root.rglob("*.yaml")) + list(root.rglob("*.yml")):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        continue
    if isinstance(data, dict) and "version" in data:
        data["version"] = version
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY
}
set_version "$SRC_DIR"

NEW_BUILD=$(grep -rho '"build"[[:space:]]*:[[:space:]]*"[^"]*"' "$SRC_DIR" 2>/dev/null | head -1 | sed -E 's/.*"([^"]+)".*/\1/' || true)
echo "New build: ${NEW_BUILD:-unknown}"

# Prepare the integration in the private temp directory before touching the host.
INT_NEW="$TMP_DIR/integration-new"
echo "Preparing integration..."
mkdir -p "$INT_NEW"
unzip -o -q "$INTEGRATION_ZIP" -d "$INT_NEW"
if [ ! -d "$INT_NEW/custom_components/open_energy_planner" ]; then
  echo "Integration archive does not contain custom_components/open_energy_planner."
  exit 1
fi
set_version "$INT_NEW/custom_components/open_energy_planner"

# Find the running OEP container by an anchored name, or use the override.
if [ -z "$CONTAINER" ]; then
  CONTAINER=$(docker ps --format '{{.Names}}' \
    | grep -xiE '(app_local_open_energy_planner|addon_[0-9a-f]+_open_energy_planner|open-energy-planner|oep)' \
    | head -1 || true)
fi
if [ -z "$CONTAINER" ]; then
  echo "Running OEP container not found. Set CONTAINER to the exact container name."
  exit 1
fi
echo "Container: $CONTAINER"

echo "=== current build-info ==="
docker exec "$CONTAINER" cat /app/src/open_energy_planner/build-info.json 2>/dev/null || true

# Keep a recoverable copy of the installed app before replacing it.
APP_BACKUP="$TMP_DIR/app-backup"
echo "Backing up installed app..."
docker cp "$CONTAINER:$CONTAINER_PATH" "$APP_BACKUP"

restore_app() {
  echo "Restoring previous app files..."
  docker exec "$CONTAINER" find "$CONTAINER_PATH" -mindepth 1 -delete || true
  docker cp "$APP_BACKUP/." "$CONTAINER:$CONTAINER_PATH/" || true
}

echo "Replacing files in container..."
if ! docker exec "$CONTAINER" find "$CONTAINER_PATH" -mindepth 1 -delete; then
  restore_app
  exit 1
fi
if ! docker cp "$SRC_DIR/." "$CONTAINER:$CONTAINER_PATH/"; then
  restore_app
  exit 1
fi

echo "Restarting container..."
docker restart "$CONTAINER" >/dev/null

# Install the matching integration (custom_components) with a recoverable copy.
INT_BACKUP="$TMP_DIR/integration-backup"
if [ -d "$INTEGRATION_DIR" ]; then
  cp -a "$INTEGRATION_DIR" "$INT_BACKUP"
fi
echo "Installing integration to $INTEGRATION_DIR..."
restore_integration() {
  echo "Restoring previous integration..."
  rm -rf "$INTEGRATION_DIR"
  if [ -d "$INT_BACKUP" ]; then
    cp -a "$INT_BACKUP" "$INTEGRATION_DIR"
  fi
}
if ! { rm -rf "$INTEGRATION_DIR" && mkdir -p "$INTEGRATION_DIR" && cp -a "$INT_NEW/custom_components/open_energy_planner/." "$INTEGRATION_DIR/"; }; then
  restore_integration
  exit 1
fi
echo "Integration updated. Restart Home Assistant to load it."

echo "Verifying..."
RUNNING=$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null || true)
if [ "$RUNNING" != "true" ]; then
  echo "Verification failed: container $CONTAINER is not running."
  exit 1
fi
echo "=== build-info ==="
if ! LIVE_INFO=$(docker exec "$CONTAINER" cat "$CONTAINER_PATH/src/open_energy_planner/build-info.json"); then
  echo "Verification failed: build-info not readable in $CONTAINER."
  exit 1
fi
echo "$LIVE_INFO"
if [ -n "$NEW_BUILD" ]; then
  LIVE_BUILD=$(printf '%s' "$LIVE_INFO" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("build", ""))' 2>/dev/null || true)
  if [ "$LIVE_BUILD" != "$NEW_BUILD" ]; then
    echo "Verification failed: running build '$LIVE_BUILD' does not match expected build '$NEW_BUILD'."
    exit 1
  fi
fi

echo "=== done ==="
echo "DEPLOY_DONE"
