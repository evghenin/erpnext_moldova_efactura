"""Outgoing e-Factura attached documents taken from Payment Entries or POS invoice payments."""

from __future__ import annotations

import base64
import os
import re
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape
from datetime import datetime

import frappe
from frappe.utils import cint, flt, getdate

_MEV_URL = re.compile(r"https?://[^\s\"'<>]*mev\.sfs\.md[^\s\"'<>]*", re.IGNORECASE)
_FILE_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png"}
_RECEIPT_WIDTH_MM = 80
_A4_WIDTH_MM = 210
_A4_HEIGHT_MM = 297
_RECEIPT_DPI = 144
_POS_APP = "erpnext_moldova_pos"


def document_names_by_mode() -> dict[str, str]:
	attach = cint(frappe.db.get_single_value("eFactura Settings", "attach_payment_documents"))
	receipt_text = cint(frappe.db.get_single_value("eFactura Settings", "include_payment_information"))
	if not attach and not receipt_text:
		return {}
	rows = frappe.get_all(
		"eFactura Payment Document",
		filters={"parent": "eFactura Settings", "parenttype": "eFactura Settings"},
		fields=["mode_of_payment", "document_name"],
	)
	names = {}
	for row in rows:
		mode = (row.mode_of_payment or "").strip()
		title = (row.document_name or "").strip()
		if mode and title:
			names[mode] = title
	return names


def pos_installed() -> bool:
	return _POS_APP in frappe.get_installed_apps()


def payments_for_sales_invoice(sales_invoice: str) -> list[dict]:
	if not sales_invoice:
		return []
	return frappe.db.sql(
		"""
		SELECT pe.name, pe.mode_of_payment, pe.reference_no, pe.reference_date,
			pe.remarks, pe.posting_date, pe.paid_amount, per.allocated_amount
		FROM `tabPayment Entry` pe
		INNER JOIN `tabPayment Entry Reference` per ON per.parent = pe.name
		WHERE per.reference_doctype = 'Sales Invoice'
			AND per.reference_name = %(sales_invoice)s
			AND pe.docstatus = 1
		ORDER BY pe.posting_date, pe.name
		""",
		{"sales_invoice": sales_invoice},
		as_dict=True,
	)


def invoice_payments_for_sales_invoice(sales_invoice: str) -> list[dict]:
	"""POS tender rows stored on the Sales Invoice itself."""
	if not sales_invoice:
		return []
	return frappe.get_all(
		"Sales Invoice Payment",
		filters={"parent": sales_invoice, "parenttype": "Sales Invoice"},
		fields=["name", "mode_of_payment", "amount", "reference_no", "idx"],
		order_by="idx asc",
	)


def pos_fiscal_receipt_for(sales_invoice: str) -> dict | None:
	"""Linked POS Fiscal Receipt for a POS sale, when erpnext_moldova_pos is installed."""
	if not sales_invoice or not pos_installed():
		return None
	if not frappe.db.exists("DocType", "POS Fiscal Receipt"):
		return None
	rows = frappe.get_all(
		"POS Fiscal Receipt",
		filters={"sales_invoice": sales_invoice},
		fields=["name", "receipt_number", "sale_at", "mev_verification_url"],
		order_by="creation desc",
		limit=1,
	)
	return rows[0] if rows else None


def pos_receipt_pdf(receipt_name: str | None) -> str | None:
	"""First PDF attached to the POS Fiscal Receipt (bon fiscal copy)."""
	if not receipt_name:
		return None
	files = frappe.get_all(
		"File",
		filters={"attached_to_doctype": "POS Fiscal Receipt", "attached_to_name": receipt_name},
		fields=["name", "file_name"],
		order_by="creation asc",
	)
	for file_row in files:
		ext = os.path.splitext(file_row.file_name or "")[1].lower()
		if ext == ".pdf" or (file_row.file_name or "").startswith("bon_fiscal_"):
			return file_row.name
	return None


def mev_urls(*texts: str | None) -> list[str]:
	found = []
	seen = set()
	for text in texts:
		if not text:
			continue
		for match in _MEV_URL.findall(text):
			url = match.rstrip(".,);")
			if url not in seen:
				seen.add(url)
				found.append(url)
	return found


def comment_text(payment_entry: str) -> str:
	rows = frappe.get_all(
		"Comment",
		filters={
			"reference_doctype": "Payment Entry",
			"reference_name": payment_entry,
			"comment_type": "Comment",
		},
		fields=["content"],
	)
	return "\n".join((row.content or "") for row in rows)


