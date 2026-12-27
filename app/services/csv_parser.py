"""Tabular ingestion with bank-statement header adapters.

Real exports (HDFC/ICICI/SBI/Kotak statements, generic Excel downloads) do
not use our canonical column names and sometimes put title rows above the
header or split money into Debit/Credit columns. This parser:

1. reads CSV or XLSX entirely as text (raw values survive for audit),
2. finds the header row (scanning the first 15 rows for known aliases),
3. maps aliases (Description→merchant, Narration→merchant, Ref No→txn_id…),
4. synthesizes ``amount`` from Debit/Credit columns when needed,
5. folds unknown columns into ``notes`` so nothing is silently lost,
6. fills canonical defaults for optional columns (currency/status/category/
   account_id/notes/txn_id) and only hard-fails when date, merchant or any
   amount source is missing.
"""

import os
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional

import pandas as pd

CANONICAL_COLUMNS = ["txn_id", "date", "merchant", "amount", "currency", "status", "category", "account_id", "notes"]
REQUIRED_COLUMNS = set(CANONICAL_COLUMNS)  # legacy name kept for importers

# normalized header (lowercase, punctuation collapsed) -> canonical name
HEADER_ALIASES: Dict[str, str] = {}


def _register(canonical: str, variants: List[str]) -> None:
    for v in variants:
        HEADER_ALIASES[v] = canonical


_register("date", ["date", "txn date", "transaction date", "value date", "posting date", "dt", "date time", "booked date"])
_register("merchant", [
    "merchant", "description", "narration", "particulars", "details", "transaction details",
    "beneficiary", "payee", "name", "scheme name", "instrument", "counterparty",
])
_register("txn_id", [
    "txn id", "transaction id", "trans id", "ref no", "ref number", "reference no",
    "reference number", "cheque no", "chq no", "utr no", "utr", "transaction ref", "ref",
])
_register("amount", ["amount", "txn amount", "transaction amount", "amt", "value", "net amount", "transaction value"])
_register("currency", ["currency", "curr", "ccy", "cur"])
_register("status", ["status", "state", "txn status", "transaction status"])
_register("category", ["category", "cat", "classification"])
_register("account_id", [
    "account id", "account no", "account number", "acc no", "account", "folio", "folio no",
])
_register("notes", ["notes", "note", "remarks", "remark", "comments", "comment", "memo"])
# Money split columns (synthesized into amount when amount is absent).
_register("debit", ["debit", "withdrawal", "dr", "debit amount"])
_register("credit", ["credit", "deposit", "cr", "credit amount"])


class CSVParserError(Exception):
    pass


def _normalize_header(raw: Any) -> str:
    text = str(raw or "").strip().lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _canonical_for(header: str) -> Optional[str]:
    normalized = _normalize_header(header)
    if normalized in HEADER_ALIASES:
        return HEADER_ALIASES[normalized]
    compact = normalized.replace(" ", "")
    for alias, canonical in HEADER_ALIASES.items():
        if alias.replace(" ", "") == compact:
            return canonical
    return None


def _parse_money_to_decimal(value: Any) -> Decimal:
    text = str(value or "").strip().replace(",", "").replace(" ", "")
    text = re.sub(r"(?i)\$|₹|€|rs\.?|inr|usd|eur", "", text).strip()
    if text in ("", "-", "()"):
        return Decimal("0")
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1]
    try:
        amount = Decimal(text)
    except (InvalidOperation, ValueError):
        return Decimal("0")
    return -abs(amount) if negative else amount


def _read_grid(file_path: str) -> List[List[str]]:
    """Read the whole sheet/file as a grid of strings (header row unknown)."""
    lower = file_path.lower()
    try:
        if lower.endswith(".xlsx") or lower.endswith(".xls"):
            df = pd.read_excel(
                file_path, header=None, dtype=str, keep_default_na=False, engine="openpyxl",
            )
        else:
            df = pd.read_csv(
                file_path, header=None, dtype=str, keep_default_na=False, encoding="utf-8-sig",
            )
    except Exception as e:
        raise CSVParserError(f"Tabular ingestion failed: {e}") from e
    return [[str(v) for v in row] for row in df.values.tolist()]


def _find_header_row(grid: List[List[str]]) -> int:
    for idx, row in enumerate(grid[:15]):
        canonicals = [c for c in (_canonical_for(cell) for cell in row) if c]
        unique = set(canonicals)
        has_date = "date" in unique
        has_money = bool(unique & {"amount", "debit", "credit"})
        if has_date and has_money and len(unique) >= 3:
            return idx
    return 0


def parse_and_validate_csv(file_path: str) -> List[Dict[str, Any]]:
    """Parse CSV/XLSX file into canonical records (see module docstring)."""
    if not os.path.exists(file_path):
        raise CSVParserError(f"File not found: {file_path}")

    grid = _read_grid(file_path)
    if not grid:
        raise CSVParserError("CSV file is empty")

    header_idx = _find_header_row(grid)
    header_cells = grid[header_idx]
    data_rows = [row for row in grid[header_idx + 1:] if any(str(c).strip() for c in row)]
    if not data_rows:
        raise CSVParserError("CSV file is empty")

    # Map each column to its canonical name; unknown columns keep their
    # normalized name and are folded into notes per-row.
    column_map: List[Optional[str]] = []
    seen_names: Dict[str, int] = {}
    for cell in header_cells:
        canonical = _canonical_for(cell)
        if canonical:
            column_map.append(canonical)
        else:
            name = _normalize_header(cell) or "extra"
            seen_names[name] = seen_names.get(name, 0) + 1
            if seen_names[name] > 1:
                name = f"{name}_{seen_names[name]}"
            column_map.append(f"__extra__:{name}")

    mapped = {c for c in column_map if c and not c.startswith("__extra__:")}
    missing_essentials = []
    if "date" not in mapped:
        missing_essentials.append("date")
    if "merchant" not in mapped:
        missing_essentials.append("merchant")
    if not (mapped & {"amount", "debit", "credit"}):
        missing_essentials.append("amount")
    if missing_essentials:
        raise CSVParserError(
            f"Missing required columns: {', '.join(sorted(missing_essentials))} "
            f"(recognized headers: {', '.join(sorted(mapped)) or 'none'})"
        )

    records: List[Dict[str, Any]] = []
    for row in data_rows:
        record: Dict[str, Any] = {col: "" for col in CANONICAL_COLUMNS}
        extras: List[str] = []
        debit = credit = ""
        for col_idx, canonical in enumerate(column_map):
            value = str(row[col_idx]).strip() if col_idx < len(row) else ""
            if canonical is None:
                continue
            if canonical == "debit":
                debit = value
                continue
            if canonical == "credit":
                credit = value
                continue
            if canonical.startswith("__extra__:"):
                if value:
                    extras.append(f"{canonical.split(':', 1)[1]}: {value}")
                continue
            # First non-empty occurrence wins for duplicated canonical columns.
            if not record[canonical] and value:
                record[canonical] = value

        if not record["amount"] and (debit or credit):
            synthesized = _parse_money_to_decimal(credit) - _parse_money_to_decimal(debit)
            record["amount"] = str(synthesized)

        if extras:
            existing_notes = record["notes"].strip()
            joined_extras = "; ".join(extras)
            record["notes"] = f"{existing_notes}; {joined_extras}" if existing_notes else joined_extras

        records.append(record)

    return records


# Nicer alias for non-CSV callers.
parse_and_validate_file = parse_and_validate_csv
