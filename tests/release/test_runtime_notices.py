"""Preserve wheel and native dependency licences in the standalone package notice."""

import importlib.metadata
import runpy
import sys
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest


def test_reads_each_installed_wheel_metadata_once(tmp_path, monkeypatch):
    """Read metadata once and retain original licences, including sibling and nested notices."""
    metadata_directory = tmp_path / "example_wheel-1.2.3.dist-info"
    notices_directory = metadata_directory / "licenses"
    notices_directory.mkdir(parents=True)
    (metadata_directory / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: Example Wheel\nVersion: 1.2.3\nLicense-Expression: MIT\n",
        encoding="utf-8",
    )
    (metadata_directory / "RECORD").write_text(
        "example_wheel-1.2.3.dist-info/licenses/LICENSE,,\n"
        "example_wheel-1.2.3.dist-info/licenses/AUTHORS,,\n"
        "example_wheel-1.2.3.dist-info/licenses/vendor/PYUPGRADE_LICENSE,,\n",
        encoding="utf-8",
    )
    vendor_directory = notices_directory / "vendor"
    vendor_directory.mkdir()
    vendor_licence = "Original bundled dependency licence.\n"
    (vendor_directory / "PYUPGRADE_LICENSE").write_text(vendor_licence, encoding="utf-8")
    authors_text = "Original contributing authors.\n"
    (notices_directory / "AUTHORS").write_text(authors_text, encoding="utf-8")
    licence_text = "Original installed licence.\n```text\nBundled notice.\n```\n"
    (notices_directory / "LICENSE").write_text(licence_text, encoding="utf-8")
    distribution = importlib.metadata.PathDistribution(metadata_directory)
    read_text = importlib.metadata.PathDistribution.read_text
    metadata_reads = []

    def observe(instance, name):
        """Read the real distribution file and count only this fixture's wheel metadata."""
        if instance is distribution and name == "METADATA":
            metadata_reads.append(name)
        return read_text(instance, name)

    monkeypatch.setattr(importlib.metadata.PathDistribution, "read_text", observe)
    monkeypatch.setattr(importlib.metadata, "distributions", lambda: [distribution])
    output = tmp_path / "notices.md"
    monkeypatch.setattr(sys, "argv", ["runtime_notices", str(output)])

    runpy.run_module("script.release.runtime_notices", run_name="__main__")

    text = output.read_text(encoding="utf-8")
    assert "## Example Wheel 1.2.3\n\nMetadata: MIT" in text
    assert f"````text\n{licence_text}\n````\n" in text
    assert "### example_wheel-1.2.3.dist-info/licenses/AUTHORS" in text
    assert f"```text\n{authors_text}\n```\n" in text
    assert "### example_wheel-1.2.3.dist-info/licenses/vendor/PYUPGRADE_LICENSE" in text
    assert f"```text\n{vendor_licence}\n```\n" in text
    assert metadata_reads == ["METADATA"]


@pytest.mark.parametrize("bundled_runtime", [False, True])
def test_wheel_notices_include_bundled_gcc_terms(tmp_path, monkeypatch, bundled_runtime):
    """Only wheels carrying libgomp add its original notice, GPL and runtime exception."""
    licence = tmp_path / "LICENSE"
    licence.write_text("Original wheel licence: \N{COPYRIGHT SIGN} Example.\n", encoding="utf-8")
    files = [PurePosixPath("xgboost_cpu.dist-info/licenses/LICENSE")]
    if bundled_runtime:
        files.append(PurePosixPath("xgboost_cpu.libs/libgomp-example.so.1.0.0"))
    package = SimpleNamespace(
        metadata={"Name": "xgboost-cpu", "License-Expression": "Apache-2.0"},
        version="3.4.1",
        files=files,
        locate_file=lambda _file: licence,
    )
    monkeypatch.setattr(importlib.metadata, "distributions", lambda: [package])
    output = tmp_path / "notices.md"
    monkeypatch.setattr(sys, "argv", ["runtime_notices", str(output)])
    runpy.run_module("script.release.runtime_notices", run_name="__main__")
    text = output.read_text(encoding="utf-8")
    assert "Metadata: Apache-2.0" in text
    assert "Original wheel licence: \N{COPYRIGHT SIGN} Example.\n" in text
    assert ("Bundled GCC libgomp runtime" in text) is bundled_runtime
    if bundled_runtime:
        assert "Files: xgboost_cpu.libs/libgomp*.so*" in text
        assert "GPL-3.0-or-later WITH GCC-exception-3.1" in text
        for filename in ("libgomp-NOTICE.txt", "COPYING3", "COPYING.RUNTIME"):
            original = Path("script/release/licenses", filename).read_text(encoding="utf-8")
            assert original in text


def test_wheel_notices_include_licence_files_outside_dist_info(tmp_path, monkeypatch):
    """Wheels such as numpy 2.5.5 can ship a LICENSE inside the package tree."""
    licence = tmp_path / "numpy" / "ma" / "LICENSE"
    licence.parent.mkdir(parents=True)
    licence_text = "Original package licence: \N{COPYRIGHT SIGN} Example.\n"
    licence.write_text(licence_text, encoding="utf-8")
    package = SimpleNamespace(
        metadata={"Name": "numpy", "License-Expression": "BSD-3-Clause"},
        version="2.5.5",
        files=[PurePosixPath("numpy/ma/LICENSE")],
        locate_file=lambda file: tmp_path / file,
    )
    monkeypatch.setattr(importlib.metadata, "distributions", lambda: [package])
    output = tmp_path / "notices.md"
    monkeypatch.setattr(sys, "argv", ["runtime_notices", str(output)])
    runpy.run_module("script.release.runtime_notices", run_name="__main__")
    text = output.read_text(encoding="utf-8")
    assert "## numpy 2.5.5\n\nMetadata: BSD-3-Clause" in text
    assert "### numpy/ma/LICENSE" in text
    assert licence_text in text
