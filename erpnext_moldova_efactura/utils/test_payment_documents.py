import unittest
import xml.etree.ElementTree as ET
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from erpnext_moldova_efactura.utils.payment_documents import (
	append_attached_documents,
	attached_document_rows,
	mev_urls,
)


def _payment(name, mode, number, amount, remarks="", day=29):
	return SimpleNamespace(
		name=name,
		mode_of_payment=mode,
		reference_no=number,
		reference_date=date(2026, 9, day),
		remarks=remarks,
		paid_amount=amount + 5,
		allocated_amount=amount,
	)


class TestPaymentDocuments(unittest.TestCase):
	def test_print_stylesheet_is_inlined_from_disk(self):
		from erpnext_moldova_efactura.utils.payment_documents import _inline_print_styles

		html = _inline_print_styles(
			'<link rel="stylesheet" href="http://development.localhost:8000/assets/frappe/dist/css/print.bundle.css">'
			"<script>document.addEventListener('DOMContentLoaded', () => {})</script>"
			'<img src="https://mev.sfs.md/x">'
			'<img src="data:image/png;base64,aaa">'
		)
		self.assertNotIn("development.localhost", html)
		self.assertIn("mev.sfs.md", html)
		self.assertIn("<style>", html)
		self.assertIn("addEventListener", html)
		self.assertIn("data:image/png;base64,aaa", html)

	def test_cover_pdf_passes_language_and_letterhead(self):
		from erpnext_moldova_efactura.utils.payment_documents import _cover_pdf

		values = {
			"payment_print_format": "e-Factura Payment Details",
			"payment_language": "ro",
			"payment_letterhead": "Hotel Life",
		}
		with (
			patch(
				"erpnext_moldova_efactura.utils.payment_documents.frappe.db.get_single_value",
				side_effect=lambda _dt, field: values[field],
			),
			patch(
				"erpnext_moldova_efactura.utils.payment_documents.frappe.get_print",
				return_value="<html></html>",
			) as get_print,
			patch("frappe.utils.pdf.get_pdf", return_value=b"%PDF"),
			patch("frappe.translate.print_language") as print_language,
		):
			print_language.return_value.__enter__.return_value = None
			self.assertEqual(_cover_pdf(SimpleNamespace(name="ACC-SEF-2026-00073"), []), b"%PDF")
		print_language.assert_called_once_with("ro")
		self.assertEqual(get_print.call_args.kwargs["letterhead"], "Hotel Life")
		self.assertEqual(get_print.call_args.kwargs["no_letterhead"], 0)

	def test_payment_pdf_file_name_uses_document_id(self):
		from erpnext_moldova_efactura.utils.payment_documents import payment_pdf_file_name

		self.assertEqual(
			payment_pdf_file_name(SimpleNamespace(name="ACC-SEF-2026-00073")),
			"situatia-platilor-ACC-SEF-2026-00073.pdf",
		)

	@patch("erpnext_moldova_efactura.utils.payment_documents.attach_payment_pdf")
	def test_refresh_payment_pdf_requires_series_and_number(self, attach):
		from erpnext_moldova_efactura.utils.payment_documents import refresh_payment_pdf

		refresh_payment_pdf(SimpleNamespace(name="SEF-1", ef_series=None, ef_number=None))
		attach.assert_not_called()
		refresh_payment_pdf(SimpleNamespace(name="SEF-1", ef_series="AA", ef_number=None))
		attach.assert_not_called()
		doc = SimpleNamespace(name="SEF-1", ef_series="AA", ef_number="123")
		refresh_payment_pdf(doc)
		attach.assert_called_once_with(doc)

	def test_payment_qr_returns_png_data_uri(self):
		from erpnext_moldova_efactura.utils.payment_documents import payment_qr

		self.assertTrue(payment_qr("https://mev.sfs.md/c/abc").startswith("data:image/png;base64,"))
		self.assertEqual(payment_qr(""), "")

	def test_mev_url_is_kept_whole(self):
		self.assertEqual(
			mev_urls("see https://mev.sfs.md/c/abc."),
			["https://mev.sfs.md/c/abc"],
		)

	@patch("erpnext_moldova_efactura.utils.payment_documents.pos_fiscal_receipt_for", return_value=None)
	@patch("erpnext_moldova_efactura.utils.payment_documents.comment_text", return_value="")
	@patch("erpnext_moldova_efactura.utils.payment_documents.payments_for_sales_invoice")
	@patch("erpnext_moldova_efactura.utils.payment_documents.document_names_by_mode")
	def test_cash_and_bank_rows_skip_unmapped_mode(self, names, payments, _comments, _pos):
		names.return_value = {
			"Cash": "Bon fiscal (numerar)",
			"Bank": "Ordin de plata",
		}
		payments.return_value = [
			_payment("PE-CASH", "Cash", "36", 150, "https://mev.sfs.md/c/abc"),
			_payment("PE-BANK", "Bank", "OP-9", 10, day=28),
			_payment("PE-OTHER", "Wire", "1", 5),
		]
		rows = attached_document_rows("SINV-1")
		self.assertEqual(
			[row["type"] for row in rows],
			["Bon fiscal (numerar)", "Ordin de plata"],
		)
		self.assertEqual(rows[0]["number"], "36")
		self.assertEqual(rows[0]["paid_amount"], 155)
		self.assertEqual(rows[0]["allocated_amount"], 150)
		self.assertEqual(rows[0]["url"], "https://mev.sfs.md/c/abc")
		self.assertEqual(rows[0]["date"], "2026-09-29T00:00:00")
		self.assertEqual(rows[1]["number"], "OP-9")
		self.assertEqual(rows[1]["paid_amount"], 15)
		self.assertEqual(rows[1]["allocated_amount"], 10)

	@patch("erpnext_moldova_efactura.utils.payment_documents.pos_fiscal_receipt_for", return_value=None)
	@patch("erpnext_moldova_efactura.utils.payment_documents.document_names_by_mode", return_value={})
	def test_checkbox_off_adds_nothing(self, _names, _pos):
		self.assertEqual(attached_document_rows("SINV-1"), [])

	@patch(
		"erpnext_moldova_efactura.utils.payment_documents.pos_receipt_pdf",
		return_value="FILE-BON",
	)
	@patch(
		"erpnext_moldova_efactura.utils.payment_documents.invoice_payments_for_sales_invoice",
	)
	@patch("erpnext_moldova_efactura.utils.payment_documents.pos_fiscal_receipt_for")
	@patch("erpnext_moldova_efactura.utils.payment_documents.document_names_by_mode")
	def test_pos_invoice_uses_invoice_payments_and_fiscal_receipt(
		self, names, receipt, payments, _pdf
	):
		names.return_value = {
			"Cash": "Bon fiscal (numerar)",
			"Card": "Bon fiscal (card)",
		}
		receipt.return_value = SimpleNamespace(
			name="FR-00001",
			receipt_number="42",
			sale_at=date(2026, 10, 1),
			mev_verification_url="https://mev.sfs.md/c/pos",
		)
		payments.return_value = [
			SimpleNamespace(name="p1", mode_of_payment="Cash", amount=100, reference_no="", idx=1),
			SimpleNamespace(name="p2", mode_of_payment="Card", amount=50, reference_no="", idx=2),
			SimpleNamespace(name="p3", mode_of_payment="Wire", amount=5, reference_no="", idx=3),
			SimpleNamespace(name="p4", mode_of_payment="Cash", amount=0, reference_no="", idx=4),
		]
		rows = attached_document_rows("SINV-POS")
		self.assertEqual(
			[row["type"] for row in rows],
			["Bon fiscal (numerar)", "Bon fiscal (card)"],
		)
		self.assertEqual(rows[0]["number"], "42")
		self.assertEqual(rows[0]["paid_amount"], 100)
		self.assertEqual(rows[0]["allocated_amount"], 100)
		self.assertEqual(rows[0]["url"], "https://mev.sfs.md/c/pos")
		self.assertEqual(rows[0]["date"], "2026-10-01T00:00:00")
		self.assertEqual(rows[0]["file"], "FILE-BON")
		self.assertEqual(rows[0]["pos_fiscal_receipt"], "FR-00001")
		self.assertNotIn("payment_entry", rows[0])
		self.assertEqual(rows[1]["number"], "42")
		self.assertEqual(rows[1]["paid_amount"], 50)
		self.assertNotIn("file", rows[1])

	@patch("erpnext_moldova_efactura.utils.payment_documents.payment_files", return_value={})
	@patch("erpnext_moldova_efactura.utils.payment_documents.attached_document_rows")
	def test_sync_keeps_pos_receipt_file(self, source, _files):
		from erpnext_moldova_efactura.utils.payment_documents import sync_attached_documents

		source.return_value = [
			{
				"type": "Bon fiscal (numerar)",
				"number": "42",
				"paid_amount": 100,
				"allocated_amount": 100,
				"url": "https://mev.sfs.md/c/pos",
				"date": "2026-10-01T00:00:00",
				"file": "FILE-BON",
			}
		]
		appended = []
		doc = SimpleNamespace(
			docstatus=0,
			get=lambda key, default=None: default,
			append=lambda table, row: appended.append((table, row)),
		)
		with patch(
			"erpnext_moldova_efactura.utils.si_link.sales_invoice_of",
			return_value="SINV-POS",
		):
			sync_attached_documents(doc)
		self.assertEqual(len(appended), 1)
		self.assertEqual(appended[0][1]["file"], "FILE-BON")
		self.assertEqual(appended[0][1]["document_number"], "42")

	@patch("erpnext_moldova_efactura.utils.payment_documents.frappe.db.get_single_value", return_value=1)
	def test_xml_uses_edited_child_rows(self, _setting):
		from erpnext_moldova_efactura.utils.payment_documents import xml_rows_from_doc

		row = SimpleNamespace(
					document_type="Bon fiscal (card)",
					document_number="7",
					paid_amount=25,
					allocated_amount=20,
					verification_url="https://mev.sfs.md/c/abc",
					document_date=date(2026, 9, 28),
			payment_entry="PE-CARD",
			file=None,
		)
		doc = SimpleNamespace(attached_documents=[row], get=lambda key, default=None: [row])
		rows = xml_rows_from_doc(doc)
		self.assertEqual(rows[0]["type"], "Bon fiscal (card)")
		self.assertEqual(rows[0]["number"], "7")
		self.assertEqual(rows[0]["date_label"], "28.09.2026")
		self.assertEqual(rows[0]["paid_amount_label"], "25.00")
		self.assertEqual(rows[0]["allocated_amount_label"], "20.00")
		self.assertEqual(rows[0]["url"], "https://mev.sfs.md/c/abc")
		self.assertEqual(rows[0]["payment_entry"], "PE-CARD")

	@patch("erpnext_moldova_efactura.utils.payment_documents.payment_files", return_value={})
	@patch("erpnext_moldova_efactura.utils.payment_documents.attached_document_rows")
	def test_existing_rows_are_not_replaced(self, source, _files):
		from erpnext_moldova_efactura.utils.payment_documents import sync_attached_documents

		doc = SimpleNamespace(
			docstatus=0,
			get=lambda key, default=None: [SimpleNamespace(document_type="Edited")]
			if key == "attached_documents"
			else default,
			append=lambda *_args, **_kwargs: self.fail("existing rows were replaced"),
		)
		sync_attached_documents(doc)
		source.assert_not_called()

	@patch("erpnext_moldova_efactura.utils.si_link.sales_invoice_of", return_value="SINV-1")
	@patch(
		"erpnext_moldova_efactura.utils.payment_documents.frappe.db.get_single_value",
		side_effect=lambda _doctype, field, *_args, **_kwargs: {
			"include_payment_information": 1,
			"attach_payment_documents": 1,
			"payment_information_annotation": "Detalii privind plățile aferente facturii fiscale",
		}.get(field, 0),
	)
	@patch("erpnext_moldova_efactura.utils.payment_documents.attached_document_rows")
	@patch(
		"erpnext_moldova_efactura.utils.payment_documents._format_money",
		side_effect=lambda amount, currency: f"{float(amount):,.2f} {currency}".replace(",", " ").replace(".", ","),
	)
	def test_receipt_text_writes_lines_and_mev_links(self, _money, rows, _setting, _invoice):
		from erpnext_moldova_efactura.utils.payment_documents import append_payment_receipt_text

		rows.return_value = [
			{
				"type": "Bon fiscal (numerar)",
				"number": "1",
				"date": "2026-10-01T00:00:00",
				"paid_amount": 1465,
				"allocated_amount": 1465,
				"url": "https://mev.sfs.md/receipt-verifier/4E3C3926F74A7D974DDC0708CB084C80",
			},
			{
				"type": "Transfer bancar",
				"number": "4245",
				"date": "2026-10-06T00:00:00",
				"paid_amount": 200000,
				"allocated_amount": 5000,
			},
		]
		supplier = ET.Element("SupplierInfo")
		append_payment_receipt_text(supplier, SimpleNamespace(ef_currency="MDL"))
		notes = supplier.find("Notes").text
		self.assertIsNone(supplier.find("AttachedDocuments"))
		self.assertEqual(
			notes,
			"\n".join(
				[
					"Detalii privind plățile aferente facturii fiscale",
					"",
					"1. Bon fiscal (numerar) nr. 1 din 01.10.2026 în sumă de 1 465,00 MDL",
					"   Sumă alocată facturii: 1 465,00 MDL",
					"   https://mev.sfs.md/receipt-verifier/4E3C3926F74A7D974DDC0708CB084C80",
					"",
					"2. Transfer bancar nr. 4245 din 06.10.2026 în sumă de 200 000,00 MDL",
					"   Sumă alocată facturii: 5 000,00 MDL",
					"",
					"Total alocat facturii: 6 465,00 MDL",
				]
			),
		)

	def test_signed_xml_does_not_include_attached_documents(self):
		supplier = ET.Element("SupplierInfo")
		append_attached_documents(
			supplier,
			[{"type": "Transfer bancar", "number": "84", "date": "2026-09-29T00:00:00"}],
		)
		xml = ET.tostring(supplier, encoding="unicode")
		self.assertNotIn("AttachedDocuments", xml)
		self.assertNotIn("Transfer bancar", xml)

	def test_cover_html_has_bilingual_labels(self):
		from erpnext_moldova_efactura.utils.payment_documents import cover_html

		html = cover_html(
			[
				{
					"type": "Bon fiscal (numerar)",
					"number": "1",
					"date_label": "08.09.2026",
					"paid_amount_label": "1222.00",
					"allocated_amount_label": "1222.00",
					"url": "https://mev.sfs.md/c/abc",
				}
			]
		)
		self.assertIn("Tipul plății", html)
		self.assertIn("Тип оплаты", html)
		self.assertIn("Suma plătită", html)
		self.assertIn("Распределённая сумма", html)
		self.assertIn('href="https://mev.sfs.md/c/abc"', html)
		self.assertIn("class='ro'", html)
		self.assertIn("Bon fiscal (numerar)", html)
		self.assertNotIn("<h2>", html)

	def test_long_receipt_is_sliced_across_a4_columns(self):
		from io import BytesIO

		from PIL import Image
		from pypdf import PdfReader

		from erpnext_moldova_efactura.utils.payment_documents import _as_pdf

		# 80px wide and 30 times an A4 height at the 80mm scale: several columns.
		image = Image.new("RGB", (80, 80 * 30), "white")
		buffer = BytesIO()
		image.save(buffer, format="PNG")
		pdf = PdfReader(BytesIO(_as_pdf(buffer.getvalue(), "bon.png")))
		self.assertGreater(len(pdf.pages), 1)
		box = pdf.pages[0].mediabox
		self.assertAlmostEqual(float(box.width), 210 / 25.4 * 72, delta=2)
		self.assertAlmostEqual(float(box.height), 297 / 25.4 * 72, delta=2)

	def test_merge_pdfs_appends_source_pages(self):
		from io import BytesIO

		from pypdf import PdfReader, PdfWriter

		from erpnext_moldova_efactura.utils.payment_documents import merge_pdfs

		def one_page() -> bytes:
			writer = PdfWriter()
			writer.add_blank_page(width=200, height=200)
			out = BytesIO()
			writer.write(out)
			return out.getvalue()

		merged = merge_pdfs(one_page(), [one_page(), None])
		self.assertEqual(len(PdfReader(BytesIO(merged)).pages), 2)
