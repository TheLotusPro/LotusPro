#!/usr/bin/env python3
"""
PDF Bank Statement Extractor
-----------------------------
Uses Claude AI (claude-opus-4-6) with native PDF document support to extract
every transaction from a bank statement PDF and export it to a fully-formatted
Excel (.xlsx) spreadsheet.

Each row in the output corresponds to exactly one transaction. Headers,
opening/closing balances, totals, and account metadata are all placed in
clearly labelled, colour-coded cells.

Usage
-----
    python extractor.py statement.pdf
    python extractor.py statement.pdf -o ./output
    python extractor.py jan.pdf feb.pdf mar.pdf -o ./2024

Requirements
------------
    pip install anthropic openpyxl
    export ANTHROPIC_API_KEY="sk-ant-..."
"""

import base64
import json
import os
import sys
import argparse
from datetime import datetime
from pathlib import Path
from typing import Optional

import anthropic
import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter  # noqa: F401 (available for callers)

# ─────────────────────────────────────────────────────────────────────────────
# Extraction prompt
# ─────────────────────────────────────────────────────────────────────────────

EXTRACTION_PROMPT = """You are a precise bank statement parser. Analyze this bank statement PDF
and extract ALL transactions without exception.

Return ONLY a valid JSON object with the structure below — no explanation, no
markdown fences, no extra keys:

{
  "bank_name":       "Name of the bank",
  "account_number":  "Account number (masked if shown, e.g. ****1234)",
  "account_holder":  "Account holder full name",
  "statement_period": {
    "start": "YYYY-MM-DD",
    "end":   "YYYY-MM-DD"
  },
  "currency":        "USD",
  "opening_balance": 0.00,
  "closing_balance": 0.00,
  "transactions": [
    {
      "date":             "YYYY-MM-DD",
      "post_date":        "YYYY-MM-DD or null",
      "description":      "Full transaction description exactly as printed",
      "reference":        "Reference / check number or null",
      "transaction_type": "debit | credit",
      "amount":           0.00,
      "balance":          0.00
    }
  ],
  "summary": {
    "total_debits":      0.00,
    "total_credits":     0.00,
    "transaction_count": 0
  }
}

Rules:
1. Extract EVERY transaction — none may be omitted.
2. Amounts are always positive numbers; direction is indicated by transaction_type.
3. Dates must be YYYY-MM-DD. If only month/day is shown, infer the year from
   the statement period.
4. All monetary values must be JSON numbers (not strings), with 2 decimal places.
5. Use null for any field not present in the statement.
6. Preserve the exact description text as it appears in the statement.
7. Maintain the original chronological order.
8. "balance" is the running account balance AFTER this transaction, if shown;
   otherwise null.
9. total_debits / total_credits in summary are the absolute (positive) sums."""


# ─────────────────────────────────────────────────────────────────────────────
# PDF → Claude extraction
# ─────────────────────────────────────────────────────────────────────────────

MAX_PDF_BYTES = 32 * 1024 * 1024  # 32 MB — Claude's PDF limit


def _load_pdf_base64(path: str) -> str:
    """Read a PDF file from disk and return it as a base64-encoded string."""
    size = os.path.getsize(path)
    if size > MAX_PDF_BYTES:
        raise ValueError(
            f"PDF is {size / 1024 / 1024:.1f} MB, which exceeds Claude's "
            f"32 MB document limit. Consider splitting the statement."
        )
    with open(path, "rb") as fh:
        return base64.standard_b64encode(fh.read()).decode()


def _parse_json_response(text: str) -> dict:
    """Strip optional markdown fences and parse JSON."""
    text = text.strip()
    # Remove leading ``` or ```json
    if text.startswith("```"):
        newline = text.find("\n")
        text = text[newline + 1 :] if newline != -1 else text[3:]
    # Remove trailing ```
    if text.endswith("```"):
        text = text[: text.rfind("```")].strip()
    return json.loads(text)


def extract_transactions(pdf_path: str, client: anthropic.Anthropic) -> dict:
    """
    Send a PDF bank statement to Claude and return a dict of structured
    transaction data.

    Parameters
    ----------
    pdf_path : str
        Absolute or relative path to the source PDF.
    client : anthropic.Anthropic
        An initialised Anthropic API client.

    Returns
    -------
    dict
        Parsed extraction result matching the schema in EXTRACTION_PROMPT.
    """
    print(f"  Loading PDF …")
    pdf_b64 = _load_pdf_base64(pdf_path)
    print("  Sending to Claude (this may take a moment) …")

    with client.messages.stream(
        model="claude-opus-4-6",
        max_tokens=16000,
        thinking={"type": "adaptive"},
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "document",
                        "source": {
                            "type": "base64",
                            "media_type": "application/pdf",
                            "data": pdf_b64,
                        },
                        "title": "Bank Statement",
                    },
                    {"type": "text", "text": EXTRACTION_PROMPT},
                ],
            }
        ],
    ) as stream:
        final = stream.get_final_message()

    # Claude may return thinking blocks before the text block — find the text.
    text_content = next(
        (b.text for b in final.content if b.type == "text"), ""
    )
    if not text_content:
        raise ValueError("Claude returned no text content.")

    data = _parse_json_response(text_content)
    txn_count = len(data.get("transactions", []))
    print(f"  Extracted {txn_count} transaction(s).")
    return data


