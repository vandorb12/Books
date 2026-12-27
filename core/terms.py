"""Payment-term and late-wording resolution (M0 contract precedence).

Controlling documents:
- M0_INVOICE_CONTRACT.md, "Terms and due dates": precedence is
  **invoice override -> engagement default -> client default -> business
  default**; the final PDF stores the actual wording and computed due date.
- DEC-TERM-002: optional reviewed late-payment wording as a
  client/engagement default with the same precedence.
- DEC-BILL-TERM-001: Net 15 business default; the finalized invoice stores
  its actual due date (computed in M2, not here).

These helpers resolve *configuration defaults only* (M1 boundary: no
invoicing, no due-date calculation). M2 invoice finalization consumes the
resolved term code and wording and computes the actual due date.
"""


class MissingBusinessSettings(Exception):
    """Raised when term/wording resolution has no business default to fall back to."""


def resolve_payment_term(business, client=None, engagement=None):
    """Return the resolved payment-term choice code (a non-blank choice).

    Precedence (M0_INVOICE_CONTRACT.md): engagement default, then client
    default, then business default. Blank fields fall through.
    """
    if engagement is not None and engagement.default_payment_term:
        return engagement.default_payment_term
    if client is not None and client.default_payment_term:
        return client.default_payment_term
    if business is not None and business.default_payment_term:
        return business.default_payment_term
    raise MissingBusinessSettings(
        "A business settings record with a default payment term is required "
        "to resolve terms."
    )


def resolve_late_wording(business, client=None, engagement=None):
    """Return the resolved late-payment wording ("" means omit).

    Same precedence as resolve_payment_term: engagement, then client, then
    business. DEC-TERM-002: wording is optional and off by default; no
    automatic late-fee calculation is implied by either value.
    """
    for record in (engagement, client, business):
        if record is not None and record.late_payment_wording:
            return record.late_payment_wording
    return ""
