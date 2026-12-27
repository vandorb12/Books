"""M5-001: Expense capture and evidence models, plus purchase backfill.

Controlling document: M5_ROADMAP.md (First dispatch draft — M5-001). This
migration:

1. Creates ExpenseCapture (stable source identity for ordinary expenses;
   unique capture_token for idempotent retry) and ExpenseReceiptFile
   (protected receipt storage with SHA-256 + byte length, revision
   preservation per M0_RETENTION.md).
2. Backfills one linked capture for every existing ReimbursablePurchase, so
   ordinary expenses and linked reimbursables share one identity for later
   review (chosen link/migration behavior, recorded in core.expenses and
   core.models). Purchase facts are copied, never moved: existing purchase
   rows, allocations, receipts, corrections, and issued-invoice references
   keep working unchanged.
3. The backfill is idempotent: it uses a deterministic capture token per
   purchase and skips purchases that already have a linked capture, so a
   rerun never duplicates a row.

No ledger rows are created here: capture is evidence only (M5-001 boundary).
"""

from django.db import migrations, models
import django.db.models.deletion


def backfill_captures_for_purchases(apps, schema_editor):
    ReimbursablePurchase = apps.get_model("core", "ReimbursablePurchase")
    ExpenseCapture = apps.get_model("core", "ExpenseCapture")
    db_alias = (
        schema_editor.connection.alias
        if schema_editor is not None
        else "default"
    )

    linked = set(
        ExpenseCapture.objects.using(db_alias)
        .filter(linked_purchase__isnull=False)
        .values_list("linked_purchase_id", flat=True)
    )
    for purchase in ReimbursablePurchase.objects.using(db_alias).all():
        if purchase.pk in linked:
            continue
        ExpenseCapture.objects.using(db_alias).create(
            capture_token=f"m5-001-backfill-purchase-{purchase.pk}",
            capture_date=purchase.purchase_date,
            vendor=purchase.vendor,
            description=purchase.description,
            amount_cents=purchase.amount_cents,
            currency="USD",
            business_purpose=purchase.business_purpose,
            linked_purchase_id=purchase.pk,
            review_status="needs_review",
        )


def reverse_backfill(apps, schema_editor):
    """Remove only the backfilled captures (deterministic token prefix)."""
    ExpenseCapture = apps.get_model("core", "ExpenseCapture")
    db_alias = (
        schema_editor.connection.alias
        if schema_editor is not None
        else "default"
    )
    ExpenseCapture.objects.using(db_alias).filter(
        capture_token__startswith="m5-001-backfill-purchase-"
    ).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0043_historicalbatchcorrection"),
    ]

    operations = [
        migrations.CreateModel(
            name="ExpenseCapture",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("capture_token", models.CharField(max_length=64, unique=True)),
                ("capture_date", models.DateField()),
                ("vendor", models.CharField(max_length=300, blank=True)),
                ("description", models.CharField(max_length=500, blank=True)),
                ("amount_cents", models.PositiveBigIntegerField()),
                (
                    "currency",
                    models.CharField(
                        default="USD",
                        max_length=3,
                        choices=[("USD", "US dollar (USD)")],
                    ),
                ),
                ("business_purpose", models.CharField(max_length=500, blank=True)),
                (
                    "category",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="expense_captures",
                        to="core.expensecategory",
                    ),
                ),
                (
                    "funding_account",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        help_text="Actual funding account when known; empty means funding needs review.",
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="expense_captures",
                        to="core.financialaccount",
                    ),
                ),
                (
                    "linked_purchase",
                    models.OneToOneField(
                        blank=True,
                        null=True,
                        help_text="Set for captures backfilled from existing client purchases; the shared reimbursable identity.",
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="expense_capture",
                        to="core.reimbursablepurchase",
                    ),
                ),
                (
                    "payment_source",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="expense_captures",
                        to="core.paymentsource",
                    ),
                ),
                (
                    "review_status",
                    models.CharField(
                        choices=[
                            ("needs_review", "Needs Review"),
                            ("reviewed", "Reviewed"),
                        ],
                        default="needs_review",
                        max_length=16,
                    ),
                ),
            ],
            options={"ordering": ["-capture_date", "-created_at"]},
        ),
        migrations.CreateModel(
            name="ExpenseReceiptFile",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("filename", models.CharField(max_length=300)),
                (
                    "content_type",
                    models.CharField(default="application/octet-stream", max_length=100),
                ),
                ("byte_length", models.PositiveBigIntegerField()),
                ("sha256_hex", models.CharField(max_length=64)),
                ("storage_path", models.CharField(max_length=500)),
                ("uploaded_at", models.DateTimeField(auto_now_add=True)),
                ("is_current", models.BooleanField(default=True)),
                (
                    "capture",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="receipts",
                        to="core.expensecapture",
                    ),
                ),
            ],
            options={"ordering": ["-uploaded_at"]},
        ),
        migrations.RunPython(
            backfill_captures_for_purchases, reverse_backfill
        ),
    ]