# ─────────────────────────────────────────────────────────────────────────────
# Excel builder
# ─────────────────────────────────────────────────────────────────────────────

# Column layout: (header label, column letter, column width in characters)
COLUMNS = [
    ("#",           "A",  5),
    ("Date",        "B", 14),
    ("Post Date",   "C", 14),
    ("Description", "D", 48),
    ("Reference",   "E", 16),
    ("Type",        "F", 10),
    ("Amount",      "G", 16),
    ("Balance",     "H", 16),
    ("Notes",       "I", 22),
]

# Colour palette (hex without '#')
_C = {
    "header_bg":  "1F4E79",   # dark blue
    "header_fg":  "FFFFFF",   # white
    "meta_bg":    "D6E4F0",   # light blue
    "debit_bg":   "FFE6E6",   # soft red
    "credit_bg":  "E8F5E9",   # soft green
    "alt_bg":     "F5F5F5",   # light grey  (alternating rows)
    "summary_bg": "FFF2CC",   # light yellow
    "debit_fg":   "C62828",   # dark red
    "credit_fg":  "2E7D32",   # dark green
    "border":     "B0BEC5",   # blue-grey
}

_thin_side = Side(style="thin", color=_C["border"])
_full_border = Border(
    left=_thin_side,
    right=_thin_side,
    top=_thin_side,
    bottom=_thin_side,
)


def _fill(color: str) -> PatternFill:
    return PatternFill("solid", fgColor=color)


def _cell(
    ws,
    coord: str,
    value,
    *,
    bold: bool = False,
    fg: str = "000000",
    bg: str = "FFFFFF",
    size: int = 10,
    halign: str = "left",
    num_fmt: Optional[str] = None,
    wrap: bool = False,
    add_border: bool = True,
):
    """Write value and full styling to a single worksheet cell."""
    c = ws[coord]
    c.value = value
    c.font = Font(bold=bold, color=fg, size=size)
    c.fill = _fill(bg)
    c.alignment = Alignment(
        horizontal=halign, vertical="center", wrap_text=wrap
    )
    if add_border:
        c.border = _full_border
    if num_fmt:
        c.number_format = num_fmt
    return c


def _header_cell(ws, coord: str, text: str) -> None:
    """Style a cell as a column header."""
    _cell(
        ws,
        coord,
        text,
        bold=True,
        fg=_C["header_fg"],
        bg=_C["header_bg"],
        size=11,
        halign="center",
    )


def _merge_after(ws, ranges: list) -> None:
    """Merge a list of cell ranges (call AFTER setting cell values)."""
    for r in ranges:
        ws.merge_cells(r)


