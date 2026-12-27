import csv
import io
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import TestCase
from django.urls import reverse
from pypdf import PdfReader

from . import export_archive
from .corrections import apply_work_correction, CorrectionServiceError
from .finalize import finalize_invoice, FinalizeServiceError
from .forms import WorkWeekAdjustmentForm
from .invoice_revisions import RevisionForm, confirm_revision
from .invoices import (
    add_allocation, check_rate_staleness, create_draft, InvoiceServiceError,
    preview_allocation, rate_options_for_week, recompute_draft_rates,
)
from .models import (
    EffectiveRate, EVENT_CONFIRM, EVENT_CORRECTION_START, InvoiceRevision, WeekChangeReceipt,
    WorkWeek,
)
from .tests_m2_006 import _make_base, _make_confirmed_week, _make_owner
from .week_changes import WeekChangeConflict, execute_invoice_week_change
from .workweeks import (
    WorkWeekServiceError, add_adjustment, confirm_week, start_correction, week_activity,
)
from .tests_workweek_navigation import _meta_from_html


def _pdf_text(invoice):
    """The issued PDF's own text, with line wrapping flattened."""
    pdf = invoice.pdf_versions.order_by("version").last()
    return " ".join(" ".join(page.extract_text() or "" for page in PdfReader(pdf.storage_path).pages).split())


def _export_week_rows(start, end):
    """work_weeks.csv as the portable export builds it for this window."""
    ctx = {"using": "default", "window": {"start": start, "end": end}}
    ctx["scope"] = export_archive._operational_scope(ctx)
    _name, payload = export_archive._work_weeks_file(ctx)
    return {row["work_week_id"]: row for row in csv.DictReader(io.StringIO(payload.decode("utf-8")))}


class WeekendPricingTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(self.settings(DATA_DIR=Path(directory.name)))
        self.client.force_login(_make_owner())
        _, customer, _, self.engagement, _ = _make_base()
        self.draft = create_draft(customer)
        self.week = WorkWeek.objects.create(
            engagement=self.engagement, service_start_date=date(2026, 3, 30),
            service_end_date=date(2026, 4, 5), baseline_hours=Decimal(40))
        self.url = reverse("invoice_draft_select_weeks", args=[self.draft.pk])

    def pair(self, amount="150.00"):
        self.client.post(reverse("engagement_detail", args=[self.engagement.pk]), {
            "add_rate": "1", "effective_from": "2026-03-30",
            "hourly_rate": "100", "weekend_rate": amount,
        })
        return self.engagement.rates.get(effective_from=self.week.service_start_date)

    def confirm(self, saturday=0, sunday=0):
        for day, hours in [(4, saturday), (5, sunday)]:
            if hours:
                add_adjustment(self.week, date(2026, 4, day), "Support", Decimal(hours))
        confirm_week(self.week, actor="owner")

    def stage(self, invoice, allocation, rate, *, day, hours, reason="Weekend support found later"):
        """Stage one reviewed invoice correction through the browser correction editor."""
        form = RevisionForm(invoice)
        data = {key: (form[key].value() or "") for key in form.fields}
        data.update(unsent_confirmed="on", reason=reason)
        data[f"correction_day_{allocation.pk}"] = day
        data[f"hours_{allocation.pk}_{rate.pk}_weekend"] = hours
        self.client.post(reverse("invoice_revision_edit", args=[invoice.pk]), data)
        return InvoiceRevision.objects.get(invoice=invoice, status="pending")

    def test_day_unknown_names_the_regular_price_and_never_the_weekend_price(self):
        rate = self.pair()
        detail = reverse("workweek_detail", args=[self.week.pk])
        submit = reverse("workweek_confirm", args=[self.week.pk])
        self.assertNotContains(self.client.get(detail), 'name="undated_rate"')
        self.confirm()
        start_correction(self.week, "owner", "Weekly support was left off")
        page = self.client.get(detail)
        self.assertContains(page, 'name="undated_rate"')
        # DEC-WORK-RATE-007: a weekend price needs a Saturday or Sunday, so Day
        # unknown offers the regular price of each applicable version only.
        self.assertEqual([key for key, _ in WorkWeekAdjustmentForm(week=self.week).fields["undated_rate"].choices
                          if key], [str(rate.pk)])
        payload = _meta_from_html(page.content.decode(), 'id="confirm-hours"')
        payload.update(category="Support", hours="3")
        for attempt in (dict(payload, undated_rate=f"{rate.pk}_weekend"),
                        dict(payload, undated_rate="99999"),
                        dict(payload, undated_rate=str(rate.pk), service_date="2026-04-04")):
            self.client.post(submit, attempt)
            self.assertFalse(self.week.adjustments.exists())
        with self.assertRaises(WorkWeekServiceError):
            add_adjustment(self.week, None, "Support", Decimal(3), undated_rate=f"{rate.pk}_weekend")
        self.assertFalse(self.week.adjustments.exists())
        self.client.post(submit, dict(payload, undated_rate=str(rate.pk)))
        self.week.refresh_from_db()
        change = self.week.adjustments.get()
        self.assertIsNone(change.service_date)
        self.assertEqual(change.reviewed_rate_id, rate.pk)
        self.assertFalse(change.reviewed_weekend)
        self.assertEqual(change.reviewed_cents, 10000)
        self.assertEqual(week_activity(self.week).undated, 3)
        self.assertEqual(week_activity(self.week).daily[date(2026, 4, 4)], 0)
        self.assertEqual(preview_allocation(self.week)["total_cents"], 430000)
        self.assertContains(self.client.get(detail), "Day unknown")

    def test_review_edit_and_save_both_prices_from_one_version(self):
        rate = self.pair()
        self.confirm(3, 2)
        preview = preview_allocation(self.week)
        self.assertEqual(preview["total_cents"], 475000)
        field = f"week_{self.week.pk}_rate_{rate.pk}"
        data = {"work_week": self.week.pk, field: "40", field + "_weekend": "5"}
        page = self.client.post(self.url, dict(data, preview_week=self.week.pk), follow=True)
        self.assertContains(page, "Last checked total")
        self.assertContains(page, "$4750.00")
        self.assertFalse(self.draft.allocations.exists())
        self.client.post(self.url, data)
        allocation = self.draft.allocations.get()
        self.assertEqual(allocation.line_total_cents, 475000)
        self.assertEqual(list(allocation.segments.values_list("day_kind", flat=True)), ["regular", "weekend"])
        self.client.post(reverse("rate_correct", args=[rate.pk]), {
            "effective_from": "2026-03-30", "hourly_rate": "100", "weekend_rate": "160",
            "reason": "Correct weekend price", "confirm": "on",
        })
        self.assertTrue(check_rate_staleness(self.draft))
        recompute_draft_rates(self.draft)
        self.assertEqual(allocation.line_total_cents, 480000)
        self.assertEqual(allocation.segments.filter(is_current=False).count(), 2)

    def test_saturday_then_sunday_effective_dates(self):
        self.confirm(3, 2)
        for day, cents in ((4, 11000), (5, 12500)):
            EffectiveRate.objects.create(engagement=self.engagement,
                effective_from=date(2026, 4, day), hourly_cents=cents)
        preview = preview_allocation(self.week)
        self.assertEqual(preview["total_cents"], 458000)
        self.assertEqual([r["allocated_hours"] for r in preview["segments"]], [40, 3, 2])

    def test_equal_prices_still_distinct_and_forged_splits_fail_closed(self):
        rate = self.pair("100")
        self.confirm(3)
        self.assertEqual(len(rate_options_for_week(self.week)), 2)
        for split in (None, {rate: Decimal(43)}, {"wrong": Decimal(43)},
                      {str(rate.pk): Decimal("NaN")}, {str(rate.pk): 43.0}):
            with self.assertRaises(InvoiceServiceError):
                add_allocation(self.draft, self.week, split)
        self.assertFalse(self.draft.allocations.exists())

    def test_new_saturday_boundary_blocks_finalizing_an_old_draft(self):
        self.confirm(3)
        allocation = add_allocation(self.draft, self.week)
        EffectiveRate.objects.create(engagement=self.engagement,
            effective_from=date(2026, 4, 4), hourly_cents=11000)
        self.assertEqual(preview_allocation(self.week)["total_cents"], 433000)
        with self.assertRaises(FinalizeServiceError):
            finalize_invoice(self.draft, date(2026, 10, 15))
        with self.assertRaises(InvoiceServiceError):
            recompute_draft_rates(self.draft)
        self.assertEqual(allocation.line_total_cents, 430000)

    def test_weekday_only_invoice_gets_weekend_hours_through_a_revision(self):
        rate = self.pair()
        self.confirm()
        allocation = add_allocation(self.draft, self.week, {str(rate.pk): Decimal(40)})
        invoice = finalize_invoice(self.draft, date(2026, 10, 15))
        form = RevisionForm(invoice)
        data = {key: form[key].value() or "" for key in form.fields}
        data.update(unsent_confirmed="on", reason="Weekend support")
        data[f"correction_day_{allocation.pk}"] = "2026-04-04"
        data[f"hours_{allocation.pk}_{rate.pk}_weekend"] = "3"
        self.client.post(reverse("invoice_revision_edit", args=[invoice.pk]), data)
        proposal = InvoiceRevision.objects.get(status="pending")
        self.assertEqual(proposal.proposed_snapshot["total_cents"], 445000)
        confirm_revision(proposal)
        invoice.refresh_from_db()
        self.assertEqual(invoice.frozen_total_cents, 445000)
        self.assertEqual(invoice.pdf_versions.get(version=1).snapshot["total_cents"], 400000)
        self.assertEqual(self.week.adjustments.get().service_date, date(2026, 4, 4))
        self.assertEqual(invoice.document_snapshot["service_lines"][0]["segments"][1]["day_kind"], "weekend")

    def test_weekend_price_refuses_hours_the_recorded_days_do_not_support(self):
        rate = self.pair()
        self.confirm()
        self.assertEqual(preview_allocation(self.week)["total_cents"], 400000)
        with self.assertRaises(InvoiceServiceError) as caught:
            add_allocation(self.draft, self.week,
                           {str(rate.pk): Decimal("37"), f"{rate.pk}_weekend": Decimal("3")})
        self.assertIn("Saturday and Sunday", str(caught.exception))
        self.assertFalse(self.draft.allocations.exists())
        add_allocation(self.draft, self.week, {str(rate.pk): Decimal(40)})
        self.assertEqual(self.draft.allocations.get().line_total_cents, 400000)

    def test_each_weekend_price_only_covers_its_own_recorded_day(self):
        saturday_version = self.pair()
        sunday_version = EffectiveRate.objects.create(
            engagement=self.engagement, effective_from=date(2026, 4, 5),
            hourly_cents=12000, weekend_hourly_cents=18000)
        add_adjustment(self.week, date(2026, 4, 5), "Support", Decimal(2))
        confirm_week(self.week, actor="owner")
        with self.assertRaises(InvoiceServiceError) as caught:
            add_allocation(self.draft, self.week,
                           {str(saturday_version.pk): Decimal(40),
                            f"{saturday_version.pk}_weekend": Decimal(2)})
        self.assertIn("its own Saturday or Sunday", str(caught.exception))
        self.assertFalse(self.draft.allocations.exists())
        add_allocation(self.draft, self.week,
                       {str(saturday_version.pk): Decimal(40), f"{sunday_version.pk}_weekend": Decimal(2)})
        allocation = self.draft.allocations.get()
        self.assertEqual(allocation.line_total_cents, 436000)
        self.assertEqual(list(allocation.segments.values_list("day_kind", flat=True)), ["regular", "weekend"])

    def test_one_rate_version_stays_split_when_the_correction_reprices_it(self):
        rate = self.pair()
        self.confirm(3)
        allocation = add_allocation(self.draft, self.week,
                                    {str(rate.pk): Decimal(40), f"{rate.pk}_weekend": Decimal(3)})
        invoice = finalize_invoice(self.draft, date(2026, 10, 15))
        self.assertEqual(invoice.frozen_total_cents, 445000)
        # An unrecorded weekend hour cannot arrive through the undated seam, and the
        # two prices of one rate version cannot collapse into one split entry.
        with self.assertRaises(CorrectionServiceError) as caught:
            apply_work_correction(invoice, Decimal(46), "Two more weekend hours",
                                  allocation_id=allocation.pk,
                                  owner_hours_split={str(rate.pk): Decimal(40),
                                                     f"{rate.pk}_weekend": Decimal(6)})
        self.assertIn("Saturday and Sunday", str(caught.exception))
        invoice.refresh_from_db()
        self.assertEqual(invoice.frozen_total_cents, 445000)
        self.assertEqual(invoice.pdf_versions.count(), 1)
        result = apply_work_correction(invoice, Decimal(46), "Two more weekday hours",
                                       allocation_id=allocation.pk,
                                       owner_hours_split={str(rate.pk): Decimal(43),
                                                          f"{rate.pk}_weekend": Decimal(3)})
        self.assertEqual(result["after_service_cents"], 475000)
        invoice.refresh_from_db()
        self.assertEqual(invoice.frozen_total_cents, 475000)
        self.assertEqual(list(invoice.allocations.get().segments.filter(is_current=True)
                              .order_by("pk").values_list("day_kind", "allocated_hours")),
                         [("regular", Decimal("43.00")), ("weekend", Decimal("3.00"))])
        # The week's own record explains the invoice amount: three dated Saturday
        # hours, plus the undated correction priced at the regular rate.
        self.assertEqual(self.week.adjustments.count(), 2)
        change = self.week.adjustments.get(service_date=None)
        self.assertEqual(change.reviewed_rate_id, rate.pk)
        self.assertFalse(change.reviewed_weekend)
        self.assertEqual(week_activity(self.week).undated, 3)

    def test_undated_invoice_correction_records_the_price_that_explains_the_amount(self):
        rate = self.pair()
        self.confirm()
        allocation = add_allocation(self.draft, self.week, {str(rate.pk): Decimal(40)})
        invoice = finalize_invoice(self.draft, date(2026, 10, 15))
        form = RevisionForm(invoice)
        data = {key: (form[key].value() or "") for key in form.fields}
        data.update(unsent_confirmed="on", reason="Weekly support found later")
        data[f"correction_day_{allocation.pk}"] = "undated"
        data[f"hours_{allocation.pk}_{rate.pk}"] = "43"
        self.client.post(reverse("invoice_revision_edit", args=[invoice.pk]), data)
        proposal = InvoiceRevision.objects.get(invoice=invoice, status="pending")
        self.assertEqual(proposal.proposed_snapshot["service_lines"][0]["undated_rate"], str(rate.pk))
        self.assertEqual(proposal.proposed_snapshot["total_cents"], 430000)
        confirm_revision(proposal)
        invoice.refresh_from_db()
        self.assertEqual(invoice.frozen_total_cents, 430000)
        change = self.week.adjustments.get()
        self.assertIsNone(change.service_date)
        self.assertEqual(change.hours, 3)
        self.assertEqual(change.reviewed_rate_id, rate.pk)
        self.assertFalse(change.reviewed_weekend)
        self.assertEqual(week_activity(self.week).undated, 3)

    def test_undated_invoice_correction_cannot_use_the_weekend_price(self):
        rate = self.pair()
        self.confirm()
        allocation = add_allocation(self.draft, self.week, {str(rate.pk): Decimal(40)})
        invoice = finalize_invoice(self.draft, date(2026, 10, 15))
        form = RevisionForm(invoice)
        data = {key: (form[key].value() or "") for key in form.fields}
        data.update(unsent_confirmed="on", reason="Weekend support found later")
        data[f"correction_day_{allocation.pk}"] = "undated"
        data[f"hours_{allocation.pk}_{rate.pk}_weekend"] = "3"
        response = self.client.post(reverse("invoice_revision_edit", args=[invoice.pk]), data)
        self.assertIn(f"correction_day_{allocation.pk}", response.context["form"].errors)
        self.assertFalse(InvoiceRevision.objects.exists())
        invoice.refresh_from_db()
        self.assertEqual(invoice.frozen_total_cents, 400000)
        self.assertFalse(self.week.adjustments.exists())

    def test_a_pure_resplit_without_a_total_change_is_refused(self):
        rate = self.pair()
        self.confirm(3)
        allocation = add_allocation(self.draft, self.week,
                                    {str(rate.pk): Decimal(40), f"{rate.pk}_weekend": Decimal(3)})
        invoice = finalize_invoice(self.draft, date(2026, 10, 15))
        self.assertEqual(invoice.frozen_total_cents, 445000)
        form = RevisionForm(invoice)
        data = {key: (form[key].value() or "") for key in form.fields}
        data.update(unsent_confirmed="on", reason="Move hours between prices")
        data[f"correction_day_{allocation.pk}"] = "2026-04-04"
        data[f"hours_{allocation.pk}_{rate.pk}"] = "37"
        data[f"hours_{allocation.pk}_{rate.pk}_weekend"] = "6"
        response = self.client.post(reverse("invoice_revision_edit", args=[invoice.pk]), data)
        self.assertIn(f"correction_day_{allocation.pk}", response.context["form"].errors)
        self.assertFalse(InvoiceRevision.objects.exists())
        invoice.refresh_from_db()
        self.assertEqual(invoice.frozen_total_cents, 445000)
        # Only the dated Saturday hours the owner recorded before invoicing remain:
        # the refused re-split added no week change of its own.
        self.assertEqual(self.week.adjustments.count(), 1)
        self.assertEqual(self.week.effective_hours, 43)

    def test_two_concurrent_weekend_edits_cannot_both_apply(self):
        rate = self.pair()
        self.confirm(3)
        allocation = add_allocation(self.draft, self.week,
                                    {str(rate.pk): Decimal(40), f"{rate.pk}_weekend": Decimal(3)})
        invoice = finalize_invoice(self.draft, date(2026, 10, 15))
        first = self.stage(invoice, allocation, rate, day="2026-04-04", hours="5")
        confirm_revision(first)
        invoice.refresh_from_db()
        self.week.refresh_from_db()
        second = self.stage(invoice, allocation, rate, day="2026-04-04", hours="6",
                            reason="Second weekend edit")
        with self.assertRaises(WeekChangeConflict):
            execute_invoice_week_change(
                week_id=self.week.pk, expected_revision=self.week.revision - 1,
                invoice_revision=second, hours_delta="1", reason="Second weekend edit",
                staged_by="owner", service_date=date(2026, 4, 4))
        self.week.refresh_from_db()
        invoice.refresh_from_db()
        # The dated Saturday hours plus the one applied correction; the stale claim
        # added nothing, and it started no second correction of its own.
        self.assertEqual(self.week.adjustments.count(), 2)
        self.assertEqual(self.week.effective_hours, 45)
        self.assertEqual(invoice.frozen_total_cents, 475000)
        self.assertEqual(self.week.events.filter(action="correction_start").count(), 1)