_PDF_ROWS = (
	("Tipul plății", "Тип оплаты", "type"),
	("Numărul bonului / tranzacției", "Номер чека / транзакции", "number"),
	("Data bonului / tranzacției", "Дата чека / транзакции", "date_label"),
	("Suma plătită", "Оплаченная сумма", "paid_amount_label"),
	("Suma alocată", "Распределённая сумма", "allocated_amount_label"),
	("Link de verificare MEV", "Ссылка проверки MEV", "url"),
)
def payment_pdf_file_name(efactura) -> str:
	return f"situatia-platilor-{efactura.name}.pdf"


def sfs_payment_pdf_file_name() -> str:
	"""Name SFS shows in the attached-documents list. The stored file keeps the document id."""
	return "situatia-platilor.pdf"


def attached_document_rows(sales_invoice: str) -> list[dict]:
	names = document_names_by_mode()
	if not names or not sales_invoice:
		return []
	pos_rows = _pos_attached_document_rows(sales_invoice, names)
	if pos_rows is not None:
		return pos_rows
	rows = []
	for payment in payments_for_sales_invoice(sales_invoice):
		title = names.get((payment.mode_of_payment or "").strip())
		if not title:
			continue
		urls = mev_urls(payment.remarks, comment_text(payment.name))
		row = {
			"type": title,
			"number": (payment.reference_no or "").strip(),
			"paid_amount": flt(payment.paid_amount),
			"allocated_amount": flt(payment.allocated_amount),
			"url": urls[0] if urls else "",
			"urls": urls,
		}
		if payment.reference_date:
			row["date"] = datetime.combine(getdate(payment.reference_date), datetime.min.time()).isoformat()
		row["payment_entry"] = payment.name
		rows.append(row)
	return rows


def _pos_attached_document_rows(sales_invoice: str, names: dict[str, str]) -> list[dict] | None:
	"""When a POS Fiscal Receipt exists, use invoice payments and the receipt PDF/MEV data.

	Returns None when POS is not in play so Payment Entry lookup remains the default.
	"""
	receipt = pos_fiscal_receipt_for(sales_invoice)
	if not receipt:
		return None
	receipt_number = (receipt.receipt_number or "").strip()
	url = (receipt.mev_verification_url or "").strip()
	urls = mev_urls(url) if url else []
	url = urls[0] if urls else url
	when = receipt.sale_at
	if not when:
		when = frappe.db.get_value("Sales Invoice", sales_invoice, "posting_date")
	date_iso = ""
	if when:
		date_iso = datetime.combine(getdate(when), datetime.min.time()).isoformat()
	pdf_file = pos_receipt_pdf(receipt.name)
	rows = []
	for payment in invoice_payments_for_sales_invoice(sales_invoice):
		amount = flt(payment.amount)
		if amount <= 0:
			continue
		title = names.get((payment.mode_of_payment or "").strip())
		if not title:
			continue
		number = receipt_number or (payment.reference_no or "").strip()
		row = {
			"type": title,
			"number": number,
			"paid_amount": amount,
			"allocated_amount": amount,
			"url": url,
			"urls": urls or ([url] if url else []),
			"pos_fiscal_receipt": receipt.name,
		}
		if date_iso:
			row["date"] = date_iso
		# Attach the bon fiscal PDF once so merge_pdfs does not duplicate pages.
		if pdf_file and not rows:
			row["file"] = pdf_file
		rows.append(row)
	return rows


def payment_files(payment_names: list[str]) -> dict[str, str]:
	"""First pdf/image File name for each Payment Entry, in posting order of payment_names."""
	if not payment_names:
		return {}
	files = frappe.get_all(
		"File",
		filters={"attached_to_doctype": "Payment Entry", "attached_to_name": ["in", payment_names]},
		fields=["name", "file_name", "attached_to_name"],
		order_by="creation asc",
	)
	found = {}
	for file_row in files:
		ext = os.path.splitext(file_row.file_name or "")[1].lower()
		if ext not in _FILE_EXTENSIONS:
			continue
		found.setdefault(file_row.attached_to_name, file_row.name)
	return found


