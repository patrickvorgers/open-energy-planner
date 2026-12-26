"""Release retries retain original tested bytes and reject mixed or corrupted assets."""

import hashlib
import json
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from script.release import publish_release


@pytest.fixture
def release_cli(tmp_path, monkeypatch):
    """Model GitHub downloads/uploads with real files and independent bundle identities."""
    bundles = {}
    for attempt in (1, 2):
        folder = tmp_path / str(attempt)
        folder.mkdir()
        hashes = {}
        for name in ("open_energy_planner.zip", "ha-app-repository.tar.gz"):
            contents = f"tested artifact {name}, attempt {attempt}".encode()
            (folder / name).write_bytes(contents)
            hashes[name] = hashlib.sha256(contents).hexdigest()
        (folder / "release-manifest.json").write_text(
            json.dumps(
                {
                    "version": "1.2.3",
                    "release_tag": "v1.2.3",
                    "build": f"42.{attempt}",
                    "revision": "a" * 40,
                    "source_state": "commit",
                    "artifacts": hashes,
                }
            ),
            encoding="utf-8",
        )
        (folder / "SHA256SUMS").write_bytes(
            "".join(f"{digest}  {name}\n" for name, digest in hashes.items()).encode()
        )
        bundles[str(attempt)] = folder
    state = {
        "assets": {},
        "uploads": [],
        "downloads": [],
        "staged_downloads": [],
        "missing_staged_asset": None,
        "fail_after": None,
        "is_draft": True,
        "is_prerelease": False,
        "app_failure": False,
        "publication_failure": None,
        "events": [],
        "tag": "v1.2.3",
        "title": "Open Energy Planner v1.2.3",
    }

    def output(arguments, **kwargs):
        """Return the checkout revision or currently published asset names."""
        if arguments == ["git", "rev-parse", "HEAD"]:
            return "a" * 40
        assert arguments == [
            "gh",
            "release",
            "view",
            state["tag"],
            "--json",
            "assets,isDraft,isPrerelease,name",
        ]
        return json.dumps(
            {
                "assets": [{"name": name} for name in state["assets"]],
                "isDraft": state["is_draft"],
                "isPrerelease": state["is_prerelease"],
                "name": state["title"],
            }
        )

    def run(arguments, **kwargs):
        """Transfer immutable bytes and optionally fail after GitHub accepted an upload."""
        assert kwargs["check"]
        if arguments[:3] == ["gh", "run", "download"]:
            assert arguments[3] == "1001"
            name = arguments[arguments.index("--name") + 1]
            state["downloads"].append(name)
            shutil.copytree(bundles[name.rsplit("-", 1)[1]], arguments[-1])
        elif arguments[:3] == ["gh", "release", "download"]:
            directory = Path(arguments[arguments.index("--dir") + 1])
            names = tuple(
                arguments[index + 1]
                for index, value in enumerate(arguments)
                if value == "--pattern"
            )
            state["staged_downloads"].append(names)
            for name in names:
                if name != state["missing_staged_asset"]:
                    (directory / name).write_bytes(state["assets"][name])
        elif arguments[:3] == ["gh", "release", "edit"]:
            expected = ["gh", "release", "edit", state["tag"], "--title", "Open Energy Planner"]
            if state["is_draft"]:
                expected.append("--draft=false")
            assert arguments == expected
            state["events"].append("publish-release" if state["is_draft"] else "repair-title")
            if state["publication_failure"] == "before":
                raise subprocess.CalledProcessError(1, arguments)
            if state["publication_failure"] != "ignored":
                state["is_draft"] = False
                state["title"] = arguments[arguments.index("--title") + 1]
            if state["publication_failure"] == "after":
                raise subprocess.CalledProcessError(1, arguments)
        else:
            assert arguments[:4] == ["gh", "release", "upload", "v1.2.3"]
            asset = Path(arguments[4])
            assert asset.name not in state["assets"]
            state["assets"][asset.name] = asset.read_bytes()
            state["uploads"].append(asset.name)
            if len(state["uploads"]) == state["fail_after"]:
                raise subprocess.CalledProcessError(1, arguments)

    monkeypatch.setattr(publish_release.subprocess, "check_output", output)
    monkeypatch.setattr(publish_release.subprocess, "run", run)
    monkeypatch.setenv("GH_REPO", "example/planner")
    state["app_publications"] = []

    def publish_app(bundle, repository):
        """Record publication only after the complete original bundle has been uploaded."""
        state["app_publications"].append(
            (json.loads((bundle / "release-manifest.json").read_text())["build"], repository)
        )
        assert set(state["assets"]) == {
            "release-manifest.json",
            "SHA256SUMS",
            "open_energy_planner.zip",
            "ha-app-repository.tar.gz",
        }
        state["events"].append("publish-app")
        if state["app_failure"]:
            raise ValueError("App publication failed")

    monkeypatch.setattr(publish_release, "publish_app_repository", publish_app)
    monkeypatch.setattr("script.release.publish_app_repository.publish_app_repository", publish_app)
    return state, bundles


