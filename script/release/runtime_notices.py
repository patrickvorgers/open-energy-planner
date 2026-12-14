"""Export original wheel notices from the actual standalone runtime."""

import importlib.metadata
import re
import sys
from pathlib import Path


def _literal_notice(title, text):
    """Wrap the original notice in a fence longer than any embedded fence."""
    width = max((len(run) for run in re.findall(r"`{3,}", text)), default=2) + 1
    fence = "`" * width
    return f"### {title}\n\n{fence}text\n{text}\n{fence}\n"


def _is_wheel_notice(file):
    """Recognize the wheel license directory and older notice filename conventions."""
    parts = file.parts
    if len(parts) >= 3 and parts[0].endswith(".dist-info") and parts[1] == "licenses":
        return True
    return file.name.lower().startswith(("license", "copying", "notice", "third_party_notices"))


sections = [
    "# Standalone runtime third-party notices\n",
    (
        "Generated from installed wheel metadata. Original notices follow unchanged. "
        "These components retain their own licences. AGPL-3.0-only applies to our code. "
        "The base image also retains Python/system notices in its installed files. "
        "Home Assistant is a separate runtime and is not bundled into the app package.\n"
    ),
]
wheel_metadata = (
    (distribution.metadata, distribution) for distribution in importlib.metadata.distributions()
)
for metadata, distribution in sorted(wheel_metadata, key=lambda wheel: wheel[0]["Name"]):
    version = metadata.get("Version") or distribution.version
    licence = metadata.get("License-Expression") or metadata.get("License", "See notices")
    sections.append(f"## {metadata['Name']} {version}\n\nMetadata: {licence}\n")
    files = distribution.files or []
    for file in files:
        if _is_wheel_notice(file):
            text = Path(distribution.locate_file(file)).read_text(
                encoding="utf-8", errors="replace"
            )
            sections.append(_literal_notice(file, text))
    if metadata["Name"] == "xgboost-cpu" and any(file.name.startswith("libgomp") for file in files):
        sections.append(
            "### Bundled GCC libgomp runtime\n\n"
            "Files: xgboost_cpu.libs/libgomp*.so*\n\n"
            "License: GPL-3.0-or-later WITH GCC-exception-3.1.\n\n"
            "Upstream licence reference: "
            "[GCC 14.2.0](https://github.com/gcc-mirror/gcc/tree/releases/gcc-14.2.0).\n"
        )
        for filename in ("libgomp-NOTICE.txt", "COPYING3", "COPYING.RUNTIME"):
            text = (Path(__file__).parent / "licenses" / filename).read_text(encoding="utf-8")
            sections.append(_literal_notice(f"GCC {filename}", text))
Path(sys.argv[1]).write_text("\n".join(sections), encoding="utf-8")
