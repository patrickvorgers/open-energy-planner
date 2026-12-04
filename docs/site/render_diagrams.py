"""Refresh static wiki diagrams with an explicitly installed Mermaid CLI."""

import argparse
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

from hooks import diagram_path, maintained_sources, mermaid_blocks


def _diagram_sources():
    """Collect each published diagram once using its canonical Markdown source digest."""
    diagrams = {}
    for guide in maintained_sources():
        if guide.suffix == ".md":
            for block in mermaid_blocks(guide.read_text(encoding="utf-8")):
                diagrams.setdefault(diagram_path(block.source), block.source)
    return diagrams


def _needs_raw_input(source):
    """Keep inner lines that the Mermaid CLI may mistake for a Markdown closing fence."""
    return not source.endswith("\n") or any(
        re.fullmatch(r"[`:]{3}", line.strip()) for line in source.splitlines()
    )


def _render_batch(command, directory, diagrams):
    """Use one Mermaid CLI browser to render every Markdown-safe definition."""
    if not diagrams:
        return {}
    source_file = directory / "diagrams.md"
    blocks = [f"```mermaid\n{source}```\n" for source in diagrams.values()]
    source_file.write_text("\n".join(blocks), encoding="utf-8")
    subprocess.run(
        [*command, "-i", str(source_file), "-o", str(directory / "batch.svg")], check=True
    )
    outputs = {
        target: directory / f"batch-{index}.svg" for index, target in enumerate(diagrams, start=1)
    }
    if set(directory.glob("batch-*.svg")) != set(outputs.values()):
        raise ValueError("Mermaid did not render every expected diagram")
    return outputs


def _render_raw(command, directory, diagrams):
    """Use the original raw-source mode when Markdown fencing cannot preserve a definition."""
    outputs = {}
    source_file = directory / "diagram.mmd"
    for index, (target, source) in enumerate(diagrams.items(), start=1):
        output = directory / f"raw-{index}.svg"
        source_file.write_text(source, encoding="utf-8")
        subprocess.run([*command, "-i", str(source_file), "-o", str(output)], check=True)
        outputs[target] = output
    return outputs


def render(cli, puppeteer_config=None):
    """Refresh all published figures and replace them only after a complete render."""
    diagrams = _diagram_sources()
    if not diagrams:
        return
    command = ["node", str(cli.resolve()), "-b", "white"]
    if puppeteer_config:
        command.extend(["-p", str(puppeteer_config.resolve())])
    target_directory = next(iter(diagrams)).parent
    target_directory.mkdir(parents=True, exist_ok=True)
    batch, raw = {}, {}
    for target, source in diagrams.items():
        (raw if _needs_raw_input(source) else batch)[target] = source
    with TemporaryDirectory(dir=target_directory) as temporary:
        directory = Path(temporary)
        outputs = _render_batch(command, directory, batch)
        outputs.update(_render_raw(command, directory, raw))
        for output in outputs.values():
            if ElementTree.parse(output).getroot().tag != "{http://www.w3.org/2000/svg}svg":
                raise ValueError("Mermaid did not produce an SVG diagram")
        for target, output in outputs.items():
            output.replace(target)


def main():
    """Render canonical Mermaid blocks without adding a runtime diagram service."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path, required=True, help="Mermaid CLI src/cli.js")
    parser.add_argument("--puppeteer-config", type=Path)
    args = parser.parse_args()
    render(args.cli, args.puppeteer_config)


if __name__ == "__main__":
    main()