def sync_attached_documents(doc) -> None:
	"""Fill an empty draft table from Payment Entries / POS before the form opens. Existing rows stay as edited."""
	if cint(getattr(doc, "docstatus", 0)) != 0:
		return
	if doc.get("attached_documents"):
		return
	from erpnext_moldova_efactura.utils.si_link import sales_invoice_of

	source = attached_document_rows(sales_invoice_of(doc))
	if not source:
		return
	files = payment_files([row["payment_entry"] for row in source if row.get("payment_entry")])
	for row in source:
		doc.append(
			"attached_documents",
			{
				"payment_entry": row.get("payment_entry"),
				"document_type": row["type"],
				"document_number": row.get("number"),
				"paid_amount": row.get("paid_amount"),
				"allocated_amount": row.get("allocated_amount"),
				"verification_url": row.get("url"),
				"document_date": (row.get("date") or "")[:10] or None,
				"file": row.get("file") or files.get(row.get("payment_entry")),
			},
		)


def xml_rows_from_doc(doc) -> list[dict]:
	if not cint(frappe.db.get_single_value("eFactura Settings", "attach_payment_documents")):
		return []
	rows = []
	for row in doc.get("attached_documents") or []:
		title = (row.document_type or "").strip()
		if not title:
			continue
		item = {"type": title, "payment_entry": row.payment_entry, "file": row.file}
		number = (row.document_number or "").strip()
		if number:
			item["number"] = number
		if row.document_date:
			item["date"] = datetime.combine(getdate(row.document_date), datetime.min.time()).isoformat()
			item["date_label"] = getdate(row.document_date).strftime("%d.%m.%Y")
		item["paid_amount_label"] = _money(getattr(row, "paid_amount", None))
		item["allocated_amount_label"] = _money(getattr(row, "allocated_amount", None))
		item["url"] = (getattr(row, "verification_url", None) or "").strip()
		rows.append(item)
	return rows


def append_attached_documents(_supplier_info, _rows: list[dict]) -> None:
	"""The 2025 API guide attaches a PDF via FileName and FileContent, not invoice XML elements."""
	return None


def append_payment_receipt_text(supplier_info, efactura) -> None:
	"""Write payment lines into Notes. The PDF attachment does not fill this element."""
	if not cint(frappe.db.get_single_value("eFactura Settings", "include_payment_information")):
		return
	from erpnext_moldova_efactura.utils.si_link import sales_invoice_of

	rows = attached_document_rows(sales_invoice_of(efactura))
	if not rows:
		return
	currency = (getattr(efactura, "ef_currency", None) or getattr(efactura, "currency", None) or "").strip()
	annotation = (frappe.db.get_single_value("eFactura Settings", "payment_information_annotation") or "").strip()
	ET.SubElement(supplier_info, "Notes").text = _payment_notes(rows, currency, annotation)


def _payment_notes(rows: list[dict], currency: str, annotation: str) -> str:
	blocks = []
	allocated_total = 0
	for index, row in enumerate(rows, start=1):
		when = ""
		if row.get("date"):
			when = getdate(row["date"][:10]).strftime("%d.%m.%Y")
		paid = _format_money(row.get("paid_amount"), currency)
		allocated = flt(row.get("allocated_amount"))
		allocated_total += allocated
		lines = [f"{index}. {row.get('type') or ''} nr. {row.get('number') or ''} din {when} în sumă de {paid}"]
		lines.append(f"   Sumă alocată facturii: {_format_money(allocated, currency)}")
		url = (row.get("url") or "").strip()
		if not url and row.get("urls"):
			url = (row["urls"][0] or "").strip()
		if url:
			lines.append(f"   {url}")
		blocks.append("\n".join(lines))
	parts = []
	if annotation:
		parts.append(annotation)
	parts.append("\n\n".join(blocks))
	parts.append(f"Total alocat facturii: {_format_money(allocated_total, currency)}")
	return "\n\n".join(parts)


def _format_money(amount, currency: str) -> str:
	return frappe.utils.fmt_money(flt(amount), currency=currency or None).strip()


def _money(value) -> str:
	if value is None or value == "":
		return ""
	return f"{flt(value):.2f}"


def _esc(value) -> str:
	return frappe.utils.escape_html(value or "")


def _cell_html(key: str, row: dict) -> str:
	if key != "url":
		return _esc(row.get(key))
	url = (row.get("url") or "").strip()
	if not url:
		return ""
	safe = _esc(url)
	return f'<a href="{safe}">{safe}</a>'


def cover_html(rows: list[dict]) -> str:
	blocks = []
	for index, row in enumerate(rows, start=1):
		body = []
		for ro, ru, key in _PDF_ROWS:
			body.append(
				"<tr>"
				f"<td class='label'><div class='ro'>{ro}</div><div class='ru'>{ru}</div></td>"
				f"<td class='value'>{_cell_html(key, row)}</td>"
				"</tr>"
			)
		heading = f"<h2>Document {index}</h2>" if len(rows) > 1 else ""
		blocks.append(heading + "<table>" + "".join(body) + "</table>")
	return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"/>