def test_retry_before_any_upload_uses_successful_quality_attempt(release_cli, monkeypatch):
    """A publish-only retry selects the successful producer attempt before any manifest exists."""
    state, _ = release_cli
    for name, value in {
        "OEP_RELEASE_TAG": "v1.2.3",
        "GITHUB_RUN_ID": "1001",
        "GITHUB_RUN_NUMBER": "42",
        "GITHUB_RUN_ATTEMPT": "2",
        "OEP_BUILD_ATTEMPT": "1",
    }.items():
        monkeypatch.setenv(name, value)
    runpy.run_path(publish_release.__file__, run_name="__main__")
    assert state["title"] == "Open Energy Planner"
    assert state["downloads"] == ["installation-bundle-amd64-1"]
    assert json.loads(state["assets"]["release-manifest.json"])["build"] == "42.1"


def test_release_retry_feeds_original_packaged_bytes_to_repository_admission(
    release_cli, monkeypatch
):
    """The release command freezes the Markdown that every publication retry must preserve."""
    from script.release import package_release, publish_app_repository

    state, bundles = release_cli
    original = bundles["1"].with_name("packaged-attempt-one")
    release_notes = "- Fix charging at 20 °C.\r\n- Show literal `$(echo example)`.\r\n"

    notes_file = original.with_name("release-notes.json")
    notes_file.write_text(
        json.dumps({"tagName": "v1.2.3", "body": release_notes}), encoding="utf-8"
    )

    def source_identity(arguments, **kwargs):
        """Provide the immutable source identity to the real release command."""
        return "a" * 40 if arguments[:2] == ["git", "rev-parse"] else ""

    with monkeypatch.context() as packaging:
        packaging.setattr(package_release.subprocess, "check_output", source_identity)
        packaging.setattr(
            sys,
            "argv",
            [
                "package_release",
                str(original),
                "--build-number",
                "42.1",
                "--release-tag",
                "v1.2.3",
                "--release-notes-json",
                str(notes_file),
            ],
        )
        package_release.main()
        package_release.build(
            bundles["2"].with_name("packaged-attempt-two"),
            build_number="42.2",
            release_tag="v1.2.3",
            release_notes="These draft notes were edited after the original bundle was built.",
        )
    bundles["1"] = original
    bundles["2"] = bundles["2"].with_name("packaged-attempt-two")
    expected_manifest = (original / "release-manifest.json").read_bytes()
    expected_archive = (original / "ha-app-repository.tar.gz").read_bytes()
    expected_icon = (
        package_release.ROOT / "custom_components/open_energy_planner/brand/icon.png"
    ).read_bytes()
    record_app_publication = publish_release.publish_app_repository

    def admit_app(bundle, repository):
        """Run the genuine bundle reader on the same bytes already staged in the draft release."""
        manifest, files = publish_app_repository.bundle_files(bundle)
        assert state["assets"]["ha-app-repository.tar.gz"] == expected_archive
        assert files["release-manifest.json"] == state["assets"]["release-manifest.json"]
        assert files["release-manifest.json"] == expected_manifest
        assert files["open-energy-planner/icon.png"] == expected_icon
        assert files["open-energy-planner/CHANGELOG.md"].decode("utf-8") == (
            "## 1.2.3\n\n- Fix charging at 20 °C.\n- Show literal `$(echo example)`.\n"
        )
        assert manifest["build"] == "42.1"
        record_app_publication(bundle, repository)

    monkeypatch.setattr(publish_release, "publish_app_repository", admit_app)
    state["publication_failure"] = "before"
    with pytest.raises(subprocess.CalledProcessError):
        publish_release.publish("v1.2.3", "1001", "42", "1")
    assert state["is_draft"]

    state["publication_failure"] = None
    publish_release.publish("v1.2.3", "1001", "42", "2")
    assert state["downloads"] == ["installation-bundle-amd64-1"] * 2
    assert state["events"] == ["publish-app", "publish-release"] * 2
    assert len(state["uploads"]) == 4
    assert not state["is_draft"]


