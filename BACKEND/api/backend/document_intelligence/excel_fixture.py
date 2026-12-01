"""Build QA XLSX workbooks for document-intelligence Excel evaluation (tracked)."""
from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path

import openpyxl
from openpyxl.styles import numbers


def build_financials_qa_workbook(
    path: Path,
    *,
    include_large_sheet: bool = False,
) -> Path:
    """Multi-sheet workbook covering common Excel QA scenarios."""
    wb = openpyxl.Workbook()
    revenue = wb.active
    revenue.title = "Revenue"
    revenue.append(["Period", "Sales", "Margin"])
    revenue.append(["Q1", 1250000, 0.42])
    revenue.append(["Q2", 980000, 0.38])
    revenue["B2"].number_format = numbers.FORMAT_CURRENCY_USD_SIMPLE
    revenue["C2"].number_format = "0.00%"
    revenue.append(["Q3", None, 0.35])
    revenue.append(["Q4", 1100000, 0.40])

    expenses = wb.create_sheet("Expenses")
    expenses.append(["Category", "Amount", "Notes"])
    expenses.append(["Payroll", 450000, "USD"])
    expenses.append(["Rent", 120000, "€ lease"])
    expenses.append(["Café", 5000, "unicode café ☕"])

    meta = wb.create_sheet("Meta")
    meta["A1"] = "Field"
    meta["B1"] = "Value"
    meta["A2"] = "AsOf"
    meta["B2"] = date(2025, 6, 30)
    meta["A3"] = "Formula"
    meta["B3"] = "=SUM(Revenue!B2:B5)"
    meta["B3"].number_format = numbers.FORMAT_CURRENCY_USD_SIMPLE
    meta["A4"] = "TotalRevenue"
    meta["B4"] = 3330000

    dup = wb.create_sheet("DupCols")
    dup.append(["Amount", "Amount", "Total"])
    dup.append([100, 200, 300])

    hidden = wb.create_sheet("Hidden")
    hidden.append(["Secret", 999])
    hidden.sheet_state = "hidden"

    if include_large_sheet:
        large = wb.create_sheet("Large")
        large.append(["ID", "Value"])
        for i in range(1, 151):
            large.append([f"row-{i}", f"value-{i}"])

    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Build document-intelligence Excel QA fixture")
    p.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).resolve().parent / "benchmark_docs" / "financials_qa.xlsx",
    )
    p.add_argument("--large-sheet", action="store_true")
    args = p.parse_args(argv)
    out = build_financials_qa_workbook(args.out, include_large_sheet=args.large_sheet)
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
