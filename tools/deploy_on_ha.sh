#!/usr/bin/env bash
# Run this ON Home Assistant (via the SSH app / terminal).
# Mode A (dev build): set GITHUB_TOKEN (and optional RUN_ID).
# Mode B (release): leave GITHUB_TOKEN empty to use the latest GitHub release.
# Optional: set CONTAINER to force the target container name.

set -euo pipefail

REPO="patrickvorgers/open-energy-planner"
GITHUB_TOKEN="${GITHUB_TOKEN:-}"
export GITHUB_TOKEN
TOOLS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONTAINER_PATH="/app"
CONTAINER="${CONTAINER:-}"
INTEGRATION_DIR="/config/custom_components/open_energy_planner"

# Include stopped app containers so discovery cannot silently select a second installation.
if [ -z "$CONTAINER" ]; then
  CONTAINER_NAMES=$(docker ps -a --format '{{.Names}}')
  CONTAINER=$(grep -xiE '(app_local_open_energy_planner|(app|addon)_[0-9a-f]+_open_energy_planner|open-energy-planner|oep)' <<<"$CONTAINER_NAMES" || true)
  if [[ "$CONTAINER" == *$'\n'* ]]; then
    echo "Multiple OEP containers found. Set CONTAINER to the exact container name."
    exit 1
  fi
fi
if [ -z "$CONTAINER" ]; then
  echo "OEP container not found. Set CONTAINER to the exact container name."
  exit 1
fi
RUNNING=$(docker inspect -f '{{.State.Running}}' "$CONTAINER")
HA_SLUG=""
if [ "$RUNNING" != "true" ]; then
  if [[ "$CONTAINER" =~ ^(app|addon)_((local|[0-9a-f]+)_open_energy_planner)$ ]]; then
    HA_SLUG="${BASH_REMATCH[2]}"
  else
    echo "OEP container $CONTAINER is stopped. Start it before deploying."
    exit 1
  fi
  if ! command -v ha >/dev/null; then
    echo "Stopped Supervisor apps must be deployed from the Home Assistant terminal."
    exit 1
  fi
fi
echo "Container: $CONTAINER"

TMP_DIR="$(mktemp -d /tmp/oep-deploy.XXXXXX)"
SUCCESS=0
cleanup() {
  if [ "$SUCCESS" = "1" ]; then
    rm -rf "$TMP_DIR"
  else
    echo "Deployment did not finish. Backups and files are kept in $TMP_DIR"
  fi
}
trap cleanup EXIT
BUNDLE="$TMP_DIR/ha-app-repository.tar.gz"
INTEGRATION_ZIP="$TMP_DIR/open_energy_planner.zip"
STAGING="$TMP_DIR/staging"
ART_JSON="$TMP_DIR/artifacts.json"
CHECKSUMS="$TMP_DIR/SHA256SUMS"
ART_ID=""
BUNDLE_BUILD=""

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
    echo "Looking up latest tested Checks bundle for the current main tree..."
    if ! SELECTION=$(python3 "$TOOLS_DIR/select_deploy_bundle.py"); then
      exit 1
    fi
    read -r RUN_ID ART_ID BUNDLE_BUILD <<<"$SELECTION"
    if [[ ! "$RUN_ID" =~ ^[1-9][0-9]*$ ||
          ! "$ART_ID" =~ ^[1-9][0-9]*$ ||
          ! "$BUNDLE_BUILD" =~ ^[1-9][0-9]*\.[1-9][0-9]*$ ]]; then
      echo "Checks bundle selection returned incomplete evidence."
      exit 1
    fi
  fi
  echo "Dev mode: run $RUN_ID"

  if [ -z "${ART_ID:-}" ]; then
    curl -fsSL -H "$AUTH" -H "Accept: application/vnd.github+json" \
         "${API}/actions/runs/${RUN_ID}/artifacts?per_page=100" -o "$ART_JSON"

    ART_ID=$(python3 - "$ART_JSON" <<'PY'
import json, sys
data = json.load(open(sys.argv[1]))
for artifact in data.get("artifacts", []):
    if artifact.get("name") == "installation-bundle-amd64" and artifact.get("expired") is False:
        print(artifact["id"])
        break
PY
)
    if [ -z "$ART_ID" ]; then
      echo "Unexpired artifact installation-bundle-amd64 not found. Available artifacts:"
      python3 - "$ART_JSON" <<'PY' || true
