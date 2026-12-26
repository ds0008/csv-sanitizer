"""Streaming CSV validation with a bounded diagnostic sample."""

import csv
from itertools import chain
from dataclasses import dataclass, field


@dataclass
class Summary:
    total_rows: int = 0
    valid_rows: int = 0
    invalid_rows: int = 0
    errors: list[dict] = field(default_factory=list)
    omitted_errors: int = 0


def decode_utf8(stream):
    """Yield lines from a binary file, reporting absolute zero-based byte offsets."""
    offset = 0
    for raw in stream:
        try:
            line = raw.decode("utf-8", errors="strict")
            yield line.removeprefix("\ufeff") if offset == 0 else line
        except UnicodeDecodeError as exc:
            raise ValueError(f"Invalid UTF-8 at byte {offset + exc.start}") from exc
        offset += len(raw)


def _coerce(value, kind):
    if not value.strip():
        return None
    if kind is bool:
        options = {"true": True, "false": False, "1": True, "0": False}
        normalized = value.strip().lower()
        if normalized not in options:
            raise ValueError("expected boolean")
        return options[normalized]
    return kind(value)


def _normalizers(schema):
    result = {}
    for column, options in schema.items():
        if not isinstance(options, dict) or options.keys() - {"strip", "lowercase", "default"}:
            raise ValueError(f"invalid normalizer for {column!r}")
        for flag in ("strip", "lowercase"):
            if not isinstance(options.get(flag, False), bool):
                raise ValueError(f"{column!r}: {flag} must be a boolean")
        if not isinstance(options.get("default", ""), str):
            raise ValueError(f"{column!r}: default must be a string")
        result[column] = options.copy()
    return result


def validate_rows(stream, summary, *, required=(), rules=None, max_errors=100, on_error=None,
                  types=None, strict_header_order=False,
                  ignore_header_case=False, strict_duplicates=False,
                  max_rows=None, max_cell_length=None,
                  strip_cells=False, skip_empty_rows=False, normalizers=None):
    """Yield valid dicts from a text stream opened with newline="".

    Pass a fresh Summary and read it after iteration. Each rule takes a cell
    and returns None or a reason string. Rule columns are required. Row numbers
    refer to the starting physical line, including the header on line one.
    Header errors stop iteration before data rows count. Use on_error for a
    complete stream of diagnostics, including those beyond max_errors.
    With strict_header_order, declare all columns in required in order.
    ignore_header_case uses Unicode case folding for duplicate detection only.
    strict_duplicates raises ValueError after reporting all duplicate headers.
    Rules receive optionally normalized strings before coercion. Blank typed cells become None.
    max_rows caps data records read, including invalid ones. max_cell_length
    limits decoded characters per field, including headers, after CSV parsing.
    For binary files pass decode_utf8(file) as the stream.
    """
    if type(max_errors) is not int or max_errors < 0:
        raise ValueError("max_errors must be a nonnegative integer")
    for name, limit in (("max_rows", max_rows), ("max_cell_length", max_cell_length)):
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError(f"{name} must be a nonnegative integer or None")
    if not isinstance(strip_cells, bool) or not isinstance(skip_empty_rows, bool):
        raise ValueError("strip_cells and skip_empty_rows must be booleans")
    normalizers = _normalizers({} if normalizers is None else dict(normalizers))
    rules = dict(rules or {})
    types = dict(types or {})
    if any(kind not in (str, int, float, bool) for kind in types.values()):
        raise ValueError("Supported types are str, int, float and bool")
    columns = list(dict.fromkeys([*required, *rules, *types, *normalizers]))
    expected = set(columns)
    lines = iter(stream)
    first = next(lines, None)
    stream = () if first is None else chain([first.removeprefix("\ufeff")], lines)
    reader = csv.reader(stream, strict=True)

    def report(line, column, reason):
        error = {"row": line, "column": column, "reason": reason}
        if len(summary.errors) < max_errors:
            summary.errors.append(error)
        else:
            summary.omitted_errors += 1
        if on_error is not None:
            on_error(error.copy())

    try:
        header = next(reader, [])
    except csv.Error as exc:
        report(1, None, str(exc))
        return
    if not header:
        if expected:
            for name in sorted(expected):
                report(1, name, "missing header")
        return

    def oversized(cells, line, names=None):
        if max_cell_length is None:
            return False
        found = False
        for index, value in enumerate(cells):
            if len(value) > max_cell_length:
                column = names[index] if names is not None else None
                report(line, column, f"field {index + 1} exceeds max_cell_length={max_cell_length}")
                found = True
        return found

    if oversized(header, 1):
        return
    first_column = {}
    bad_header = False
    first_duplicate = None
    for position, name in enumerate(header, start=1):
        if not name.strip():
            report(1, name, "blank or duplicate header")
            bad_header = True
            continue
        key = name.casefold() if ignore_header_case else name
        if key in first_column:
            original = first_column[key]
            reason = "blank or duplicate header"
            if ignore_header_case or strict_duplicates:
                reason = (f"duplicate header {name!r} at column {position} "
                          f"conflicts with {header[original - 1]!r} at column {original}")
            report(1, name, reason)
            if first_duplicate is None:
                first_duplicate = reason
        else:
            first_column[key] = position
    missing = expected.difference(header)
    for name in sorted(missing):
        report(1, name, "missing header")
    if first_duplicate and strict_duplicates:
        raise ValueError(f"Duplicate CSV headers: {first_duplicate}")
    if missing or bad_header or first_duplicate:
        return

    if strict_header_order and header != columns:
        report(1, None, f"expected header order {columns}")
        return

    remaining = max_rows
    while remaining is None or remaining > 0:
        if remaining is not None:
            remaining -= 1
        line = reader.line_num + 1
        try:
            cells = next(reader)
        except StopIteration:
            return
        except csv.Error as exc:
            summary.total_rows += 1
            summary.invalid_rows += 1
            report(line, None, str(exc))
            return  # A malformed quote can consume subsequent physical lines.

        # Skipped records still consume the input budget. Never hide oversized fields.
        if skip_empty_rows and all(
            (max_cell_length is None or len(cell) <= max_cell_length) and not cell.strip()
            for cell in cells
        ):
            continue
        summary.total_rows += 1
        if len(cells) != len(header):
            summary.invalid_rows += 1
            report(line, None, f"expected {len(header)} cells, got {len(cells)}")
            continue
        if oversized(cells, line, header):
            summary.invalid_rows += 1
            continue
        if strip_cells:
            cells = [cell.strip() for cell in cells]
        row = dict(zip(header, cells))
        for column, options in normalizers.items():
            value = row[column]
            if options.get("strip") and not strip_cells:
                value = value.strip()
            if not value:
                value = options.get("default", "")
            row[column] = value.lower() if options.get("lowercase") else value
        valid = True
        for column, check in rules.items():
            reason = check(row[column])
            if reason is not None:
                report(line, column, reason)
                valid = False
        for column, kind in types.items():
            try:
                row[column] = _coerce(row[column], kind)
            except (ValueError, OverflowError):
                report(line, column, f"expected {kind.__name__}")
                valid = False
        if valid:
            summary.valid_rows += 1
            yield row
        else:
            summary.invalid_rows += 1
