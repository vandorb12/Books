"""Derived local submission PDFs; issued invoices and source receipts stay intact."""
import hashlib
import io
from xml.sax.saxutils import escape

from PIL import Image, ImageOps
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import letter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
from reportlab.lib.styles import getSampleStyleSheet

from .finalize import get_pdf_bytes, FinalizeServiceError
from .models import ReceiptDocument
from .purchases import receipt_bytes, PurchaseServiceError

MAX_PACKET_BYTES = 50 * 1024 * 1024
MAX_PACKET_PAGES = 200
MAX_PACKET_RECEIPTS = 50
MAX_IMAGE_PIXELS = 25_000_000


class InvoicePacketError(Exception):
    pass


def _reader(data):
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        raise InvoicePacketError("A receipt is password-protected. Upload an unlocked copy.")
    if not reader.pages or len(reader.pages) > MAX_PACKET_PAGES:
        raise InvoicePacketError("A document is empty or exceeds the 200-page package limit.")
    return reader


def _image_pdf(data):
    with Image.open(io.BytesIO(data)) as image:
        if image.format not in ("JPEG", "PNG"):
            raise InvoicePacketError("Upload this receipt as a PDF, JPEG, or PNG.")
        if image.width * image.height > MAX_IMAGE_PIXELS:
            raise InvoicePacketError("Receipt image is too large. Use an image under 25 million pixels.")
        image = ImageOps.exif_transpose(image).convert("RGB")
        output = io.BytesIO()
        page = canvas.Canvas(output, pagesize=letter)
        width, height = letter
        scale = min((width - 72) / image.width, (height - 72) / image.height)
        drawn_width, drawn_height = image.width * scale, image.height * scale
        page.drawImage(ImageReader(image), (width - drawn_width) / 2,
                       (height - drawn_height) / 2, drawn_width, drawn_height)
        page.showPage()
        page.save()
        return output.getvalue()


def build_invoice_packet(invoice, version=None):
    """Invoice version + manifest + current receipts for frozen billed purchases.

    Support may change after issuance; the manifest identifies the exact copies.
    A missing receipt is listed; an existing unusable one prevents silent omission.
    """
    try:
        pdf = (invoice.pdf_versions.filter(version=version).first() if version is not None
               else invoice.pdf_versions.filter(is_current=True).first())
        if not pdf or invoice.status == "draft":
            raise InvoicePacketError("Create the invoice PDF before downloading it with receipts.")
        data, _, _ = get_pdf_bytes(invoice, pdf.version)
        if len(data) > MAX_PACKET_BYTES:
            raise InvoicePacketError("The package exceeds 50 MB. Download receipts separately.")
        if "purchases" not in pdf.snapshot:
            raise InvoicePacketError("This invoice version has no saved purchase checklist. Download the invoice alone.")
        purchases = pdf.snapshot["purchases"]
        if len(purchases) > MAX_PACKET_RECEIPTS:
            raise InvoicePacketError("This package exceeds 50 receipts. Download receipts separately.")
        invoice_reader = _reader(data)
        size = len(data)
        pages = len(invoice_reader.pages)
        attachments = []
        checklist = []
        for purchase in purchases:
            receipt = ReceiptDocument.objects.filter(purchase_id=purchase["purchase_id"], is_current=True).order_by("-uploaded_at", "-pk").first()
            label = f"{purchase['description']} — ${purchase['cents'] // 100}.{purchase['cents'] % 100:02d}"
            if receipt is None:
                checklist.append((label, "MISSING RECEIPT — not included"))
                continue
            if receipt.byte_length > MAX_PACKET_BYTES - size:
                raise InvoicePacketError("The package exceeds 50 MB. Download receipts separately.")
            source = receipt_bytes(receipt)
            size += len(source)
            if size > MAX_PACKET_BYTES:
                raise InvoicePacketError("The package exceeds 50 MB. Download receipts separately.")
            if len(source) != receipt.byte_length or hashlib.sha256(source).hexdigest() != receipt.sha256_hex:
                raise InvoicePacketError(f"Receipt '{receipt.filename}' failed its file integrity check.")
            if receipt.content_type == "application/pdf":
                attachment = _reader(source)
            elif receipt.content_type in ("image/jpeg", "image/png"):
                attachment = _reader(_image_pdf(source))
            else:
                raise InvoicePacketError(f"Receipt '{receipt.filename}' has an unsupported format.")
            pages += len(attachment.pages)
            if pages > MAX_PACKET_PAGES:
                raise InvoicePacketError("The package exceeds 200 pages. Download receipts separately.")
            attachments.append(attachment)
            checklist.append((label, f"Receipt {receipt.pk}: {receipt.filename}; {len(attachment.pages)} page(s). SHA-256: {receipt.sha256_hex}"))

        styles = getSampleStyleSheet()
        story = [Paragraph("Receipt checklist", styles["Heading1"]),
                 Paragraph(escape(f"Invoice {pdf.snapshot.get('number', invoice.number)} — version {pdf.version}"), styles["Normal"]),
                 Paragraph("This package includes the current receipts at download time. Missing receipts are listed below. The issued invoice is unchanged.", styles["Normal"]),
                 Paragraph(f"Invoice SHA-256: {pdf.sha256_hex}", styles["Normal"]), Spacer(1, 12)]
        for label, detail in checklist:
            story.extend([Paragraph(escape(label), styles["Heading3"]), Paragraph(escape(detail), styles["Normal"]), Spacer(1, 8)])
        if not checklist:
            story.append(Paragraph("No reimbursable purchases on this invoice version.", styles["Normal"]))
        manifest = io.BytesIO()
        SimpleDocTemplate(manifest, pagesize=letter).build(story)
        manifest_reader = _reader(manifest.getvalue())
        if pages + len(manifest_reader.pages) > MAX_PACKET_PAGES:
            raise InvoicePacketError("The package exceeds 200 pages. Download receipts separately.")
        writer = PdfWriter()
        for reader in (invoice_reader, manifest_reader, *attachments):
            for page in reader.pages:
                copied = writer.add_page(page, excluded_keys=["/AA"])
                # Keep printed annotation appearances (stamps/form values),
                # while excluding document actions from the derived package.
                for annotation in copied.get("/Annots", []):
                    annotation = annotation.get_object()
                    annotation.pop("/A", None)
                    annotation.pop("/AA", None)
        output = io.BytesIO()
        writer.write(output)
        combined = output.getvalue()
        if len(combined) > MAX_PACKET_BYTES:
            raise InvoicePacketError("The package exceeds 50 MB. Download receipts separately.")
        return combined, f"{invoice.number}_v{pdf.version}_with_receipts.pdf"
    except InvoicePacketError:
        raise
    except (FinalizeServiceError, PurchaseServiceError) as exc:
        raise InvoicePacketError(str(exc)) from exc
    except Exception as exc:
        raise InvoicePacketError("A document could not be read. Check the attached receipts and upload valid PDF, JPEG, or PNG copies.") from exc
