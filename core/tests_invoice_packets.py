import datetime
import hashlib
import io
import tempfile
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas

from .models import Client, Invoice, InvoicePDF
from .purchases import create_purchase, upload_receipt
from .invoice_packets import build_invoice_packet, InvoicePacketError


def sample_pdf(*labels):
    stream = io.BytesIO()
    drawing = canvas.Canvas(stream)
    for label in labels:
        drawing.drawString(72, 720, label)
        drawing.showPage()
    drawing.save()
    return stream.getvalue()


class InvoicePacketTests(TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        settings = override_settings(DATA_DIR=Path(self.directory.name))
        settings.enable()
        self.addCleanup(settings.disable)
        self.client.force_login(User.objects.create_user("packet-owner"))
        self.customer = Client.objects.create(name="Synthetic client")
        self.purchase = create_purchase(self.customer, datetime.date(2026, 9, 1), "Adapter", 12500)
        self.invoice = Invoice.objects.create(client=self.customer, number="2026-001", status="finalized")
        self.data = sample_pdf("Synthetic invoice 2026-001 - $125.00")
        self.path = Path(self.directory.name) / "invoice.pdf"
        self.path.write_bytes(self.data)
        self.pdf = InvoicePDF.objects.create(invoice=self.invoice, version=1, is_current=True,
            storage_path=str(self.path), sha256_hex=hashlib.sha256(self.data).hexdigest(),
            byte_length=len(self.data), snapshot={"number": "2026-001", "purchases": [
                {"purchase_id": self.purchase.pk, "description": "Adapter", "cents": 12500}]})

    def test_combined_pages_hashes_and_original_unchanged(self):
        receipt_data = sample_pdf("Receipt one", "Receipt two")
        receipt = upload_receipt(self.purchase, receipt_data, "adapter.pdf", "application/pdf")
        data, name = build_invoice_packet(self.invoice)
        reader = PdfReader(io.BytesIO(data))
        self.assertEqual(len(reader.pages), 4)
        self.assertIn("Synthetic invoice", reader.pages[0].extract_text())
        self.assertIn(receipt.sha256_hex, reader.pages[1].extract_text())
        self.assertIn("Receipt one", reader.pages[2].extract_text())
        self.assertIn("Receipt two", reader.pages[3].extract_text())
        self.assertEqual(self.path.read_bytes(), self.data)
        self.assertEqual(Path(receipt.storage_path).read_bytes(), receipt_data)
        self.assertEqual(name, "2026-001_v1_with_receipts.pdf")
        response = self.client.get(reverse("invoice_receipts_download", args=[self.invoice.pk]))
        self.assertEqual(response["Content-Type"], "application/pdf")

    def test_missing_and_later_attachment_are_explicit(self):
        data, _ = build_invoice_packet(self.invoice)
        self.assertIn("MISSING RECEIPT", PdfReader(io.BytesIO(data)).pages[1].extract_text())
        upload_receipt(self.purchase, sample_pdf("Late receipt"), "late.pdf", "application/pdf")
        data, _ = build_invoice_packet(self.invoice)
        self.assertEqual(len(PdfReader(io.BytesIO(data)).pages), 3)

    def test_only_current_revision_for_frozen_purchase_is_included(self):
        upload_receipt(self.purchase, sample_pdf("OLD RECEIPT"), "old.pdf", "application/pdf")
        upload_receipt(self.purchase, sample_pdf("NEW RECEIPT"), "new.pdf", "application/pdf")
        unrelated = create_purchase(self.customer, datetime.date(2026, 9, 1), "Unbilled", 5000)
        upload_receipt(unrelated, sample_pdf("UNRELATED RECEIPT"), "other.pdf", "application/pdf")
        data, _ = build_invoice_packet(self.invoice, 1)
        text = "".join(page.extract_text() for page in PdfReader(io.BytesIO(data)).pages)
        self.assertIn("NEW RECEIPT", text)
        self.assertNotIn("OLD RECEIPT", text)
        self.assertNotIn("UNRELATED RECEIPT", text)

    def test_images_become_one_fitted_page_each(self):
        for format_, type_ in (("PNG", "image/png"), ("JPEG", "image/jpeg")):
            image = io.BytesIO()
            Image.new("RGB", (100, 300), "white").save(image, format=format_)
            upload_receipt(self.purchase, image.getvalue(), "scan", type_)
            data, _ = build_invoice_packet(self.invoice)
            self.assertEqual(len(PdfReader(io.BytesIO(data)).pages), 3)

    def test_corrupt_and_hash_mismatch_fail_without_mutation(self):
        receipt = upload_receipt(self.purchase, b"not a pdf", "bad.pdf", "application/pdf")
        with self.assertRaises(InvoicePacketError):
            build_invoice_packet(self.invoice)
        Path(receipt.storage_path).write_bytes(b"tampered")
        with self.assertRaisesRegex(InvoicePacketError, "integrity"):
            build_invoice_packet(self.invoice)
        self.assertEqual(self.path.read_bytes(), self.data)

    def test_encrypted_and_limits_fail_clearly(self):
        encrypted = PdfWriter()
        encrypted.add_blank_page(width=612, height=792)
        encrypted.encrypt("secret")
        content = io.BytesIO()
        encrypted.write(content)
        upload_receipt(self.purchase, content.getvalue(), "locked.pdf", "application/pdf")
        with self.assertRaisesRegex(InvoicePacketError, "password-protected"):
            build_invoice_packet(self.invoice)
        with mock.patch("core.invoice_packets.MAX_PACKET_RECEIPTS", 0):
            with self.assertRaises(InvoicePacketError):
                build_invoice_packet(self.invoice)

    def test_auth_drafts_and_invalid_versions(self):
        url = reverse("invoice_receipts_download", args=[self.invoice.pk])
        self.assertEqual(self.client.get(url, {"version": "bad"}).status_code, 302)
        self.client.logout()
        self.assertIn("/accounts/login/", self.client.get(url).url)
        self.invoice.status = "draft"
        self.invoice.save()
        with self.assertRaises(InvoicePacketError):
            build_invoice_packet(self.invoice)

    def test_historical_version_uses_its_own_purchase_snapshot(self):
        self.pdf.is_current = False
        self.pdf.save()
        InvoicePDF.objects.create(invoice=self.invoice, version=2, is_current=True,
            storage_path=str(self.path), sha256_hex=self.pdf.sha256_hex, byte_length=len(self.data),
            snapshot={"number": "2026-001", "purchases": []})
        upload_receipt(self.purchase, sample_pdf("Historical source"), "old-source.pdf", "application/pdf")
        old, _ = build_invoice_packet(self.invoice, 1)
        current, _ = build_invoice_packet(self.invoice)
        self.assertEqual(len(PdfReader(io.BytesIO(old)).pages), 3)
        self.assertEqual(len(PdfReader(io.BytesIO(current)).pages), 2)
