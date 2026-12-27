from django.db import migrations, models


def backfill_evidence_links(apps, schema_editor):
    """Backfill legacy PostingRecord.evidence_refs JSON into EvidenceLink rows.

    EvidenceLink becomes the authoritative evidence lineage. Every existing
    evidence_refs entry (a dict with kind/ref and possibly extra fields) is
    preserved as an EvidenceLink row whose ``data`` holds the full dict.
    Idempotent: existing (posting_record, kind, ref) links are left untouched.
    """
    PostingRecord = apps.get_model("core", "PostingRecord")
    EvidenceLink = apps.get_model("core", "EvidenceLink")
    db_alias = (
        schema_editor.connection.alias
        if schema_editor is not None
        else "default"
    )

    for record in PostingRecord.objects.using(db_alias).all():
        refs = record.evidence_refs or []
        if not isinstance(refs, list):
            continue
        for ref in refs:
            if not isinstance(ref, dict) or not ref.get("kind") or not ref.get("ref"):
                continue
            EvidenceLink.objects.using(db_alias).get_or_create(
                posting_record=record,
                kind=ref["kind"],
                ref=ref["ref"],
                defaults={"data": dict(ref)},
            )


def unbackfill_evidence_links(apps, schema_editor):
    # Reverse is a no-op: evidence links are append-only and must not be
    # removed, matching the posted-record immutability rule.
    return


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0036_evidencelink"),
    ]

    operations = [
        migrations.AddField(
            model_name="evidencelink",
            name="data",
            field=models.JSONField(default=dict, blank=True),
        ),
        migrations.RunPython(backfill_evidence_links, unbackfill_evidence_links),
    ]