def build_excel(data: dict, output_path: str, source_file: str) -> None:
    """
    Build a formatted Excel workbook from extracted bank-statement data.

    Layout
    ------
    Row 1       Title (bank name)
    Rows 2-6    Account metadata (holder, account #, period, currency, file)
    Row 7       Spacer
    Row 8       Opening balance | Closing balance | Transaction count
    Row 9       Spacer
    Row 10      Column headers  ← freeze pane here
    Row 11+     One row per transaction (colour-coded debit/credit)
    Last row    Totals footer

    Parameters
    ----------
    data : dict
        Parsed extraction result from extract_transactions().
    output_path : str
        Where to save the .xlsx file.
    source_file : str
        Original PDF filename (shown in metadata row).
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Transactions"

    period = data.get("statement_period") or {}
    summary = data.get("summary") or {}
    transactions = data.get("transactions") or []

    # ── Row 1 ─ Title ─────────────────────────────────────────────────────────
    bank = data.get("bank_name") or "Bank"
    _cell(
        ws,
        "A1",
        f"{bank} — Bank Statement",
        bold=True,
        fg=_C["header_fg"],
        bg=_C["header_bg"],
        size=14,
        halign="center",
    )
    _merge_after(ws, ["A1:I1"])
    ws.row_dimensions[1].height = 32

    # ── Rows 2-6 ─ Account metadata ───────────────────────────────────────────
    meta_rows = [
        ("Account Holder",   data.get("account_holder") or "—"),
        ("Account Number",   data.get("account_number") or "—"),
        (
            "Statement Period",
            f"{period.get('start') or '—'}  →  {period.get('end') or '—'}",
        ),
        ("Currency",         data.get("currency") or "—"),
        ("Source File",      source_file),
    ]
    for offset, (label, value) in enumerate(meta_rows):
        r = offset + 2
        _cell(ws, f"A{r}", label, bold=True, bg=_C["meta_bg"], size=10)
        _cell(ws, f"C{r}", value, bg=_C["meta_bg"], size=10)
        _merge_after(ws, [f"A{r}:B{r}", f"C{r}:I{r}"])
        ws.row_dimensions[r].height = 20

    # ── Row 7 ─ Spacer ─────────────────────────────────────────────────────────
    ws.row_dimensions[7].height = 6

    # ── Row 8 ─ Balance summary ────────────────────────────────────────────────
    _cell(ws, "A8", "Opening Balance",
          bold=True, bg=_C["summary_bg"], size=10)
    _cell(ws, "C8", data.get("opening_balance"),
          bg=_C["summary_bg"], size=10, halign="right", num_fmt="#,##0.00")
    _cell(ws, "D8", "Closing Balance",
          bold=True, bg=_C["summary_bg"], size=10)
    _cell(ws, "F8", data.get("closing_balance"),
          bg=_C["summary_bg"], size=10, halign="right", num_fmt="#,##0.00")
    _cell(ws, "G8", "Total Transactions",
          bold=True, bg=_C["summary_bg"], size=10)
    _cell(ws, "I8", summary.get("transaction_count") or len(transactions),
          bg=_C["summary_bg"], size=10, halign="center")
    _merge_after(ws, ["A8:B8", "D8:E8", "G8:H8"])
    ws.row_dimensions[8].height = 22

    # ── Row 9 ─ Spacer ─────────────────────────────────────────────────────────
    ws.row_dimensions[9].height = 6

    # ── Row 10 ─ Column headers ────────────────────────────────────────────────
    HDR = 10
    for label, col, width in COLUMNS:
        _header_cell(ws, f"{col}{HDR}", label)
        ws.column_dimensions[col].width = width
    ws.row_dimensions[HDR].height = 28

    # ── Rows 11+ ─ Transactions ────────────────────────────────────────────────
    for idx, txn in enumerate(transactions):
        row = HDR + 1 + idx
        t_type = (txn.get("transaction_type") or "").lower()
        is_debit  = t_type == "debit"
        is_credit = t_type == "credit"

        row_bg = (
            _C["debit_bg"]  if is_debit  else
            _C["credit_bg"] if is_credit else
            (_C["alt_bg"] if idx % 2 == 0 else "FFFFFF")
        )

        # Normalise direction: debits are negative, credits are positive
        amount_raw = txn.get("amount") or 0
        amount_display = -abs(amount_raw) if is_debit else abs(amount_raw)

        # "#" counter
        _cell(ws, f"A{row}", idx + 1,
              bg=row_bg, halign="center")
        # Date
        _cell(ws, f"B{row}", txn.get("date"),
              bg=row_bg, halign="center")
        # Post date
        _cell(ws, f"C{row}", txn.get("post_date"),
              bg=row_bg, halign="center")
        # Description (allow word-wrap for long strings)
        _cell(ws, f"D{row}", txn.get("description") or "",
              bg=row_bg, wrap=True)
        # Reference
        _cell(ws, f"E{row}", txn.get("reference"),
              bg=row_bg, halign="center")
        # Transaction type label (colour-coded)
        _cell(
            ws,
            f"F{row}",
            t_type.upper() if t_type else "",
            bg=row_bg,
            halign="center",
            bold=True,
            fg=(
                _C["debit_fg"]  if is_debit  else
                _C["credit_fg"] if is_credit else
                "000000"
            ),
        )
        # Amount  (negative = debit, positive = credit)
        _cell(
            ws,
            f"G{row}",
            amount_display,
            bg=row_bg,
            halign="right",
            num_fmt='#,##0.00;[Red]-#,##0.00',
        )
        # Running balance
        _cell(
            ws,
            f"H{row}",
            txn.get("balance"),
            bg=row_bg,
            halign="right",
            num_fmt="#,##0.00",
        )
        # Notes — blank column for user annotations
        _cell(ws, f"I{row}", "", bg=row_bg)

        ws.row_dimensions[row].height = 18

    # ── Totals footer ──────────────────────────────────────────────────────────
    footer = HDR + 1 + len(transactions) + 1

    _cell(ws, f"A{footer}", "TOTALS",
          bold=True, bg=_C["summary_bg"], size=11, halign="right")
    _merge_after(ws, [f"A{footer}:F{footer}"])

    total_debits  = abs(summary.get("total_debits")  or 0)
    total_credits = abs(summary.get("total_credits") or 0)

    _cell(
        ws, f"G{footer}", -total_debits,
        bold=True, bg=_C["summary_bg"], size=11, halign="right",
        num_fmt='#,##0.00;[Red]-#,##0.00', fg=_C["debit_fg"],
    )
    _cell(
        ws, f"H{footer}", total_credits,
        bold=True, bg=_C["summary_bg"], size=11, halign="right",
        num_fmt="#,##0.00", fg=_C["credit_fg"],
    )
    _cell(ws, f"I{footer}", "", bg=_C["summary_bg"])
    ws.row_dimensions[footer].height = 24

    # ── Freeze header row & enable auto-filter ─────────────────────────────────
    ws.freeze_panes = f"A{HDR + 1}"
    last_data_row = HDR + len(transactions)
    ws.auto_filter.ref = f"A{HDR}:I{max(last_data_row, HDR)}"

    # ── Sheet 2 ─ Raw JSON (for debugging / re-import) ─────────────────────────
    ws2 = wb.create_sheet("Raw JSON")
    ws2["A1"].value = "Raw Extracted Data (JSON)"
    ws2["A1"].font = Font(bold=True, size=11)
    ws2["A2"].value = json.dumps(data, indent=2, ensure_ascii=False)
    ws2["A2"].alignment = Alignment(wrap_text=True, vertical="top")
    ws2.column_dimensions["A"].width = 100
    ws2.row_dimensions[2].height = max(300, len(transactions) * 6)

    wb.save(output_path)
    print(f"  Saved → {output_path}")


# ─────────────────────────────────────────────────────────────────────────────
# High-level orchestration
# ─────────────────────────────────────────────────────────────────────────────


def process_statement(
    pdf_path: str,
    output_dir: Optional[str],
    client: anthropic.Anthropic,
) -> str:
    """
    Process one PDF bank statement end-to-end.

    Parameters
    ----------
    pdf_path : str
        Path to the source PDF.
    output_dir : str or None
        Directory for the output .xlsx file.  Defaults to the PDF's directory.
    client : anthropic.Anthropic
        Initialised Anthropic API client.

    Returns
    -------
    str
        Absolute path of the created Excel file.
    """
    src = Path(pdf_path).resolve()
    if not src.exists():
        raise FileNotFoundError(f"File not found: {pdf_path}")

    out_dir = Path(output_dir).resolve() if output_dir else src.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path  = out_dir / f"{src.stem}_extracted_{timestamp}.xlsx"

    print(f"\n{'─' * 60}")
    print(f"Processing: {src.name}")

    data = extract_transactions(str(src), client)
    build_excel(data, str(out_path), src.name)

    return str(out_path)


# ─────────────────────────────────────────────────────────────────────────────
# CLI entry point
# ─────────────────────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Extract bank-statement transactions from PDF → Excel (.xlsx).\n\n"
            "Requires ANTHROPIC_API_KEY to be set in your environment."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python extractor.py statement.pdf
  python extractor.py statement.pdf -o ./output
  python extractor.py jan.pdf feb.pdf mar.pdf -o ./2024
        """,
    )
    parser.add_argument(
        "pdf_files",
        nargs="+",
        help="One or more PDF bank statement files to process.",
    )
    parser.add_argument(
        "-o", "--output",
        default=None,
        metavar="DIR",
        help="Output directory for Excel files (default: same folder as PDF).",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="Anthropic API key (default: $ANTHROPIC_API_KEY).",
    )
    args = parser.parse_args()

    api_key = args.api_key or os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        sys.exit(
            "Error: ANTHROPIC_API_KEY not set.\n"
            "  export ANTHROPIC_API_KEY='sk-ant-…'  (or pass --api-key)"
        )

    client   = anthropic.Anthropic(api_key=api_key)
    success  : list = []
    failures : list = []

    for pdf in args.pdf_files:
        try:
            out = process_statement(pdf, args.output, client)
            success.append((pdf, out))
        except Exception as exc:  # noqa: BLE001
            print(f"  ERROR: {exc}")
            failures.append((pdf, str(exc)))

    print(f"\n{'═' * 60}")
    print(f"Done — {len(success)} succeeded, {len(failures)} failed.")

    if success:
        print("\nCreated files:")
        for src, dst in success:
            print(f"  {Path(src).name!s:40s}  →  {dst}")

    if failures:
        print("\nFailed:")
        for src, err in failures:
            print(f"  {src}: {err}")
        sys.exit(1)


if __name__ == "__main__":
    main()
