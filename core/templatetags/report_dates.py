"""Readable scope labels for report templates (M11-001).

``core.report_dates`` owns the labels; these are the same functions exposed to
a template that prints a date it was handed (a month link, an as-of heading).
They add no scope logic and read nothing: a template that needs the applied
scope gets it from ``core.report_views``, which resolves the controls once.
"""

from django import template

from core import report_dates as report_dates_module

register = template.Library()


@register.filter(name="date_label")
def date_label(value):
    """``2026-04-30`` -> ``April 30, 2026``."""
    return report_dates_module.date_label(value)


@register.filter(name="month_label")
def month_label(value):
    """``2026-04-01`` -> ``April 2026``."""
    return report_dates_module.month_label(value)


@register.filter(name="as_of_label")
def as_of_label(value):
    """``2026-04-30`` -> ``April 30, 2026 (2026-04-30)``."""
    return report_dates_module.as_of_label(value)


@register.simple_tag
def span_label(span):
    """Readable and ISO names for one coverage span, e.g.
    ``April 1–30, 2026`` beside ``2026-04-01 through 2026-04-30``."""
    return report_dates_module.span_label(span)