<style>
body {{ font-family: DejaVu Sans, sans-serif; font-size: 12pt; color: #111; }}
table {{ width: 100%; border-collapse: collapse; margin-bottom: 28px; }}
td {{ border: 1px solid #ccc; padding: 10px 12px; vertical-align: top; }}
td.label {{ width: 46%; }}
.ro {{ font-weight: 700; }}
.ru {{ font-weight: 400; color: #444; margin-top: 2px; }}
td.value {{ font-size: 13pt; }}
h2 {{ font-size: 13pt; margin: 0 0 8px; }}
</style></head><body>
<h1>Documente anexate</h1>
{''.join(blocks)}
</body></html>"""


def _mm_to_px(mm: float, dpi: int = _RECEIPT_DPI) -> int:
	return max(1, round(mm / 25.4 * dpi))


def _layout_receipt_pages(image):
	"""Fit a receipt to 80mm wide. Slice overflow to A4 height and place strips left to right."""
	from PIL import Image

	if image.mode not in ("RGB", "L"):
		image = image.convert("RGB")
	page_w = _mm_to_px(_A4_WIDTH_MM)
	page_h = _mm_to_px(_A4_HEIGHT_MM)
	receipt_w = _mm_to_px(_RECEIPT_WIDTH_MM)
	scaled_h = max(1, round(image.height * receipt_w / image.width))
	image = image.resize((receipt_w, scaled_h), Image.Resampling.LANCZOS)
	strips = []
	top = 0
	while top < scaled_h:
		strips.append(image.crop((0, top, receipt_w, min(top + page_h, scaled_h))))
		top += page_h
	columns = max(1, page_w // receipt_w)
	pages = []
	for start in range(0, len(strips), columns):
		page = Image.new("RGB", (page_w, page_h), "white")
		for index, strip in enumerate(strips[start : start + columns]):
			page.paste(strip, (index * receipt_w, 0))
		pages.append(page)
	return pages


def _as_pdf(content: bytes, file_name: str) -> bytes | None:
	if not content:
		return None
	ext = os.path.splitext(file_name or "")[1].lower()
	if ext == ".pdf" or content[:4] == b"%PDF":
		return content
	if ext not in _FILE_EXTENSIONS:
		return None
	from io import BytesIO

	from PIL import Image

	pages = _layout_receipt_pages(Image.open(BytesIO(content)))
	out = BytesIO()
	pages[0].save(
		out,
		format="PDF",
		save_all=True,
		append_images=pages[1:],
		resolution=_RECEIPT_DPI,
	)
	return out.getvalue()


def merge_pdfs(cover: bytes, sources: list[bytes]) -> bytes:
	from io import BytesIO

	from pypdf import PdfReader, PdfWriter

	writer = PdfWriter()
	for page in PdfReader(BytesIO(cover)).pages:
		writer.add_page(page)
	for source in sources:
		if not source:
			continue
		for page in PdfReader(BytesIO(source)).pages:
			writer.add_page(page)
	out = BytesIO()
	writer.write(out)
	return out.getvalue()


def source_pdf(file_name: str | None) -> bytes | None:
	if not file_name:
		return None
	file_doc = frappe.get_doc("File", file_name)
	content = file_doc.get_content()
	if isinstance(content, str):
		content = content.encode()
	return _as_pdf(content or b"", file_doc.file_name)


def payment_qr(data: str) -> str:
	"""Data-URI PNG for a verification URL. Available in print formats as payment_qr()."""
	if not data:
		return ""
	from base64 import b64encode
	from io import BytesIO

	from pyqrcode import create as qrcreate

	buffer = BytesIO()
	qrcreate(str(data)).png(buffer, scale=4)
	return "data:image/png;base64," + b64encode(buffer.getvalue()).decode()


_CSS_URL = re.compile(r"url\(\s*[^)]+\)", re.IGNORECASE)


def _drop_fetched_css_urls(css: str) -> str:
	def replace(match: re.Match) -> str:
		if "data:" in match.group(0):
			return match.group(0)
		return "none"

	return _CSS_URL.sub(replace, css)


def _inline_print_styles(html: str) -> str:
	"""Keep Frappe print CSS, but read it from disk so wkhtmltopdf does not resolve the site host."""
	from bs4 import BeautifulSoup

	soup = BeautifulSoup(html, "html.parser")
	sites = frappe.local.sites_path
	for link in list(soup.find_all("link")):
		href = link.get("href") or ""
		marker = "/assets/"
		if marker not in href:
			continue
		relative = href.split(marker, 1)[1].split("?", 1)[0]
		path = os.path.join(sites, "assets", relative)
		css = ""
		if os.path.isfile(path):
			with open(path, encoding="utf-8", errors="ignore") as handle:
				css = _drop_fetched_css_urls(handle.read())
		style = soup.new_tag("style")
		style.string = css
		link.replace_with(style)
	return str(soup)


def _cover_pdf(efactura, rows: list[dict]) -> bytes:
	from frappe.utils.pdf import get_pdf

	print_format = (frappe.db.get_single_value("eFactura Settings", "payment_print_format") or "").strip()
	if not print_format:
		return get_pdf(cover_html(rows))
	language = (frappe.db.get_single_value("eFactura Settings", "payment_language") or "").strip()
	letterhead = (frappe.db.get_single_value("eFactura Settings", "payment_letterhead") or "").strip()
	from frappe.translate import print_language

	with print_language(language):
		html = frappe.get_print(
			"Sales eFactura",
			efactura.name,
			print_format=print_format,
			doc=efactura,
			as_pdf=False,
			letterhead=letterhead or None,
			no_letterhead=0 if letterhead else 1,
		)
	return get_pdf(
		_inline_print_styles(html),
		options={
			"load-error-handling": "ignore",
			"load-media-error-handling": "ignore",
		},
	)


def build_payment_pdf(efactura, rows: list[dict]) -> bytes:
	cover = _cover_pdf(efactura, rows)
	sources = [source_pdf(row.get("file")) for row in rows]
	return merge_pdfs(cover, [src for src in sources if src])


def save_payment_pdf(efactura, content: bytes):
	file_name = payment_pdf_file_name(efactura)
	existing = frappe.get_all(
		"File",
		filters={
			"attached_to_doctype": "Sales eFactura",
			"attached_to_name": efactura.name,
			"file_name": file_name,
		},
		pluck="name",
	)
	for name in existing:
		frappe.delete_doc("File", name, ignore_permissions=True, force=True)
	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": file_name,
			"attached_to_doctype": "Sales eFactura",
			"attached_to_name": efactura.name,
			"is_private": 1,
			"content": content,
		}
	)
	file_doc.save(ignore_permissions=True)
	return file_doc


def attach_payment_pdf(efactura) -> None:
	"""Create or replace situatia-platilor-{name}.pdf from current attached_documents and series/number."""
	rows = xml_rows_from_doc(efactura)
	if not rows:
		return
	save_payment_pdf(efactura, build_payment_pdf(efactura, rows))


def refresh_payment_pdf(efactura) -> None:
	"""Rebuild the payment PDF after series/number are known so the cover no longer shows the ERP name."""
	if not (getattr(efactura, "ef_series", None) and getattr(efactura, "ef_number", None)):
		return
	attach_payment_pdf(efactura)


def payment_pdf_attachment(efactura) -> dict | None:
	"""Send the PDF already stored on the submitted document."""
	stored_name = payment_pdf_file_name(efactura)
	file_name = frappe.db.get_value(
		"File",
		{
			"attached_to_doctype": "Sales eFactura",
			"attached_to_name": efactura.name,
			"file_name": stored_name,
		},
		"name",
	)
	if not file_name:
		return None
	content = frappe.get_doc("File", file_name).get_content()
	if isinstance(content, str):
		content = content.encode()
	if not content:
		return None
	return {
		"FileName": sfs_payment_pdf_file_name(),
		"FileContent": base64.b64encode(content).decode(),
	}


def embed_payment_file(invoices_xml: str | bytes, attachment: dict) -> str:
	"""Put the PDF inside AdditionalInformation. SFS stores that pair and drops SOAP Attachment."""
	if isinstance(invoices_xml, bytes):
		invoices_xml = invoices_xml.decode("utf-8")
	file_name = escape(str(attachment.get("FileName") or ""))
	file_content = str(attachment.get("FileContent") or "")
	if not file_name or not file_content:
		return invoices_xml
	block = f"<FileName>{file_name}</FileName><FileContent>{file_content}</FileContent>"
	if "<FileContent>" in invoices_xml and "<AdditionalInformation>" in invoices_xml:
		return invoices_xml
	marker = "<AdditionalInformation>"
	if marker not in invoices_xml:
		return invoices_xml
	return invoices_xml.replace(marker, marker + block, 1)