@pytest.mark.parametrize("fail_after", [None, 1, 2, 3, 4])
def test_release_publication_resumes_same_bytes_even_after_full_workflow_retry(
    release_cli, fail_after
):
    """Any partial upload resumes attempt one, even when attempt two built different bytes."""
    state, bundles = release_cli
    state["fail_after"] = fail_after
    if fail_after:
        with pytest.raises(subprocess.CalledProcessError):
            publish_release.publish("v1.2.3", "1001", "42", "1")
    else:
        publish_release.publish("v1.2.3", "1001", "42", "1")
    state["fail_after"] = None
    publish_release.publish("v1.2.3", "1001", "42", "2")
    assert state["downloads"] == ["installation-bundle-amd64-1"] * 2
    assert state["uploads"] == [
        "release-manifest.json",
        "SHA256SUMS",
        "open_energy_planner.zip",
        "ha-app-repository.tar.gz",
    ]
    assert state["assets"] == {
        "release-manifest.json": (bundles["1"] / "release-manifest.json").read_bytes(),
        "SHA256SUMS": (bundles["1"] / "SHA256SUMS").read_bytes(),
        "open_energy_planner.zip": (bundles["1"] / "open_energy_planner.zip").read_bytes(),
        "ha-app-repository.tar.gz": (bundles["1"] / "ha-app-repository.tar.gz").read_bytes(),
    }
    assert state["app_publications"][-1] == ("42.1", "example/planner")
    assert state["events"].index("publish-app") < state["events"].index("publish-release")
    assert state["events"].count("publish-release") == 1
    assert state["is_draft"] is False


@pytest.mark.parametrize(
    "failure", ["conflict", "missing_manifest", "other_run", "checksum", "sums", "revision"]
)
def test_release_conflicts_fail_before_any_upload(release_cli, failure):
    """Changed assets, wrong identity and damaged artifacts cannot create a mixed release."""
    state, bundles = release_cli
    original = bundles["1"]
    if failure in ("conflict", "missing_manifest", "other_run"):
        state["assets"] = {
            "release-manifest.json": (original / "release-manifest.json").read_bytes()
        }
        if failure == "conflict":
            state["assets"]["open_energy_planner.zip"] = b"another build"
        elif failure == "missing_manifest":
            state["assets"] = {"open_energy_planner.zip": b"unknown provenance"}
        else:
            state["assets"]["release-manifest.json"] = state["assets"][
                "release-manifest.json"
            ].replace(b"42.1", b"41.1")
    elif failure == "checksum":
        (original / "open_energy_planner.zip").write_bytes(b"corrupt download")
    elif failure == "sums":
        (original / "SHA256SUMS").write_bytes(b"incorrect checksums")
    else:
        path = original / "release-manifest.json"
        path.write_bytes(path.read_bytes().replace(b"a" * 40, b"b" * 40))
    before = dict(state["assets"])
    with pytest.raises(ValueError):
        publish_release.publish("v1.2.3", "1001", "42", "1")
    assert not state["uploads"]
    assert state["assets"] == before
    assert not state["app_publications"]


def test_numeric_tag_marked_as_prerelease_never_changes_stable_app_channel(release_cli):
    """GitHub's prerelease flag keeps a numeric-tag preview out of the stable app store."""
    state, _ = release_cli
    state["is_prerelease"] = True
    publish_release.publish("v1.2.3", "1001", "42", "1")
    assert len(state["uploads"]) == 4
    assert not state["app_publications"]
    assert state["is_draft"] is False
    assert state["events"] == ["publish-release"]


def test_app_publication_failure_keeps_integration_release_unpublished(release_cli):
    """An app-channel failure leaves uploaded integration assets in a private draft for retry."""
    state, _ = release_cli
    state["app_failure"] = True
    with pytest.raises(ValueError, match="App publication failed"):
        publish_release.publish("v1.2.3", "1001", "42", "1")
    assert state["is_draft"] is True
    assert state["events"] == ["publish-app"]
    assert len(state["uploads"]) == 4
    state["app_failure"] = False
    publish_release.publish("v1.2.3", "1001", "42", "2")
    assert state["events"] == ["publish-app", "publish-app", "publish-release"]
    assert state["is_draft"] is False
    assert len(state["uploads"]) == 4
    assert state["app_publications"][-1][0] == "42.1"


@pytest.mark.parametrize("failure", ["before", "after"])
def test_final_release_publication_retry_preserves_original_assets(release_cli, failure):
    """API failure or a lost success response resumes without replacing tested bytes."""
    state, _ = release_cli
    state["publication_failure"] = failure
    with pytest.raises(subprocess.CalledProcessError):
        publish_release.publish("v1.2.3", "1001", "42", "1")
    original = dict(state["assets"])
    state["publication_failure"] = None
    publish_release.publish("v1.2.3", "1001", "42", "2")
    assert state["assets"] == original
    assert len(state["uploads"]) == 4
    assert state["is_draft"] is False
    assert state["events"].count("publish-release") == (2 if failure == "before" else 1)


def test_retry_repairs_public_title_without_republishing_or_replacing_assets(release_cli):
    """A public release with the original assets may still need its title corrected."""
    state, _ = release_cli
    publish_release.publish("v1.2.3", "1001", "42", "1")
    original_assets = dict(state["assets"])
    state["title"] = "Open Energy Planner v1.2.3"

    publish_release.publish("v1.2.3", "1001", "42", "2")

    assert state["title"] == "Open Energy Planner"
    assert state["assets"] == original_assets
    assert len(state["uploads"]) == 4
    assert state["events"].count("publish-release") == 1
    assert state["events"][-1] == "repair-title"


