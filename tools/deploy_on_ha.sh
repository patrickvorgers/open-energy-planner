#!/usr/bin/env bash
# Run this ON Home Assistant (via the SSH app / terminal).
# Mode A (dev build): set GITHUB_TOKEN (and optional RUN_ID).
# Mode B (release): leave GITHUB_TOKEN empty to use the latest GitHub release.
# Optional: CONTAINER selects the target, OEP_RECREATE supplies a direct Docker launch recipe.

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
CONTAINER_ID=$(docker inspect -f '{{.Id}}' "$CONTAINER")
HA_SLUG=""
if [[ "$CONTAINER" =~ ^(app|addon)_((local|[0-9a-f]+)_open_energy_planner)$ ]]; then
  HA_SLUG="${BASH_REMATCH[2]}"
  if ! command -v ha >/dev/null; then
    echo "Supervisor apps must be deployed from the Home Assistant terminal."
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

docker_field() {
  docker inspect -f "$1" "$CONTAINER"
}

data_mount() {
  docker_field '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Type}}|{{.Name}}|{{.Source}}|{{.RW}}{{end}}{{end}}'
}

IMAGE=$(docker_field '{{.Config.Image}}')
OLD_IMAGE=$(docker_field '{{.Image}}')
DATA_MOUNT=$(data_mount)
ARCH=$(docker image inspect -f '{{.Architecture}}' "$OLD_IMAGE")
if [[ ! "$DATA_MOUNT" =~ ^(bind|volume)\|[^\|]*\|[^\|]+\|true$ ]]; then
  echo "Deployment requires a persistent, writable /data mount."
  exit 1
fi
if [[ -z "$IMAGE" || "$IMAGE" == *@* || "$IMAGE" == sha256:* ]]; then
  echo "Deployment requires a taggable image reference."
  exit 1
fi

case "$ARCH" in
  amd64) HA_ARCH=amd64 ;;
  arm64) HA_ARCH=aarch64 ;;
  *)
    echo "Deployment requires AMD64 or ARM64."
    exit 1 ;;
esac

COMPOSE=()
APP_LABELS=()
if [ -n "$HA_SLUG" ]; then
  if [[ "${IMAGE##*/}" != *:* ]]; then
    echo "Expected a versioned Supervisor image tag."
    exit 1
  fi
  # The Supervisor still owns its installed release and expects its original tag.
  APP_LABELS=(--label "io.hass.arch=$HA_ARCH" --label io.hass.type=app
    --label "io.hass.version=${IMAGE##*:}" --label 'io.hass.name=Open Energy Planner App'
    --label 'io.hass.description=Local energy optimization for Home Assistant'
    --label "io.hass.url=https://github.com/$REPO")
else
  PROJECT=$(docker_field '{{index .Config.Labels "com.docker.compose.project"}}')
  if [ -n "$PROJECT" ]; then
    SERVICE=$(docker_field '{{index .Config.Labels "com.docker.compose.service"}}')
    WORKING_DIR=$(docker_field '{{index .Config.Labels "com.docker.compose.project.working_dir"}}')
    IFS=, read -ra CONFIG_FILES <<<"$(docker_field '{{index .Config.Labels "com.docker.compose.project.config_files"}}')"
    if [[ -z "$SERVICE" || ! -d "$WORKING_DIR" || "${#CONFIG_FILES[@]}" -eq 0 ]]; then
      echo "The original Compose configuration is required on this host."
      exit 1
    fi
    COMPOSE=(docker compose --project-name "$PROJECT" --project-directory "$WORKING_DIR")
    for config_file in "${CONFIG_FILES[@]}"; do
      COMPOSE+=(-f "$config_file")
    done
    EXPECTED_HASH=$(docker_field '{{index .Config.Labels "com.docker.compose.config-hash"}}')
    CONFIG_HASH=$("${COMPOSE[@]}" config --hash "$SERVICE")
    if [[ -z "$EXPECTED_HASH" || "$CONFIG_HASH" != "$SERVICE $EXPECTED_HASH" ||
          "$("${COMPOSE[@]}" ps --all --quiet "$SERVICE")" != "$CONTAINER_ID" ]]; then
      echo "Compose must resolve to the original configuration for exactly this container."
      exit 1
    fi
  elif [ -z "${OEP_RECREATE:-}" ] || [ ! -x "$OEP_RECREATE" ]; then
    echo "Set OEP_RECREATE to the executable Docker launch recipe for $CONTAINER."
    exit 1
  fi
  # The Supervisor entry point reads Supervisor options. Standalone uses its own app command.
  cat >>"$SRC_DIR/Dockerfile" <<'DOCKERFILE'

