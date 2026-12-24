"""Offline, stateless PDF text and metadata extraction engine.

This module MUST NEVER import any networking libraries. It supports ``pypdf``
when installed and falls back to a self-contained pure-Python PDF parser for
uncompressed and FlateDecode-compressed PDF streams so offline tests and
minimal environments work without external dependencies.
"""

from __future__ import annotations

import io
import os
import re
import stat
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Literal

try:
    import pypdf
except ImportError:  # pragma: no cover - exercised in offline environments without pypdf
    pypdf = None

DEFAULT_MAX_BYTES = 20 * 1024 * 1024  # 20 MiB
DEFAULT_MAX_PAGES = 200
PDF_MAGIC_HEADER = b"%PDF-"
_PDF_VERSION_RE = re.compile(rb"^%PDF-\d\.\d")
_OBJ_HEADER_RE = re.compile(rb"(\d+)\s+(\d+)\s+obj(?=[\s<\[\(/%])")
_REF_RE = re.compile(rb"(\d+)\s+\d+\s+R\b")
_PAGES_REF_RE = re.compile(rb"/Pages\s+(\d+)\s+\d+\s+R\b")
_INFO_REF_RE = re.compile(rb"/Info\s+(\d+)\s+\d+\s+R\b")
_TYPE_CATALOG_RE = re.compile(rb"/Type\s*/Catalog(?![A-Za-z0-9_])")
_TYPE_PAGES_RE = re.compile(rb"/Type\s*/Pages(?![A-Za-z0-9_])")
_TYPE_PAGE_RE = re.compile(rb"/Type\s*/Page(?![A-Za-z0-9_])")
_ENCRYPT_RE = re.compile(rb"/Encrypt(?![A-Za-z0-9_])")
_FLATE_RE = re.compile(rb"/FlateDecode(?![A-Za-z0-9_])")
_FILTER_RE = re.compile(rb"/Filter(?![A-Za-z0-9_])")
_LENGTH_DIRECT_RE = re.compile(rb"/Length\s+(\d+)(?!\s+\d+\s+R\b)")


class PDFParserError(Exception):
    """Base error for PDF parser failures."""

    code: str = "PDF_PARSER_ERROR"


class InvalidPDFError(PDFParserError):
    """Raised when input is empty, not a valid PDF, encrypted, or corrupt."""

    code: str = "INVALID_PDF"


class InputTooLargeError(PDFParserError):
    """Raised when input or decompressed content exceeds configured byte limits."""

    code: str = "INPUT_TOO_LARGE"


class TooManyPagesError(PDFParserError):
    """Raised when a PDF exceeds the configured maximum page count."""

    code: str = "TOO_MANY_PAGES"


class UnsafePathError(PDFParserError):
    """Raised when an input file path violates confinement or symlink rules."""

    code: str = "UNSAFE_PATH"


@dataclass(frozen=True)
class PDFMetadata:
    """Extracted document metadata matching ``docs/contracts/mcp-tools.md``."""

    title: str | None = None
    author: str | None = None

    def to_dict(self) -> dict[str, str | None]:
        return {
            "title": self.title,
            "author": self.author,
        }


@dataclass(frozen=True)
class PDFExtractionResult:
    """Extraction contract output. ``untrusted`` is strictly invariant ``True``."""

    page_count: int
    text: str
    metadata: PDFMetadata
    untrusted: Literal[True] = True

    def __post_init__(self) -> None:
        if self.untrusted is not True:
            raise ValueError("PDFExtractionResult.untrusted must always be True")
        if self.page_count < 0:
            raise ValueError("PDFExtractionResult.page_count must be non-negative")

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_count": self.page_count,
            "text": self.text,
            "metadata": self.metadata.to_dict(),
            "untrusted": True,
        }


@dataclass(frozen=True)
class _PDFObject:
    obj_num: int
    dictionary: bytes
    stream: bytes | None
    raw_body: bytes