def test_missing_staged_asset_after_batch_download_stops_before_bundle_fetch(release_cli):
    """A partially successful CLI download cannot publish or recover from a different bundle."""
    state, bundles = release_cli
    names = ("SHA256SUMS", "release-manifest.json")
    state["assets"] = {
        "SHA256SUMS": (bundles["1"] / "SHA256SUMS").read_bytes(),
        "release-manifest.json": (bundles["1"] / "release-manifest.json").read_bytes(),
    }
    state["missing_staged_asset"] = "SHA256SUMS"

    with pytest.raises(ValueError, match="Staged release asset download is incomplete"):
        publish_release.publish("v1.2.3", "1001", "42", "2")

    assert state["staged_downloads"] == [names]
    assert not state["downloads"]
    assert not state["uploads"]
    assert not state["events"]


def test_public_release_without_staged_assets_fails_before_writes(release_cli):
    """Premature public releases cannot start the staged distribution procedure."""
    state, _ = release_cli
    state["is_draft"] = False
    with pytest.raises(ValueError, match="draft release"):
        publish_release.publish("v1.2.3", "1001", "42", "1")
    assert not state["downloads"]
    assert not state["uploads"]
    assert not state["events"]


def test_semantic_prerelease_cannot_be_announced_as_a_stable_release(release_cli):
    """A prerelease tag with a stable GitHub flag fails before exposing unmatched channels."""
    state, _ = release_cli
    state["tag"] = "v1.2.3-beta.1"
    with pytest.raises(ValueError, match="GitHub prerelease"):
        publish_release.publish("v1.2.3-beta.1", "1001", "42", "1")
    assert not state["uploads"]
    assert not state["events"]


def test_success_requires_public_release_readback(release_cli):
    """An accepted edit that leaves the release in draft is not reported as successful."""
    state, _ = release_cli
    state["publication_failure"] = "ignored"
    with pytest.raises(ValueError, match="not completed"):
        publish_release.publish("v1.2.3", "1001", "42", "1")
    assert state["is_draft"] is True


def _assert_release_launcher(launcher):
    """The launcher forwards one explicit request without release privileges or reusable workflow calls."""
    assert "\n  workflow_dispatch:" in launcher
    assert "permissions: {}" in launcher
    assert "actions: write" in launcher
    assert "contents: write" not in launcher
    assert "run-name: Release request" in launcher
    assert "group: oep-release-request-${{ github.run_id }}" in launcher
    assert "uses: ./.github/workflows/checks.yaml" not in launcher


def _assert_release_triggers(workflow, triggers, dispatch):
    """Checks accepts only a tagged manual request with an explicit revision and request identity."""
    assert "\n  workflow_call:" not in triggers
    assert "\n  release:" not in triggers
    assert "inputs.release_tag != '' && 'Release Checks'" in workflow
    assert "format('oep-release-checks-{0}', github.run_id)" in workflow
    assert "format('pr-ci-{0}', github.event.pull_request.number || github.ref)" in workflow
    assert "release_revision:" in dispatch and "release_request_id:" in dispatch
    assert "python -m unittest discover -s script/ci/host_tests" in workflow
    assert "release_tag:" in dispatch and "required: false" in dispatch
    assert "default: ''" in dispatch


def _assert_release_publication(workflow, publication):
    """Publication runs only after successful full quality with serialized writes and the requested tag."""
    assert "OEP_BUILD_NUMBER: ${{ github.run_number }}.${{ github.run_attempt }}" in workflow
    assert "if: github.event_name == 'workflow_dispatch' && inputs.release_tag != ''" in publication
    assert "needs: quality" in publication
    assert (
        "concurrency:\n      group: oep-release-publication\n      cancel-in-progress: false"
        in publication
    )
    assert "OEP_RELEASE_TAG: ${{ inputs.release_tag }}" in publication


def test_release_workflow_requires_explicit_tag_request_after_quality():
    """The publication boundary is a deliberate tagged dispatch with successful full quality."""
    workflows = Path(__file__).resolve().parents[2] / ".github/workflows"
    workflow = (workflows / "checks.yaml").read_text(encoding="utf-8")
    triggers = workflow.split("\npermissions:", 1)[0]
    dispatch = triggers.split("\n  workflow_dispatch:\n", 1)[1]
    publication = workflow.split("\n  publish-release:\n", 1)[1]
    launcher = (workflows / "release.yaml").read_text(encoding="utf-8")
    _assert_release_launcher(launcher)
    _assert_release_triggers(workflow, triggers, dispatch)
    _assert_release_publication(workflow, publication)
