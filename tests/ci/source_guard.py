"""Share checked-out Python source and parsed syntax between CI ownership guards."""

import ast
from collections.abc import Iterator
from functools import cache, lru_cache
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_CHECKOUT_AREAS = (_ROOT / "src", _ROOT / "custom_components", _ROOT / "script")


@cache
def _checkout_source(path: Path) -> str:
    """Read an immutable checkout file once for this test process."""
    return path.read_text(encoding="utf-8")


def read_python_source(path: Path) -> str:
    """Keep generated fixtures live, including pytest tempdirs inside the checkout."""
    if any(path.is_relative_to(area) for area in _CHECKOUT_AREAS):
        return _checkout_source(path)
    return path.read_text(encoding="utf-8")


def python_sources(directory: Path) -> Iterator[tuple[Path, str]]:
    """Preserve the filesystem's discovery order and the actual paths in guard failures."""
    for path in directory.rglob("*.py"):
        yield path, read_python_source(path)


@lru_cache(maxsize=128)
def python_tree(source: str) -> ast.Module:
    """Parse exact source text once while it is hot. Consumers only inspect the tree."""
    return ast.parse(source)
