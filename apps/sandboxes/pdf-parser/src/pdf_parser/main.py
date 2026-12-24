"""CLI entry point for the offline, stateless pdf-parser sandbox.

Supports reading raw PDF bytes from stdin (``--stdin``) or from a confined
ephemeral input directory (``--input <path> --allowed-dir <dir>``) and emits
the frozen JSON contract from ``docs/contracts/mcp-tools.md`` to stdout.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO, TextIO

from pdf_parser.extractor import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_PAGES,
    PDFParserError,
    extract_pdf_bytes,
    extract_pdf_file,
    read_bounded_stream,
)


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer") from exc
    if value <= 0:
        raise ValueError(f"Environment variable {name} must be positive")
    return value


def _default_allowed_dir() -> str:
    env_dir = os.environ.get("PDF_PARSER_INPUT_DIR", "").strip()
    if env_dir:
        return env_dir
    return str(Path(tempfile.gettempdir()) / "pdf-parser-input")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pdf-parser",
        description="Stateless, offline PDF text and metadata extractor.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--stdin",
        action="store_true",
        help="Read raw PDF bytes from standard input.",
    )
    source.add_argument(
        "--input",
        dest="input_path",
        help="Read PDF from a regular file confined inside the allowed ephemeral directory.",
    )
    parser.add_argument(
        "--allowed-dir",
        default=None,
        help="Allowed ephemeral directory for --input (default: $PDF_PARSER_INPUT_DIR).",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=None,
        help=f"Maximum PDF size in bytes (default: {DEFAULT_MAX_BYTES}).",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help=f"Maximum PDF page count (default: {DEFAULT_MAX_PAGES}).",
    )
    return parser


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    stdin: BinaryIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Execute the pdf-parser CLI and return a POSIX exit code."""
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    parser = build_parser()

    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return code

    try:
        max_bytes = (
            args.max_bytes
            if args.max_bytes is not None
            else _env_positive_int("PDF_PARSER_MAX_BYTES", DEFAULT_MAX_BYTES)
        )
        max_pages = (
            args.max_pages
            if args.max_pages is not None
            else _env_positive_int("PDF_PARSER_MAX_PAGES", DEFAULT_MAX_PAGES)
        )

        if args.stdin:
            in_stream = sys.stdin.buffer if stdin is None else stdin
            pdf_bytes = read_bounded_stream(in_stream, max_bytes=max_bytes)
            result = extract_pdf_bytes(
                pdf_bytes,
                max_bytes=max_bytes,
                max_pages=max_pages,
            )
        else:
            allowed_dir = args.allowed_dir or _default_allowed_dir()
            result = extract_pdf_file(
                args.input_path,
                allowed_dir=allowed_dir,
                max_bytes=max_bytes,
                max_pages=max_pages,
            )
    except PDFParserError as exc:
        err.write(json.dumps({"error": {"code": exc.code, "message": str(exc)}}) + "\n")
        return 2
    except ValueError as exc:
        err.write(json.dumps({"error": {"code": "INVALID_CONFIG", "message": str(exc)}}) + "\n")
        return 2

    out.write(json.dumps(result.to_dict(), ensure_ascii=False) + "\n")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(argv)


if __name__ == "__main__":
    sys.exit(main())
