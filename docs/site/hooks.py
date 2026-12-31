"""Build the site from maintained sources without publishing the application tree."""

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from mkdocs.structure.files import File, Files

ROOT = Path(__file__).resolve().parents[2]
PUBLIC = ROOT / "src/open_energy_planner/web/public"
SOURCE_URL = "https://github.com/patrickvorgers/open-energy-planner/blob/main/"
ROOT_DOCUMENTS = (
    "CONTRIBUTING.md",
    "AGENTS.md",
    "LICENSE",
    "NOTICE",
    "THIRD_PARTY_NOTICES.md",
)
SOURCE_PATTERNS = (
    "docs/users/*.md",
    "docs/development/*.md",
    "docs/development/images/**/*.png",
    "docs/assets/*.css",
    "docs/assets/*.js",
    "docs/assets/*.png",
    "docs/assets/oep-night-and-day-tariffs.yaml",
    "docs/assets/oep-octopus-uk-tariffs.yaml",
    "docs/assets/diagrams/*.svg",
    "docs/assets/SITE-LICENSES.txt",
    "design/*.md",
)
LINK = re.compile(r"(?<![!`])\[(!\[[^\]]*\]\([^)]*\)|[^\[\]]+)\]\(([^)]+)\)")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")


@dataclass(frozen=True)
class FencedBlock:
    """Retain source boundaries and whether a top-level Markdown fence was closed."""

    start: int
    end: int
    language: str
    source: str
    closed: bool


def _closes_fence(fence, information, opened):
    """Require the opening character and enough delimiters, followed only by whitespace."""
    return fence[0] == opened[0] and len(fence) >= len(opened) and not information.strip()


def fenced_blocks(markdown):
    """Ignore nested examples until the matching fence character and length close."""
    opening = None
    offset = 0
    for line in markdown.splitlines(keepends=True):
        line_start = offset
        offset += len(line)
        match = FENCE.fullmatch(line.rstrip("\r\n"))
        if match is None:
            continue
        fence, information = match.groups()
        if opening is None:
            if fence[0] != "`" or "`" not in information:
                opening = (line_start, offset, fence, information.strip())
            continue
        start, content_start, opened, language = opening
        if _closes_fence(fence, information, opened):
            yield FencedBlock(start, offset, language, markdown[content_start:line_start], True)
            opening = None
    if opening is not None:
        start, content_start, _, language = opening
        yield FencedBlock(start, len(markdown), language, markdown[content_start:], False)


def mermaid_blocks(markdown):
    """Share the same closed top-level diagram selection across authoring and publication."""
    return (
        block for block in fenced_blocks(markdown) if block.closed and block.language == "mermaid"
    )


def diagram_path(source):
    """Bind a diagram image to the exact normalized Mermaid source it illustrates."""
    digest = hashlib.sha256(source.replace("\r\n", "\n").strip().encode()).hexdigest()[:16]
    return ROOT / "docs/assets/diagrams" / f"{digest}.svg"


def render_diagrams(markdown, page):
    """Use committed SVGs so diagrams work offline and without browser JavaScript."""

    def replace(block):
        """Reject missing or stale diagrams rather than silently publishing raw code."""
        image = diagram_path(block.source)
        if not image.is_file():
            raise ValueError(f"Render the Mermaid diagram in {page.file.src_uri} first")
        relative = os.path.relpath(image, (ROOT / page.file.src_uri).parent).replace("\\", "/")
        headings = re.findall(r"^#{1,6} (.+)$", markdown[: block.start], re.MULTILINE)
        title = headings[-1] if headings else "Planning relationships"
        return (
            f"[![{title}: Diagram.]({relative})]({relative})\n\n"
            f"[Open full-size diagram]({relative}).\n\n"
            "<details>\n<summary>Diagram source (Mermaid)</summary>\n\n"
            f"```text\n{block.source.strip()}\n```\n\n</details>\n"
        )

    sections = []
    previous = 0
    for block in mermaid_blocks(markdown):
        sections.extend((markdown[previous : block.start], replace(block)))
        previous = block.end
    sections.append(markdown[previous:])
    return "".join(sections)


def maintained_sources():
    """List the canonical guides and assets shared by site publication and diagram rendering."""
    sources = [ROOT / name for name in ROOT_DOCUMENTS]
    sources.append(ROOT / "docs/index.md")
    for pattern in SOURCE_PATTERNS:
        sources.extend(path for path in ROOT.glob(pattern) if path.is_file())
    return sorted(sources)


def on_files(files, config):
    """Include only maintained guides, site assets and the original branded font files."""
    generated = Files(
        File.generated(config, path.relative_to(ROOT).as_posix(), abs_src_path=str(path))
        for path in maintained_sources()
    )
    for name in ("index.html", "start.mjs", "style.css"):
        generated.append(
            File.generated(
                config,
                "provisioning/" + name,
                abs_src_path=str(ROOT / "docs/site/provisioning" / name),
            )
        )
    for search_file in files:
        if search_file.src_uri in {"search/worker.js", "search/lunr.js"}:
            generated.append(search_file)
    for name in (
        "Outfit.ttf",
        "SpaceGrotesk.ttf",
        "outfit-OFL.txt",
        "spacegrotesk-OFL.txt",
        "sources.json",
    ):
        generated.append(
            File.generated(
                config, "assets/fonts/" + name, abs_src_path=str(PUBLIC / "fonts" / name)
            )
        )
    generated.append(
        File.generated(config, "assets/app.svg", abs_src_path=str(PUBLIC / "icons/app.svg"))
    )
    generated.append(
        File.generated(
            config,
            "index.html",
            content='<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Open Energy Planner</title><meta http-equiv="refresh" content="0;url=docs/"><a href="docs/">Open Energy Planner documentation</a></html>',
        )
    )
    return generated


def _local_repository_source(page, parts):
    """Resolve relative link targets that exist inside the repository."""
    if parts.scheme or parts.netloc or not parts.path or parts.path.startswith("/"):
        return None
    resolved = (ROOT / page.file.src_uri).parent.joinpath(unquote(parts.path)).resolve()
    return resolved if resolved.is_relative_to(ROOT) and resolved.exists() else None


def on_page_markdown(markdown, page, config, files):
    """Link code references to GitHub while keeping all included guide links local."""

    def source_link(match):
        """Rewrite only an existing repository file outside the published allowlist."""
        label, target = match.groups()
        parts = urlsplit(target)
        resolved = _local_repository_source(page, parts)
        if resolved is None:
            return match.group(0)
        relative = resolved.relative_to(ROOT).as_posix()
        if files.get_file_from_path(relative):
            return match.group(0)
        fragment = "#" + parts.fragment if parts.fragment else ""
        source_url = SOURCE_URL if resolved.is_file() else SOURCE_URL.replace("/blob/", "/tree/")
        return f"[{label}]({source_url}{relative}{fragment})"

    rendered = render_diagrams(markdown, page)
    sections = []
    previous = 0
    for block in fenced_blocks(rendered):
        sections.extend(
            (
                LINK.sub(source_link, rendered[previous : block.start]),
                rendered[block.start : block.end],
            )
        )
        previous = block.end
    sections.append(LINK.sub(source_link, rendered[previous:]))
    return "".join(sections)