USER planner
CMD ["python", "-m", "open_energy_planner.app", "--live", "--host", "0.0.0.0", "--port", "8099", "--data", "/data"]
DOCKERFILE
fi

echo "Building replacement image before switching the app..."
BUILD_ARGS=(--iidfile "$TMP_DIR/image-id" --platform "linux/$ARCH" "${APP_LABELS[@]}" "$SRC_DIR")
if BUILDX_OUTPUT=$(LC_ALL=C docker buildx version 2>&1); then
  docker buildx build --load "${BUILD_ARGS[@]}"
else
  BUILDX_STATUS=$?
  case "$BUILDX_OUTPUT" in
    'docker: unknown command: docker buildx'*|"docker: 'buildx' is not a docker command"*)
      DOCKER_BUILDKIT=0 docker build "${BUILD_ARGS[@]}" ;;
    *)
      printf 'Could not check Docker Buildx: %s\n' "$BUILDX_OUTPUT" >&2
      exit "$BUILDX_STATUS" ;;
  esac
fi
NEW_IMAGE=$(cat "$TMP_DIR/image-id")
BUILD_COMMAND='from open_energy_planner.build_info import BUILD_INFO; print(BUILD_INFO["build"])'
if [[ -z "$NEW_BUILD" ||
      "$(docker run --rm --network none --entrypoint python3 "$NEW_IMAGE" -c "$BUILD_COMMAND")" != "$NEW_BUILD" ]]; then
  echo "Verification failed: replacement image does not load the expected build."
  exit 1
fi
if [[ "$(docker_field '{{.Id}}')" != "$CONTAINER_ID" || "$(data_mount)" != "$DATA_MOUNT" ]]; then
  echo "The target container or its data mount changed during the build."
  exit 1
fi

ROLLBACK_TAG="oep-deploy-previous:${TMP_DIR##*.}"
docker tag "$OLD_IMAGE" "$ROLLBACK_TAG"
echo "Previous image retained as $ROLLBACK_TAG."
docker tag "$NEW_IMAGE" "$IMAGE"
if [ -n "$HA_SLUG" ]; then
  if [ "$(docker_field '{{.State.Running}}')" = "true" ]; then
    ha apps stop "$HA_SLUG"
  fi
  ha apps start "$HA_SLUG"
elif [ "${#COMPOSE[@]}" -gt 0 ]; then
  "${COMPOSE[@]}" up --detach --no-deps --force-recreate --no-build --pull never "$SERVICE"
else
  "$OEP_RECREATE" "$CONTAINER" "$IMAGE"
fi

if [[ "$(docker_field '{{.Id}}')" == "$CONTAINER_ID" ||
      "$(docker_field '{{.Image}}')" != "$NEW_IMAGE" ||
      "$(docker_field '{{.State.Running}}')" != "true" || "$(data_mount)" != "$DATA_MOUNT" ]]; then
  echo "Verification failed: expected a running replacement with the new image and original /data."
  exit 1
fi
if ! LIVE_BUILD=$(docker exec -w "$CONTAINER_PATH" "$CONTAINER" python3 -c "$BUILD_COMMAND"); then
  echo "Verification failed: the app package does not import in $CONTAINER. Check dependencies and logs."
  exit 1
fi
echo "Loaded build identity: $LIVE_BUILD"
if [ "$LIVE_BUILD" != "$NEW_BUILD" ]; then
  echo "Verification failed: loaded build '$LIVE_BUILD' does not match expected build '$NEW_BUILD'."
  exit 1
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

echo "=== done ==="
echo "DEPLOY_DONE"
SUCCESS=1
