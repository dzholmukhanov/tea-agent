"""Module entry point for ``python -m pdf_parser``."""

from __future__ import annotations

import sys

from pdf_parser.main import main

if __name__ == "__main__":
    sys.exit(main())
