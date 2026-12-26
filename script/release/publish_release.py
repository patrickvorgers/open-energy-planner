"""Publish a staged matched release only after its original tested artifacts are ready."""

import hashlib
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from script.release.package_release import version_from_tag
from script.release.publish_app_repository import publish_app_repository

ARTIFACT_NAMES = ("open_energy_planner.zip", "ha-app-repository.tar.gz")
ASSET_NAMES = ("release-manifest.json", "SHA256SUMS", *ARTIFACT_NAMES)
RELEASE_TITLE = "Open Energy Planner"


def _verify_tested_assets(bundle, expected, previous, existing):
    """Check producer identity, digests and the exact original bytes of all staged assets."""
    manifest = json.loads((bundle / "release-manifest.json").read_text(encoding="utf-8"))
    if any(manifest.get(field) != value for field, value in expected.items()):
        raise ValueError("Release bundle identity differs from the tested release")
    hashes = manifest["artifacts"]
    if set(hashes) != set(ARTIFACT_NAMES) or any(
        hashlib.sha256((bundle / name).read_bytes()).hexdigest() != digest
        for name, digest in hashes.items()
    ):
        raise ValueError("Release bundle artifact checksum mismatch")
    sums = "".join(f"{hashes[name]}  {name}\n" for name in ARTIFACT_NAMES).encode()
    if (bundle / "SHA256SUMS").read_bytes() != sums:
        raise ValueError("Release bundle checksum list differs from its manifest")
    if any((previous / name).read_bytes() != (bundle / name).read_bytes() for name in existing):
        raise ValueError("Existing release asset differs from the original tested bundle")


def _release_status(tag):
    """Read release metadata and staged assets from GitHub."""
    return json.loads(
        subprocess.check_output(
            ["gh", "release", "view", tag, "--json", "assets,isDraft,isPrerelease,name"], text=True
        )
    )


def _admit_release(tag):
    """Check release visibility and channel before reading staged assets."""
    release = _release_status(tag)
    version = version_from_tag(tag)
    if "-" in version and not release["isPrerelease"]:
        raise ValueError("Mark a semantic prerelease as a GitHub prerelease before publication")
    existing = {asset["name"] for asset in release["assets"]} & set(ASSET_NAMES)
    if not release["isDraft"] and existing != set(ASSET_NAMES):
        raise ValueError("Create a draft release before publishing its installation channels")
    return release, version, existing


def _download_existing_assets(tag, existing, previous):
    """Download the exact staged copies together before any bundle or publication work."""
    previous.mkdir()
    if not existing:
        return
    command = ["gh", "release", "download", tag, "--dir", str(previous)]
    for name in sorted(existing):
        command.extend(["--pattern", name])
    subprocess.run(command, check=True)
    if {path.name for path in previous.iterdir()} != existing:
        raise ValueError("Staged release asset download is incomplete")


def _retained_attempt(previous, existing, run_number):
    """Use the attempt bound by the first uploaded asset from this workflow run."""
    if "release-manifest.json" not in existing:
        raise ValueError("Existing release assets have no bundle manifest")
    original = json.loads((previous / "release-manifest.json").read_text(encoding="utf-8"))
    build = original.get("build", "")
    parts = build.split(".") if isinstance(build, str) else []
    if len(parts) != 2 or parts[0] != str(run_number) or not parts[1].isdigit():
        raise ValueError("Release assets belong to another workflow run")
    return parts[1]


def _download_tested_bundle(run_id, attempt, bundle):
    """Retrieve the immutable output of the selected quality job attempt."""
    subprocess.run(
        [
            "gh",
            "run",
            "download",
            str(run_id),
            "--name",
            f"installation-bundle-amd64-{attempt}",
            "--dir",
            str(bundle),
        ],
        check=True,
    )


def _upload_missing_assets(tag, bundle, existing):
    """Stage the manifest first so a partial upload retains the producer identity."""
    for name in ASSET_NAMES:
        if name not in existing:
            subprocess.run(["gh", "release", "upload", tag, str(bundle / name)], check=True)


def _publish_release(tag, release):
    """Set the Marketplace-facing title on publication and recover a partially accepted edit."""
    if not release["isDraft"] and release["name"] == RELEASE_TITLE:
        return
    command = ["gh", "release", "edit", tag, "--title", RELEASE_TITLE]
    if release["isDraft"]:
        command.append("--draft=false")
    subprocess.run(command, check=True)
    release = _release_status(tag)
    if release["isDraft"]:
        raise ValueError("GitHub has not completed release publication")
    if release["name"] != RELEASE_TITLE:
        raise ValueError("GitHub release title differs from the publication title")


def publish(tag, run_id, run_number, attempt):
    """Publish a matched release after preserving its original tested assets.

    The manifest is uploaded first and binds retries to its original workflow
    attempt. Recovery requires that attempt's retained Actions artifact. A
    different workflow run, changed tag or conflicting asset fails before writes.
    The stable app channel is verified before the draft release becomes public.
    GitHub CLI supplies authentication through its existing environment.
    """
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    release, version, existing = _admit_release(tag)

    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        previous = root / "previous"
        _download_existing_assets(tag, existing, previous)
        if existing:
            attempt = _retained_attempt(previous, existing, run_number)

        bundle = root / "bundle"
        _download_tested_bundle(run_id, attempt, bundle)
        expected = {
            "version": version,
            "release_tag": tag,
            "revision": revision,
            "build": f"{run_number}.{attempt}",
            "source_state": "commit",
        }
        _verify_tested_assets(bundle, expected, previous, existing)
        _upload_missing_assets(tag, bundle, existing)
        if not release["isPrerelease"]:
            publish_app_repository(bundle, os.environ["GH_REPO"])
        _publish_release(tag, release)


if __name__ == "__main__":
    publish(
        os.environ["OEP_RELEASE_TAG"],
        os.environ["GITHUB_RUN_ID"],
        os.environ["GITHUB_RUN_NUMBER"],
        os.environ["OEP_BUILD_ATTEMPT"],
    )
