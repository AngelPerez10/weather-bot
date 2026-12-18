"""Limit hand-written code, independent of local caches and generated builds."""

from pathlib import Path

LIMIT = 2000
ROOT = Path(__file__).resolve().parents[2]
DIRECTORIES = (
    "backend/deploy",
    "backend/migrations",
    "backend/scripts",
    "backend/src",
    "backend/tests",
    "backend/tools",
    "frontend/src",
    "frontend/scripts",
)
CODE = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".css", ".html", ".ps1", ".sql", ".sh"}


def test_no_source_exceeds_line_budget() -> None:
    sources = [
        path
        for directory in DIRECTORIES
        for path in (ROOT / directory).rglob("*")
        if path.suffix.lower() in CODE and path.is_file()
    ]
    sources.extend(
        path
        for directory in (ROOT, ROOT / "backend", ROOT / "frontend")
        for path in directory.glob("*")
        if path.suffix.lower() in CODE and path.is_file()
    )
    offenders = {}
    for path in sources:
        with path.open("rb") as source:
            lines = sum(1 for _ in source)
        if lines > LIMIT:
            offenders[str(path.relative_to(ROOT))] = lines
    assert not offenders, f"Split source files exceeding {LIMIT} lines: {offenders}"
