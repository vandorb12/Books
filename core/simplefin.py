"""Offline SimpleFIN transaction preview for the existing statement parser."""

import csv
import io
from datetime import datetime, timezone

from .statement_csv import MAX_DATA_ROWS, parse_statement_csv


class SimpleFINError(ValueError):
    """A payload cannot safely be previewed."""


def preview_account(payload, *, account_id, is_card, polarity):
    """Preview posted USD transactions from one explicitly selected account."""
    if not isinstance(payload, dict) or not isinstance(payload.get("accounts"), list):
        raise SimpleFINError("Expected a SimpleFIN account set.")
    if payload.get("errors") or payload.get("errlist"):
        raise SimpleFINError("The provider reported an incomplete or failed fetch.")
    accounts = [row for row in payload["accounts"]
                if isinstance(row, dict) and row.get("id") == account_id]
    if not account_id or len(accounts) != 1 or accounts[0].get("currency") != "USD":
        raise SimpleFINError("Select exactly one USD provider account.")
    transactions = accounts[0].get("transactions")
    if not isinstance(transactions, list) or len(transactions) > MAX_DATA_ROWS:
        raise SimpleFINError("Missing or oversized transaction list.")
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(("posted", "description", "amount", "provider_id"))
    seen = set()
    for row in transactions:
        if not isinstance(row, dict) or type(row.get("pending", False)) is not bool:
            raise SimpleFINError("Invalid transaction record.")
        if row.get("pending"):
            continue
        tx_id, posted = row.get("id"), row.get("posted")
        description, amount = row.get("description"), row.get("amount")
        if (not isinstance(tx_id, str) or not tx_id.strip() or tx_id in seen
                or type(posted) is not int or posted <= 0
                or not isinstance(description, str) or not isinstance(amount, str)):
            raise SimpleFINError("Invalid posted transaction or repeated provider ID.")
        try:
            day = datetime.fromtimestamp(posted, tz=timezone.utc).date()
        except (OverflowError, OSError, ValueError) as exc:
            raise SimpleFINError("Invalid posting timestamp.") from exc
        seen.add(tx_id)
        writer.writerow((day.isoformat(), description, amount, tx_id))
    if not seen:
        return None
    return parse_statement_csv(stream.getvalue().encode("utf-8"), {
        "date": "posted", "description": "description", "amount": "amount",
        "external_id": "provider_id", "date_format": "%Y-%m-%d",
        "delimiter": ",", "polarity": polarity,
    }, is_card=is_card)
