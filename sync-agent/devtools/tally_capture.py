"""Save what a real TallyPrime returns for the sync agent's export requests.

Run it on a PC with TallyPrime open (Educational mode is enough) and its XML server on:

    uv run python -m devtools.tally_capture --company "Your Company" --out captured/

It sends the agent's own requests, writes Tally's raw replies to ``stock_items.xml``,
``debtors.xml`` and ``sales_invoices.xml``, and parses each with the agent's parser so you see
at once whether real Tally's output is understood. Point the fake Tally at the folder with
``--data-dir captured/`` to test against those formats on any machine.

The files hold the company's masters and bills (names, phone numbers, amounts): keep them out
of git unless they come from a demo company.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx

from agent.tally_xml import (
    TallyXMLError,
    build_export_debtors_xml,
    build_export_sales_invoices_xml,
    build_export_stock_items_xml,
    parse_debtors_xml,
    parse_sales_invoices_xml,
    parse_stock_items_xml,
)


def capture(
    *,
    tally_url: str,
    company: str,
    out_dir: Path,
    lookback_days: int,
    timeout: float = 60.0,
    client: httpx.Client | None = None,
) -> dict[str, int]:
    """Fetch, save and parse each export; returns the number of rows the agent read."""
    out_dir.mkdir(parents=True, exist_ok=True)
    today = date.today()
    requests: list[tuple[str, str, Callable[[str], list[dict[str, Any]]]]] = [
        ("stock_items.xml", build_export_stock_items_xml(company), parse_stock_items_xml),
        ("debtors.xml", build_export_debtors_xml(company), parse_debtors_xml),
        (
            "sales_invoices.xml",
            build_export_sales_invoices_xml(company, today - timedelta(days=lookback_days), today),
            parse_sales_invoices_xml,
        ),
    ]
    http = client or httpx.Client(timeout=timeout)
    counts: dict[str, int] = {}
    try:
        for filename, body, parse in requests:
            resp = http.post(
                tally_url, content=body.encode("utf-8"), headers={"Content-Type": "application/xml"}
            )
            resp.raise_for_status()
            (out_dir / filename).write_text(resp.text, encoding="utf-8")
            try:
                rows = parse(resp.text)
            except TallyXMLError as exc:
                print(f"  {filename}: saved, but the agent could not parse it: {exc}")
                counts[filename] = -1
                continue
            counts[filename] = len(rows)
            note = ""
            if not rows:
                note = "  <- nothing the agent can use: open the file and check"
                if "LINEERROR" in resp.text:
                    note = "  <- Tally returned an error: open the file to read it"
            print(f"  {filename}: {len(resp.text):,} bytes, {len(rows)} rows read{note}")
    finally:
        if client is None:
            http.close()
    return counts


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m devtools.tally_capture",
        description="Save real TallyPrime replies to the sync agent's export requests.",
    )
    parser.add_argument("--tally-url", default="http://127.0.0.1:9000")
    parser.add_argument("--company", required=True, help="company name exactly as in Tally")
    parser.add_argument("--out", type=Path, default=Path("captured"), help="output folder")
    parser.add_argument(
        "--lookback-days", type=int, default=90, help="days of sales invoices to save"
    )
    args = parser.parse_args(argv)
    print(f"Capturing from {args.tally_url} for company {args.company!r} into {args.out}/")
    try:
        capture(
            tally_url=args.tally_url,
            company=args.company,
            out_dir=args.out,
            lookback_days=args.lookback_days,
        )
    except httpx.HTTPError as exc:
        raise SystemExit(
            f"Could not reach TallyPrime at {args.tally_url}: {exc!r}. Is Tally open, with "
            "the company loaded and the XML server enabled on this port?"
        ) from exc
    print(f"Done. Run: uv run python -m devtools.fake_tally --data-dir {args.out}")


if __name__ == "__main__":
    main()
