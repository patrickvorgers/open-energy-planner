"""Platform pins must stay stable, official, immutable and aligned with the real HA test runtime."""

from pathlib import Path

import pytest

from script.supervisor import provision_supervisor
from script.supervisor.platform_images import platform_pin


def test_core_acceptance_and_framework_share_identical_pinned_image():
    """Actual Supervisor installation and framework tests must execute the same official Core image bytes."""
    root = Path(__file__).resolve().parents[3]
    image, version = platform_pin("core")
    assert image.split("@", 1)[0].endswith(":" + version)
    assert (root / "Dockerfile.chain-test").read_text().splitlines()[0] == "FROM " + image


@pytest.mark.parametrize("version", ["dev", "latest", "2026.11.0b1", "2026.11.0-rc1", "2026.13.1"])
def test_platform_rejects_prereleases_and_mutable_tags(tmp_path, version):
    """Dependency proposals cannot select development, beta, release-candidate or unversioned platform images."""
    manifest = tmp_path / "Dockerfile"
    image = f"ghcr.io/home-assistant/home-assistant:{version}@sha256:" + "a" * 64
    manifest.write_text("FROM " + image + "\n")
    with pytest.raises(ValueError, match="official stable"):
        platform_pin("core", manifest)


@pytest.mark.parametrize(
    ("architecture", "repository", "machine"),
    [
        ("x86_64", "amd64", "qemux86-64"),
        ("aarch64", "aarch64", "qemuarm-64"),
        ("arm64", "aarch64", "qemuarm-64"),
    ],
)
def test_supervisor_image_and_machine_follow_native_architecture(
    monkeypatch, architecture, repository, machine
):
    """Both native hosts use their official Supervisor image for the same stable version."""
    monkeypatch.setattr(provision_supervisor.platform, "machine", lambda: architecture)
    service, selected_machine = provision_supervisor._supervisor_platform()
    image, version = platform_pin(service)
    assert selected_machine == machine
    assert image.startswith(f"ghcr.io/home-assistant/{repository}-hassio-supervisor:")
    assert version == platform_pin("supervisor")[1]


@pytest.mark.parametrize(
    ("service", "architecture"), [("supervisor", "amd64"), ("supervisor-arm64", "aarch64")]
)
@pytest.mark.parametrize("invalid_pin", ["opposite-architecture", "incomplete-digest"])
def test_supervisor_rejects_invalid_architecture_pins(tmp_path, service, architecture, invalid_pin):
    """Reject copied cross-architecture pins and truncated digests before image provisioning."""
    if invalid_pin == "opposite-architecture":
        architecture = "aarch64" if architecture == "amd64" else "amd64"
    digest = "a" * (63 if invalid_pin == "incomplete-digest" else 64)
    recipe = tmp_path / "Dockerfile"
    recipe.write_text(
        f"FROM ghcr.io/home-assistant/{architecture}-hassio-supervisor:2026.1.1@sha256:{digest}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="official stable release and SHA256 digest"):
        platform_pin(service, recipe)