class PrintedServicePeriodTests(TestCase):
    """DEC-WORK-PRINT-003: a new weekly line prints Monday through Sunday, while an
    older Monday-to-Friday line keeps the period, PDF and export row it was issued with."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(self.settings(DATA_DIR=Path(directory.name)))
        self.client.force_login(_make_owner())
        _, self.customer, _, self.engagement, _ = _make_base()
        self.rate = EffectiveRate.objects.create(
            engagement=self.engagement, effective_from=date(2026, 3, 30),
            hourly_cents=10000, weekend_hourly_cents=15000)

    def new_week(self, monday, *, saturday=0, sunday=0):
        week = WorkWeek.objects.create(
            engagement=self.engagement, service_start_date=monday,
            service_end_date=monday + timedelta(days=6), baseline_hours=Decimal(40))
        for offset, hours in ((5, saturday), (6, sunday)):
            if hours:
                add_adjustment(week, monday + timedelta(days=offset), "Support", Decimal(hours))
        confirm_week(week, actor="owner")
        return week

    def issue(self, week):
        """Bill one confirmed week at the split the review screen offers it."""
        suggestion = preview_allocation(week)
        split = {segment["key"]: segment["allocated_hours"] for segment in suggestion["segments"]
                 if segment["allocated_hours"]}
        draft = create_draft(self.customer)
        add_allocation(draft, week, split)
        return finalize_invoice(draft, date(2026, 10, 15))

    def test_the_ticket_week_previews_bills_and_prints_monday_to_sunday(self):
        week = self.new_week(date(2026, 3, 30), saturday=3, sunday=2)
        # The dated Saturday and Sunday hours make this a suggestion, not a guess.
        preview = preview_allocation(week)
        self.assertFalse(preview["pending"])
        self.assertEqual([(segment["day_kind"], segment["allocated_hours"], segment["line_cents"])
                          for segment in preview["segments"]],
                         [("regular", Decimal(40), 400000), ("weekend", Decimal(5), 75000)])
        invoice = self.issue(week)
        line = invoice.document_snapshot["service_lines"][0]
        self.assertEqual((line["start"], line["end"]), ("2026-03-30", "2026-04-05"))
        self.assertEqual(Decimal(line["hours"]), 45)
        self.assertEqual([segment.get("day_kind", "regular") for segment in line["segments"]],
                         ["regular", "weekend"])
        self.assertEqual(invoice.frozen_total_cents, 475000)
        text = _pdf_text(invoice)
        self.assertIn("2026-03-30 to 2026-04-05", text)
        self.assertIn("(Weekend)", text)
        self.assertIn("4750.00", text)

    def test_weekday_only_saturday_and_sunday_variants_differ_only_in_hours_and_amounts(self):
        variants = [
            (date(2026, 4, 6), 0, 0, 400000, ["regular"]),            # following Monday: $100/h
            (date(2026, 4, 13), 3, 0, 445000, ["regular", "weekend"]),  # 40 x $100 + 3 x $150
            (date(2026, 4, 20), 0, 2, 430000, ["regular", "weekend"]),  # 40 x $100 + 2 x $150
        ]
        snapshots = []
        for monday, saturday, sunday, cents, kinds in variants:
            end = monday + timedelta(days=6)
            invoice = self.issue(self.new_week(monday, saturday=saturday, sunday=sunday))
            line = invoice.document_snapshot["service_lines"][0]
            with self.subTest(monday=monday):
                self.assertEqual((line["start"], line["end"]), (monday.isoformat(), end.isoformat()))
                self.assertEqual([segment.get("day_kind", "regular") for segment in line["segments"]], kinds)
                self.assertEqual(invoice.frozen_total_cents, cents)
                text = _pdf_text(invoice)
                self.assertIn(f"{monday.isoformat()} to {end.isoformat()}", text)
                self.assertEqual("(Weekend)" in text, bool(saturday or sunday))
                snapshots.append(invoice.document_snapshot)
        # Everything that is not an hour or an amount is identical across the three documents.
        stable = ("business", "client", "payment_to", "payment_term", "late_wording",
                  "due_date_override", "schema_version", "issue_date", "due_date",
                  "purchases", "trips")
        first = {key: snapshots[0][key] for key in stable}
        descriptions = {snapshot["service_lines"][0]["description"] for snapshot in snapshots}
        self.assertEqual(len(descriptions), 1)
        for snapshot in snapshots[1:]:
            self.assertEqual(first, {key: snapshot[key] for key in stable})

    def test_an_older_monday_to_friday_week_is_unchanged_on_its_invoice_pdf_and_export(self):
        older = _make_confirmed_week(self.engagement, date(2026, 3, 2))  # Mon Mar 2 - Fri Mar 6
        draft = create_draft(self.customer)
        add_allocation(draft, older)
        invoice = finalize_invoice(draft, date(2026, 3, 17))
        snapshot_before = invoice.document_snapshot
        version_before = invoice.pdf_versions.get(version=1)
        digest_before = version_before.sha256_hex
        bytes_before = Path(version_before.storage_path).read_bytes()
        row_before = _export_week_rows(date(2026, 3, 1), date(2026, 3, 31))[str(older.pk)]

        # 004 behavior, applied after that invoice was issued: a new week runs to Sunday.
        newer = self.new_week(date(2026, 3, 30), saturday=3)
        self.issue(newer)

        invoice.refresh_from_db()
        older.refresh_from_db()
        self.assertEqual(invoice.document_snapshot, snapshot_before)
        version = invoice.pdf_versions.get(version=1)
        self.assertEqual(version.sha256_hex, digest_before)
        self.assertEqual(Path(version.storage_path).read_bytes(), bytes_before)
        march = _export_week_rows(date(2026, 3, 1), date(2026, 3, 31))
        self.assertEqual(march[str(older.pk)], row_before)
        self.assertEqual(march[str(older.pk)]["service_end_date"], "2026-03-06")
        self.assertEqual(march[str(older.pk)]["allocated_cents"], "400000")
        self.assertEqual(older.service_end_date, date(2026, 3, 6))
        # The new week's Sunday belongs to its own identity, so it appears in the
        # window its Monday falls in and in the window its Sunday falls in.
        self.assertEqual(march[str(newer.pk)]["service_end_date"], "2026-04-05")
        self.assertIn(str(newer.pk), _export_week_rows(date(2026, 4, 1), date(2026, 4, 30)))

    def test_a_confirmed_week_takes_weekend_hours_only_through_the_correction_path(self):
        week = self.new_week(date(2026, 3, 30))
        older = _make_confirmed_week(self.engagement, date(2026, 3, 2))
        draft = create_draft(self.customer)
        older_line = add_allocation(draft, older)
        allocation = add_allocation(draft, week, {str(self.rate.pk): Decimal(40)})
        invoice = finalize_invoice(draft, date(2026, 10, 15))
        self.assertEqual(invoice.frozen_total_cents, 800000)

        # The ordinary editor is gone once the week is confirmed, and a blind POST
        # writes nothing.
        detail = self.client.get(reverse("workweek_detail", args=[week.pk]))
        self.assertNotContains(detail, 'name="hours"')
        before = WorkWeek.objects.values().get(pk=week.pk)
        self.client.post(reverse("workweek_confirm", args=[week.pk]),
                         {"service_date": "2026-04-04", "category": "Support", "hours": "3",
                          "note": "Saturday support"})
        self.assertEqual(WorkWeek.objects.values().get(pk=week.pk), before)
        self.assertFalse(week.adjustments.exists())
        with self.assertRaises(WorkWeekServiceError):
            add_adjustment(week, date(2026, 4, 4), "Support", Decimal(3))
        self.assertFalse(week.adjustments.exists())

        # The audited path: one receipt, both events, a new PDF version.
        form = RevisionForm(invoice)
        data = {key: (form[key].value() or "") for key in form.fields}
        data.update(unsent_confirmed="on", reason="Saturday support found later")
        data[f"correction_day_{allocation.pk}"] = "2026-04-04"
        data[f"hours_{allocation.pk}_{self.rate.pk}_weekend"] = "3"
        self.client.post(reverse("invoice_revision_edit", args=[invoice.pk]), data)
        confirm_revision(InvoiceRevision.objects.get(invoice=invoice, status="pending"))

        week.refresh_from_db()
        invoice.refresh_from_db()
        receipt = WeekChangeReceipt.objects.get(work_week=week)
        self.assertEqual(sorted(week.events.filter(pk__in=receipt.event_ids)
                                .values_list("action", flat=True)),
                         sorted([EVENT_CORRECTION_START, EVENT_CONFIRM]))
        self.assertEqual(week.adjustments.get().service_date, date(2026, 4, 4))
        self.assertEqual(week.effective_hours, 43)
        self.assertEqual(invoice.frozen_total_cents, 845000)
        self.assertEqual(invoice.pdf_versions.count(), 2)
        self.assertEqual(invoice.pdf_versions.get(version=1).snapshot["total_cents"], 800000)
        # Every unrelated amount is unchanged: the Monday-to-Friday line and its week.
        line = next(row for row in invoice.document_snapshot["service_lines"] if row["week_id"] == older.pk)
        self.assertEqual(line["cents"], 400000)
        self.assertEqual(line["end"], "2026-03-06")
        self.assertEqual(older_line.line_total_cents, 400000)
        self.assertFalse(older.adjustments.exists())
        # The issued document prints the whole Monday-to-Sunday week, and prices the
        # Saturday hours on their own weekend line.
        text = _pdf_text(invoice)
        self.assertIn("(Weekend) 2026-03-30 to 2026-04-05 3.00 $150.00 $450.00", text)
        self.assertIn("2026-03-02 to 2026-03-06 40.00 $100.00 $4000.00", text)
        self.assertIn("TOTAL $8450.00", text)
