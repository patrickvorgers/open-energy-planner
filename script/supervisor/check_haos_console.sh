#!/bin/sh
# Read only the platform and installed app state through the local HAOS CLI.
set -eu

if [ "$#" -ne 2 ] || [ -z "$1" ] || [ -z "$2" ]; then
    printf 'Usage: sh %s APP_SLUG EXPECTED_VERSION\n' "$0" >&2
    exit 2
fi

platform_version() {
    response=$(ha "$1" info --raw-json 2>/dev/null) || return 1
    printf '%s\n' "$response" | jq -er '
        select(.result == "ok") | .data.version | strings | select(length > 0)
    ' 2>/dev/null
}

if ! os_version=$(platform_version os) || ! core_version=$(platform_version core); then
    printf 'Could not verify local Home Assistant OS and Core versions.\n' >&2
    exit 1
fi

if ! apps=$(ha apps list --raw-json 2>/dev/null) || ! printf '%s\n' "$apps" |
    jq -e --arg slug "$1" --arg version "$2" '
        select(.result == "ok") | [.data.addons[] | select(.slug == $slug)]
        | length == 1 and (.[0] | .version == $version and .state == "started")
    ' >/dev/null 2>&1; then
    printf 'Could not verify the expected Open Energy Planner version in started state.\n' >&2
    exit 1
fi

printf 'Home Assistant OS %s, Core %s, Open Energy Planner %s started.\n' \
    "$os_version" "$core_version" "$2"
