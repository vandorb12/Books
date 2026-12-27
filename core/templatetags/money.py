"""Money / integer-cents template filters (M2-003).

Django has no built-in ``mod`` filter, but the invoice and purchase templates
render integer cents as ``dollars.cents`` via
``{{ cents|divisibleby:100 }}.{{ cents|mod:100|floatformat:2 }}``.
Provide ``mod`` (and a convenience ``cents`` formatter) so those templates
render instead of raising ``TemplateSyntaxError``.
"""

from django import template

register = template.Library()


@register.filter
def mod(value, arg):
    """Integer remainder: ``value % arg`` (used for the cents display)."""
    try:
        return int(value) % int(arg)
    except (TypeError, ValueError):
        return ""


@register.filter
def div100(value):
    """Divide integer cents by 100, formatted with 2 decimal places."""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return ""
    from decimal import Decimal
    result = Decimal(v) / Decimal(100)
    return f"{result:.2f}"


@register.filter
def cents(value):
    """Render integer cents as a two-decimal string, e.g. 1234 -> '12.34'."""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return ""
    sign = "-" if v < 0 else ""
    v = abs(v)
    return f"{sign}{v // 100}.{v % 100:02d}"