def _validate_limits(max_bytes: int, max_pages: int) -> None:
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer")
    if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages <= 0:
        raise ValueError("max_pages must be a positive integer")


def _normalize_metadata_value(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).replace("\x00", "").strip()
    return text or None


def read_bounded_stream(stream: BinaryIO, *, max_bytes: int = DEFAULT_MAX_BYTES) -> bytes:
    """Read raw bytes from a binary stream without exceeding ``max_bytes``."""
    _validate_limits(max_bytes, 1)
    chunks: list[bytes] = []
    total = 0
    chunk_size = min(65536, max_bytes + 1)

    while True:
        remaining = (max_bytes + 1) - total
        if remaining <= 0:
            break
        chunk = stream.read(min(chunk_size, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > max_bytes:
            raise InputTooLargeError(f"PDF input exceeds maximum allowed size of {max_bytes} bytes")

    return b"".join(chunks)


def resolve_safe_input_path(input_path: str | Path, allowed_dir: str | Path) -> Path:
    """Validate that ``input_path`` is a regular file strictly inside ``allowed_dir``.

    Rejects NUL bytes, ``..`` path traversal segments, symlinks anywhere inside
    the allowed directory tree, paths outside ``allowed_dir``, and non-regular
    files (directories, FIFOs, sockets, device nodes).
    """
    raw_str = os.fspath(input_path)
    if not raw_str or "\x00" in raw_str:
        raise UnsafePathError("Input path is empty or contains NUL bytes")

    allowed_raw = Path(allowed_dir)
    if not allowed_raw.exists() or not allowed_raw.is_dir():
        raise UnsafePathError("Allowed input directory does not exist or is not a directory")
    allowed_root = allowed_raw.resolve(strict=True)

    candidate_raw = Path(raw_str)
    if ".." in candidate_raw.parts:
        raise UnsafePathError("Path traversal ('..') is not permitted")

    if candidate_raw.is_absolute():
        rel: Path | None = None
        for base in (allowed_raw, allowed_root):
            try:
                rel = candidate_raw.relative_to(base)
                break
            except ValueError:
                continue
        if rel is None:
            raise UnsafePathError("Input path escapes the allowed input directory")
    else:
        rel = candidate_raw

    if not rel.parts:
        raise UnsafePathError("Input path must point to a file, not the allowed directory itself")

    current = allowed_root
    for part in rel.parts:
        if part in {"", "."}:
            continue
        current = current / part
        if current.is_symlink():
            raise UnsafePathError(f"Symlink is not permitted in input path: {part}")

    if not current.exists():
        raise UnsafePathError("Input file does not exist")

    resolved = current.resolve(strict=True)
    if not resolved.is_relative_to(allowed_root) or resolved == allowed_root:
        raise UnsafePathError("Resolved input path escapes the allowed input directory")

    st = os.lstat(resolved)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise UnsafePathError("Input path must be a regular file")

    return resolved


def extract_pdf_file(
    input_path: str | Path,
    *,
    allowed_dir: str | Path,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_pages: int = DEFAULT_MAX_PAGES,
    use_pypdf: bool = True,
) -> PDFExtractionResult:
    """Safely read a confined PDF file and extract its text and metadata."""
    _validate_limits(max_bytes, max_pages)
    safe_path = resolve_safe_input_path(input_path, allowed_dir)

    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(safe_path, open_flags)
    except OSError as exc:
        raise UnsafePathError(f"Unable to safely open input file: {exc}") from exc

    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise UnsafePathError("Input path is not a regular file")
        if st.st_size > max_bytes:
            raise InputTooLargeError(
                f"PDF input size ({st.st_size} bytes) exceeds maximum allowed {max_bytes} bytes"
            )
        data = read_bounded_stream(handle, max_bytes=max_bytes)

    return extract_pdf_bytes(
        data,
        max_bytes=max_bytes,
        max_pages=max_pages,
        use_pypdf=use_pypdf,
    )


def extract_pdf_bytes(
    data: bytes | bytearray,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_pages: int = DEFAULT_MAX_PAGES,
    use_pypdf: bool = True,
) -> PDFExtractionResult:
    """Extract text, page count, and metadata from raw PDF bytes."""
    _validate_limits(max_bytes, max_pages)
    if not isinstance(data, (bytes, bytearray)):
        raise InvalidPDFError("PDF input must be bytes")
    raw = bytes(data)

    if not raw:
        raise InvalidPDFError("PDF input is empty")
    if len(raw) > max_bytes:
        raise InputTooLargeError(
            f"PDF input size ({len(raw)} bytes) exceeds maximum allowed {max_bytes} bytes"
        )
    if not raw.startswith(PDF_MAGIC_HEADER) or _PDF_VERSION_RE.match(raw) is None:
        raise InvalidPDFError("Input does not start with a valid %PDF- header")

    if use_pypdf and pypdf is not None:
        return _extract_with_pypdf(raw, max_pages=max_pages)

    max_decompressed_bytes = max(max_bytes * 4, 4 * 1024 * 1024)
    return _extract_with_fallback(
        raw,
        max_pages=max_pages,
        max_decompressed_bytes=max_decompressed_bytes,
    )


def _extract_with_pypdf(data: bytes, *, max_pages: int) -> PDFExtractionResult:
    assert pypdf is not None
    try:
        reader = pypdf.PdfReader(io.BytesIO(data), strict=False)
    except Exception as exc:
        raise InvalidPDFError(f"Failed to parse PDF: {exc}") from exc

    if reader.is_encrypted:
        raise InvalidPDFError("Encrypted PDFs are not supported")

    try:
        page_count = len(reader.pages)
    except Exception as exc:
        raise InvalidPDFError(f"Failed to read PDF pages: {exc}") from exc

    if page_count == 0:
        raise InvalidPDFError("PDF contains no pages")
    if page_count > max_pages:
        raise TooManyPagesError(
            f"PDF has {page_count} pages, exceeding maximum allowed {max_pages} pages"
        )

    page_texts: list[str] = []
    for page in reader.pages:
        try:
            extracted = (page.extract_text() or "").strip()
        except Exception as exc:
            raise InvalidPDFError(f"Failed to extract text from PDF page: {exc}") from exc
        if extracted:
            page_texts.append(extracted)

    raw_meta = reader.metadata
    title = _normalize_metadata_value(raw_meta.get("/Title") if raw_meta else None)
    author = _normalize_metadata_value(raw_meta.get("/Author") if raw_meta else None)

    return PDFExtractionResult(
        page_count=page_count,
        text="\n\n".join(page_texts),
        metadata=PDFMetadata(title=title, author=author),
        untrusted=True,
    )


# ---------------------------------------------------------------------------
# Pure-Python fallback PDF parser (uncompressed + FlateDecode streams)
# ---------------------------------------------------------------------------


def _skip_literal_string(data: bytes, start: int) -> int:
    """Return index immediately after balanced PDF literal string starting at ``start``."""
    n = len(data)
    i = start + 1
    depth = 1
    while i < n and depth > 0:
        ch = data[i]
        if ch == 0x5C:  # backslash escape
            i += 2
            continue
        if ch == 0x28:  # '('
            depth += 1
        elif ch == 0x29:  # ')'
            depth -= 1
        i += 1
    return i


def _extract_balanced_dict(data: bytes, start: int) -> tuple[bytes, int]:
    """Extract a balanced ``<< ... >>`` PDF dictionary starting at ``start``."""
    n = len(data)
    if start + 1 >= n or data[start : start + 2] != b"<<":
        return b"", start

    i = start + 2
    depth = 1
    while i < n and depth > 0:
        ch = data[i]
        if ch == 0x28:  # '('
            i = _skip_literal_string(data, i)
            continue
        if ch == 0x25:  # '%' comment
            nl = data.find(b"\n", i)
            i = n if nl == -1 else nl + 1
            continue
        if data[i : i + 2] == b"<<":
            depth += 1
            i += 2
            continue
        if data[i : i + 2] == b">>":
            depth -= 1
            i += 2
            continue
        i += 1
    return data[start:i], i


def _parse_indirect_objects(data: bytes) -> dict[int, _PDFObject]:
    """Scan PDF bytes linearly for top-level indirect objects."""
    objects: dict[int, _PDFObject] = {}
    pos = 0
    n = len(data)

    while pos < n:
        match = _OBJ_HEADER_RE.search(data, pos)
        if match is None:
            break
        obj_num = int(match.group(1))
        body_start = match.end()

        # Skip whitespace after "obj"
        cursor = body_start
        while cursor < n and data[cursor] in b" \t\r\n\x0c":
            cursor += 1

        dictionary = b""
        stream_bytes: bytes | None = None

        if data[cursor : cursor + 2] == b"<<":
            dictionary, cursor = _extract_balanced_dict(data, cursor)
            # Check for optional stream immediately following the dictionary
            ws_end = cursor
            while ws_end < n and data[ws_end] in b" \t\r\n\x0c":
                ws_end += 1
            if data[ws_end : ws_end + 6] == b"stream":
                stream_start = ws_end + 6
                if data[stream_start : stream_start + 2] == b"\r\n":
                    stream_start += 2
                elif stream_start < n and data[stream_start : stream_start + 1] in (b"\n", b"\r"):
                    stream_start += 1

                stream_end = -1
                length_match = _LENGTH_DIRECT_RE.search(dictionary)
                if length_match is not None:
                    declared_len = int(length_match.group(1))
                    candidate_end = stream_start + declared_len
                    if candidate_end <= n:
                        probe = data[candidate_end : candidate_end + 20].lstrip(b" \t\r\n")
                        if probe.startswith(b"endstream"):
                            stream_end = candidate_end
                if stream_end == -1:
                    stream_end = data.find(b"endstream", stream_start)
                if stream_end == -1:
                    raise InvalidPDFError(f"Unterminated stream in PDF object {obj_num}")

                stream_bytes = data[stream_start:stream_end]
                if stream_bytes.endswith(b"\r\n"):
                    stream_bytes = stream_bytes[:-2]
                elif stream_bytes.endswith((b"\n", b"\r")):
                    stream_bytes = stream_bytes[:-1]
                cursor = stream_end + len(b"endstream")

        endobj_pos = data.find(b"endobj", cursor)
        if endobj_pos == -1:
            break

        raw_body = data[body_start:endobj_pos].strip()
        objects[obj_num] = _PDFObject(
            obj_num=obj_num,
            dictionary=dictionary,
            stream=stream_bytes,
            raw_body=raw_body,
        )
        pos = endobj_pos + len(b"endobj")

    return objects


def _decode_stream(obj: _PDFObject, *, max_decompressed_bytes: int) -> bytes:
    if obj.stream is None:
        return b""
    if _FILTER_RE.search(obj.dictionary) is None:
        return obj.stream
    if _FLATE_RE.search(obj.dictionary) is not None:
        decompressor = zlib.decompressobj()
        try:
            output = decompressor.decompress(obj.stream, max_decompressed_bytes + 1)
            output += decompressor.flush()
        except zlib.error as exc:
            raise InvalidPDFError(f"Invalid FlateDecode stream in object {obj.obj_num}") from exc
        if len(output) > max_decompressed_bytes or decompressor.unconsumed_tail:
            raise InputTooLargeError("Decompressed PDF stream exceeds maximum safety limit")
        return output
    # Non-text or unsupported filters (e.g. DCTDecode image streams) are skipped safely.
    return b""


def _extract_array_refs(dictionary: bytes, key: bytes) -> list[int]:
    """Extract object references for a key whose value is ``N 0 R`` or ``[N 0 R ...]``."""
    pattern = re.compile(re.escape(key) + rb"\s*(\[[^\]]*\]|\d+\s+\d+\s+R\b)", re.DOTALL)
    match = pattern.search(dictionary)
    if match is None:
        return []
    return [int(ref.group(1)) for ref in _REF_RE.finditer(match.group(1))]


def _resolve_page_objects(
    objects: dict[int, _PDFObject],
    *,
    max_pages: int,
) -> list[_PDFObject]:
    """Return ordered Page objects using the Catalog/Pages tree when available."""
    catalog = next(
        (obj for obj in objects.values() if _TYPE_CATALOG_RE.search(obj.dictionary)),
        None,
    )
    if catalog is not None:
        pages_ref = _PAGES_REF_RE.search(catalog.dictionary)
        if pages_ref is not None:
            root_pages_num = int(pages_ref.group(1))
            ordered_pages: list[_PDFObject] = []
            visited: set[int] = set()

            def _walk(node_num: int) -> None:
                if node_num in visited:
                    return
                visited.add(node_num)
                node = objects.get(node_num)
                if node is None:
                    return
                if _TYPE_PAGES_RE.search(node.dictionary):
                    for kid_num in _extract_array_refs(node.dictionary, b"/Kids"):
                        _walk(kid_num)
                elif _TYPE_PAGE_RE.search(node.dictionary):
                    ordered_pages.append(node)
                    if len(ordered_pages) > max_pages:
                        raise TooManyPagesError(
                            f"PDF exceeds maximum allowed page count of {max_pages}"
                        )

            _walk(root_pages_num)
            if ordered_pages:
                return ordered_pages

    fallback_pages = [
        objects[num]
        for num in sorted(objects)
        if _TYPE_PAGE_RE.search(objects[num].dictionary) is not None
    ]
    if len(fallback_pages) > max_pages:
        raise TooManyPagesError(
            f"PDF has {len(fallback_pages)} pages, exceeding maximum allowed {max_pages} pages"
        )
    return fallback_pages


def _decode_pdf_bytes_to_text(raw: bytes) -> str:
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace")
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1", errors="replace")


def _unescape_pdf_literal(raw: bytes) -> bytes:
    """Decode PDF literal string escapes (without enclosing parentheses)."""
    out = bytearray()
    i = 0
    n = len(raw)
    simple_escapes = {
        ord("n"): 0x0A,
        ord("r"): 0x0D,
        ord("t"): 0x09,
        ord("b"): 0x08,
        ord("f"): 0x0C,
        ord("("): ord("("),
        ord(")"): ord(")"),
        ord("\\"): ord("\\"),
    }

    while i < n:
        ch = raw[i]
        if ch != 0x5C:  # '\'
            out.append(ch)
            i += 1
            continue

        i += 1
        if i >= n:
            break
        nxt = raw[i]
        if nxt == 0x0D:  # '\r' or '\r\n' line continuation
            i += 2 if i + 1 < n and raw[i + 1] == 0x0A else 1
            continue
        if nxt == 0x0A:  # '\n' line continuation
            i += 1
            continue
        if nxt in simple_escapes:
            out.append(simple_escapes[nxt])
            i += 1
            continue
        if 0x30 <= nxt <= 0x37:  # octal \ddd
            oct_digits = bytes([nxt])
            i += 1
            for _ in range(2):
                if i < n and 0x30 <= raw[i] <= 0x37:
                    oct_digits += bytes([raw[i]])
                    i += 1
                else:
                    break
            out.append(int(oct_digits, 8) & 0xFF)
            continue

        out.append(nxt)
        i += 1

    return bytes(out)


def _decode_pdf_hex_string(hex_body: bytes) -> bytes:
    cleaned = re.sub(rb"\s+", b"", hex_body)
    if len(cleaned) % 2 == 1:
        cleaned += b"0"
    try:
        return bytes.fromhex(cleaned.decode("ascii"))
    except ValueError:
        return b""


def _extract_dict_string_value(
    dictionary: bytes,
    key: bytes,
    objects: dict[int, _PDFObject],
) -> str | None:
    pattern = re.compile(re.escape(key) + rb"(?![A-Za-z0-9_])\s*")
    match = pattern.search(dictionary)
    if match is None:
        return None
    pos = match.end()
    if pos >= len(dictionary):
        return None

    return _read_string_at(dictionary, pos, objects)


def _read_string_at(buf: bytes, pos: int, objects: dict[int, _PDFObject]) -> str | None:
    n = len(buf)
    while pos < n and buf[pos] in b" \t\r\n\x0c":
        pos += 1
    if pos >= n:
        return None

    ch = buf[pos]
    if ch == 0x28:  # '('
        end = _skip_literal_string(buf, pos)
        inner = buf[pos + 1 : end - 1] if end > pos + 1 else b""
        return _normalize_metadata_value(_decode_pdf_bytes_to_text(_unescape_pdf_literal(inner)))
    if ch == 0x3C and buf[pos : pos + 2] != b"<<":  # '<hex>'
        end = buf.find(b">", pos + 1)
        if end == -1:
            return None
        decoded = _decode_pdf_hex_string(buf[pos + 1 : end])
        return _normalize_metadata_value(_decode_pdf_bytes_to_text(decoded))

    ref_match = _REF_RE.match(buf, pos)
    if ref_match is not None:
        target = objects.get(int(ref_match.group(1)))
        if target is not None:
            return _read_string_at(target.raw_body, 0, {})
    return None


def _extract_metadata(objects: dict[int, _PDFObject], data: bytes) -> PDFMetadata:
    info_matches = list(_INFO_REF_RE.finditer(data))
    if info_matches:
        info_num = int(info_matches[-1].group(1))
        info_obj = objects.get(info_num)
        if info_obj is not None and info_obj.dictionary:
            return PDFMetadata(
                title=_extract_dict_string_value(info_obj.dictionary, b"/Title", objects),
                author=_extract_dict_string_value(info_obj.dictionary, b"/Author", objects),
            )

    title: str | None = None
    author: str | None = None
    for obj in objects.values():
        if not obj.dictionary:
            continue
        if title is None:
            title = _extract_dict_string_value(obj.dictionary, b"/Title", objects)
        if author is None:
            author = _extract_dict_string_value(obj.dictionary, b"/Author", objects)
        if title is not None and author is not None:
            break

    return PDFMetadata(title=title, author=author)


def _tokenize_content_stream(stream: bytes) -> list[tuple[str, Any]]:
    """Tokenize a PDF content stream into strings, arrays, numbers, and operators."""
    tokens: list[tuple[str, Any]] = []
    i = 0
    n = len(stream)
    delimiters = set(b" \t\r\n\x0c()<>[]{}/%")

    while i < n:
        ch = stream[i]
        if ch in b" \t\r\n\x0c":
            i += 1
            continue
        if ch == 0x25:  # '%' comment
            nl = stream.find(b"\n", i)
            i = n if nl == -1 else nl + 1
            continue
        if ch == 0x28:  # '(' literal string
            end = _skip_literal_string(stream, i)
            inner = stream[i + 1 : end - 1] if end > i + 1 else b""
            tokens.append(("str", _decode_pdf_bytes_to_text(_unescape_pdf_literal(inner))))
            i = end
            continue
        if ch == 0x3C:  # '<' hex string or '<<' dict
            if stream[i : i + 2] == b"<<":
                i += 2
                continue
            end = stream.find(b">", i + 1)
            if end == -1:
                break
            decoded = _decode_pdf_hex_string(stream[i + 1 : end])
            tokens.append(("str", _decode_pdf_bytes_to_text(decoded)))
            i = end + 1
            continue
        if ch == 0x3E:
            i += 2 if stream[i : i + 2] == b">>" else 1
            continue
        if ch == 0x5B:  # '['
            tokens.append(("lbracket", "["))
            i += 1
            continue
        if ch == 0x5D:  # ']'
            tokens.append(("rbracket", "]"))
            i += 1
            continue
        if ch == 0x2F:  # '/Name'
            j = i + 1
            while j < n and stream[j] not in delimiters:
                j += 1
            tokens.append(("name", stream[i:j].decode("latin-1")))
            i = j
            continue

        j = i
        while j < n and stream[j] not in delimiters:
            j += 1
        word = stream[i:j].decode("latin-1")
        try:
            tokens.append(("num", float(word)))
        except ValueError:
            tokens.append(("op", word))
        i = j

    return tokens


def _extract_text_from_content_stream(stream: bytes) -> str:
    """Interpret PDF text-showing operators in a decoded content stream."""
    tokens = _tokenize_content_stream(stream)
    lines: list[str] = []
    current_parts: list[str] = []
    operand_stack: list[tuple[str, Any]] = []
    in_array = False
    array_items: list[tuple[str, Any]] = []

    def _flush_line() -> None:
        line = "".join(current_parts).strip()
        if line:
            lines.append(line)
        current_parts.clear()

    def _append_space_if_needed() -> None:
        if current_parts and not current_parts[-1].endswith((" ", "\t")):
            current_parts.append(" ")

    for kind, value in tokens:
        if kind == "lbracket":
            in_array = True
            array_items = []
            continue
        if kind == "rbracket":
            if in_array:
                operand_stack.append(("array", array_items))
                in_array = False
                array_items = []
            continue

        if in_array:
            array_items.append((kind, value))
            continue

        if kind != "op":
            operand_stack.append((kind, value))
            continue

        if value == "Tj":
            if operand_stack and operand_stack[-1][0] == "str":
                current_parts.append(operand_stack[-1][1])
        elif value in {"'", '"'}:
            _flush_line()
            if operand_stack and operand_stack[-1][0] == "str":
                current_parts.append(operand_stack[-1][1])
        elif value == "TJ":
            if operand_stack and operand_stack[-1][0] == "array":
                for item_kind, item_val in operand_stack[-1][1]:
                    if item_kind == "str":
                        current_parts.append(item_val)
                    elif item_kind == "num" and item_val <= -180:
                        _append_space_if_needed()
        elif value == "T*":
            _flush_line()
        elif value in {"Td", "TD"}:
            if len(operand_stack) >= 2 and operand_stack[-1][0] == "num":
                ty = operand_stack[-1][1]
                if ty != 0:
                    _flush_line()
                else:
                    _append_space_if_needed()
            else:
                _flush_line()
        elif value in {"Tm", "ET"}:
            _flush_line()

        operand_stack.clear()

    _flush_line()
    return "\n".join(lines)


def _extract_with_fallback(
    data: bytes,
    *,
    max_pages: int,
    max_decompressed_bytes: int,
) -> PDFExtractionResult:
    if _ENCRYPT_RE.search(data) is not None:
        raise InvalidPDFError("Encrypted PDFs are not supported")

    objects = _parse_indirect_objects(data)
    if not objects:
        raise InvalidPDFError("PDF contains no valid indirect objects")

    pages = _resolve_page_objects(objects, max_pages=max_pages)
    if not pages:
        raise InvalidPDFError("PDF contains no recognizable pages")

    page_texts: list[str] = []
    for page_obj in pages:
        content_refs = _extract_array_refs(page_obj.dictionary, b"/Contents")
        streams: list[bytes] = []
        for ref_num in content_refs:
            content_obj = objects.get(ref_num)
            if content_obj is not None:
                streams.append(
                    _decode_stream(content_obj, max_decompressed_bytes=max_decompressed_bytes)
                )
        if not streams and page_obj.stream is not None:
            streams.append(_decode_stream(page_obj, max_decompressed_bytes=max_decompressed_bytes))

        combined_stream = b"\n".join(streams)
        extracted = _extract_text_from_content_stream(combined_stream).strip()
        if extracted:
            page_texts.append(extracted)

    metadata = _extract_metadata(objects, data)
    return PDFExtractionResult(
        page_count=len(pages),
        text="\n\n".join(page_texts),
        metadata=metadata,
        untrusted=True,
    )