import json, sys
data = json.load(open(sys.argv[1]))
for artifact in data.get("artifacts", []):
    print(" -", artifact.get("name"))
PY
      exit 1
    fi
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
if [ -n "$BUNDLE_BUILD" ] && [ "$NEW_BUILD" != "$BUNDLE_BUILD" ]; then
  echo "Verification failed: bundle build '${NEW_BUILD:-unknown}' does not match selected Checks build '$BUNDLE_BUILD'."
  exit 1
fi

# Prepare the integration in the private temp directory before touching the host.
# open_energy_planner.zip holds manifest.json, build-info.json and the component files at its root.
INT_NEW="$TMP_DIR/integration-new"
echo "Preparing integration..."
mkdir -p "$INT_NEW"
unzip -o -q "$INTEGRATION_ZIP" -d "$INT_NEW"
if [ ! -f "$INT_NEW/manifest.json" ]; then
  echo "Integration archive does not contain manifest.json at its root."
  exit 1
fi
set_version "$INT_NEW"

if [ -n "$HA_SLUG" ]; then
  # Build from the tested payload so Supervisor can recreate the stopped app.
  IMAGE=$(docker inspect -f '{{.Config.Image}}' "$CONTAINER")
  OLD_IMAGE=$(docker inspect -f '{{.Image}}' "$CONTAINER")
  DATA_MOUNT=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Type}}{{end}}{{end}}' "$CONTAINER")
  ARCH=$(docker image inspect -f '{{.Architecture}}' "$OLD_IMAGE")
  if [[ "$IMAGE" != *":$VERSION" || ( "$DATA_MOUNT" != bind && "$DATA_MOUNT" != volume ) || "$ARCH" != amd64 ]]; then
    echo "Cannot recover the stopped app without a matching image tag, persistent /data, and AMD64."
    exit 1
  fi
  docker build --iidfile "$TMP_DIR/image-id" \
    --label io.hass.arch=amd64 --label io.hass.type=app --label "io.hass.version=$VERSION" \
    --label 'io.hass.name=Open Energy Planner App' \
    --label 'io.hass.description=Local energy optimization for Home Assistant' \
    --label "io.hass.url=https://github.com/$REPO" "$SRC_DIR"
  NEW_IMAGE=$(cat "$TMP_DIR/image-id")
  ROLLBACK_TAG="oep-deploy-previous:${TMP_DIR##*.}"
  docker tag "$OLD_IMAGE" "$ROLLBACK_TAG"
  echo "Previous image retained as $ROLLBACK_TAG."
  docker tag "$NEW_IMAGE" "$IMAGE"
  ha apps start "$HA_SLUG"
  if [ "$(docker inspect -f '{{.Image}}' "$CONTAINER")" != "$NEW_IMAGE" ]; then
    echo "Verification failed: Supervisor did not start the new image."
    exit 1
  fi
else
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
fi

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
if ! { rm -rf "$INTEGRATION_DIR" && mkdir -p "$INTEGRATION_DIR" && cp -a "$INT_NEW/." "$INTEGRATION_DIR/"; }; then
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
# Start a fresh process in the container so the installed files must import with the existing image dependencies.
if ! LIVE_BUILD=$(docker exec -w "$CONTAINER_PATH" "$CONTAINER" python3 -c 'from open_energy_planner.build_info import BUILD_INFO; print(BUILD_INFO["build"])'); then
  echo "Verification failed: the app package does not import in $CONTAINER. Check dependencies and logs."
  exit 1
fi
echo "Loaded build identity: $LIVE_BUILD"
if [ -n "$NEW_BUILD" ] && [ "$LIVE_BUILD" != "$NEW_BUILD" ]; then
  echo "Verification failed: loaded build '$LIVE_BUILD' does not match expected build '$NEW_BUILD'."
  exit 1
fi

echo "=== done ==="
echo "DEPLOY_DONE"
SUCCESS=1
