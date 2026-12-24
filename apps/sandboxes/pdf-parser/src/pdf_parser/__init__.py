"""Stateless, strictly offline PDF parser sandbox for tea-agent."""

from pdf_parser.extractor import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_PAGES,
    PDF_MAGIC_HEADER,
    InputTooLargeError,
    InvalidPDFError,
    PDFExtractionResult,
    PDFMetadata,
    PDFParserError,
    TooManyPagesError,
    UnsafePathError,
    extract_pdf_bytes,
    extract_pdf_file,
    read_bounded_stream,
    resolve_safe_input_path,
)

__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_PAGES",
    "InputTooLargeError",
    "InvalidPDFError",
    "PDFExtractionResult",
    "PDFMetadata",
    "PDFParserError",
    "PDF_MAGIC_HEADER",
    "TooManyPagesError",
    "UnsafePathError",
    "extract_pdf_bytes",
    "extract_pdf_file",
    "read_bounded_stream",
    "resolve_safe_input_path",
]
