"""Verify the diagram renderer's batching, staging and raw-source boundaries."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import render_diagrams


class DiagramRenderingTests(unittest.TestCase):
    """Check subprocess boundaries without relying on Mermaid's own test suite."""

    def test_batch_and_raw_inputs_refresh_existing_assets_with_the_supplied_config(self):
        """Pass ordinary figures together and preserve an inner fence using raw input."""
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            targets = [directory / name for name in ("first.svg", "second.svg", "raw.svg")]
            sources = ["graph TD\nA --> B\n", "graph TD\nB --> C\n", "graph TD\n:::\n"]
            diagrams = dict(zip(targets, sources, strict=True))
            for target in targets:
                target.write_text("obsolete", encoding="utf-8")
            renderer, config = directory / "cli.js", directory / "browser.json"

            def run(command, *, check, input=None):
                """Write complete vendor-like output to each staged path."""
                self.assertTrue(check)
                self.assertEqual(command[:2], ["node", str(renderer.resolve())])
                self.assertEqual(command[command.index("-p") + 1], str(config.resolve()))
                self.assertTrue(all(target.read_text() == "obsolete" for target in targets))
                input_path = Path(command[command.index("-i") + 1])
                output = Path(command[command.index("-o") + 1])
                if input_path.suffix == ".md":
                    self.assertIsNone(input)
                    expected = "\n".join(f"```mermaid\n{source}```\n" for source in sources[:2])
                    self.assertEqual(input_path.read_text(encoding="utf-8"), expected)
                    for index, name in enumerate(("first", "second"), start=1):
                        self._write_svg(output.with_name(f"batch-{index}.svg"), name)
                else:
                    self.assertEqual(input_path, Path("-"))
                    self.assertEqual(input, sources[2].encode("utf-8"))
                    self._write_svg(output, "raw")

            with (
                patch.object(render_diagrams, "_diagram_sources", return_value=diagrams),
                patch.object(render_diagrams.subprocess, "run", side_effect=run) as execute,
            ):
                render_diagrams.render(renderer, config)
                self.assertEqual(execute.call_count, 2)
            for target in targets:
                self.assertIn(f">{target.stem}<", target.read_text(encoding="utf-8"))

    def test_incomplete_or_invalid_batch_never_replaces_any_published_asset(self):
        """A missing or non-SVG result leaves all previous assets in place."""
        for output_kind, message in (
            ("missing", "every expected diagram"),
            ("invalid", "produce an SVG"),
        ):
            with self.subTest(output_kind=output_kind), TemporaryDirectory() as temporary:
                directory = Path(temporary)
                first, second = directory / "first.svg", directory / "second.svg"
                for target in (first, second):
                    target.write_text("retained", encoding="utf-8")

                def run(command, *, check, kind=output_kind):
                    """Emulate a CLI that returns success without the complete expected SVGs."""
                    self.assertTrue(check)
                    output = Path(command[command.index("-o") + 1])
                    self._write_svg(output.with_name("batch-1.svg"), "new first")
                    if kind == "invalid":
                        output.with_name("batch-2.svg").write_text("<html/>", encoding="utf-8")

                with (
                    patch.object(
                        render_diagrams,
                        "_diagram_sources",
                        return_value={first: "graph TD\nA\n", second: "graph TD\nB\n"},
                    ),
                    patch.object(render_diagrams.subprocess, "run", side_effect=run),
                    self.assertRaisesRegex(ValueError, message),
                ):
                    render_diagrams.render(directory / "cli.js")
                self.assertEqual(first.read_text(encoding="utf-8"), "retained")
                self.assertEqual(second.read_text(encoding="utf-8"), "retained")

    @staticmethod
    def _write_svg(path, label):
        """Write a minimal SVG result with individually recognizable content."""
        path.write_text(
            f'<svg xmlns="http://www.w3.org/2000/svg"><text>{label}</text></svg>',
            encoding="utf-8",
        )
