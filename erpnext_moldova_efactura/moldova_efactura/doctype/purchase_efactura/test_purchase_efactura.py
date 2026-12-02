# Copyright (c) 2026, Evgheni Nemerenco and Contributors
# See license.txt

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import cint, flt, get_time, getdate, now_datetime

from erpnext_moldova_efactura.utils.api_response import extract_invoices, invoice_xml
from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import _sfs_action_error
from erpnext_moldova_efactura.utils.buyer_status import (
	compose_buyer_status,
	should_create_incoming,
	status_label,
)
from erpnext_moldova_efactura.utils.invoice_xml import parse_invoice_xml, parse_sfs_amount, unescape_sfs_text
from erpnext_moldova_efactura.utils.item_map import resolve_item_code
from erpnext_moldova_efactura.utils.party import (
	normalize_idno,
	normalize_supplier_title,
	new_supplier_defaults,
	throw_if_supplier_idno_mismatch,
)
from erpnext_moldova_efactura.utils.taxpayer_type import taxpayer_type_from_sfs, taxpayer_type_to_sfs
from erpnext_moldova_efactura.utils.pef_currency import (
	apply_document_amounts_from_ef,
	default_document_currency,
	remap_xml_item_money,
)
from erpnext_moldova_efactura.utils.uom_map import (
	apply_qty_defaults,
	clear_uom_alias_cache,
	compute_buyer_item_qtys,
	resolve_uom,
)
SAMPLE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Document>
  <SupplierInfo>
    <Seria>EBJ</Seria>
    <Number>000066606</Number>
    <IssuedDate>2026-06-09T10:38:41</IssuedDate>
    <DeliveryDate>2026-06-09T10:38:01</DeliveryDate>
    <Supplier IDNO="1015608001255" Title="PRIM-LOGIST SRL" Address="Chisinau" CodTVA="0405427" TaxpayerType="1">
      <BankAccount BranchTitle="Bank" BranchCode="FTMD" Account="MD16FT2224"/>
    </Supplier>
    <Buyer IDNO="1024600026571" Title="HOTEL LIFE SRL" Address="Codru" CodTVA="0211775" TaxpayerType="1">
      <BankAccount BranchTitle="" BranchCode="" Account=""/>
    </Buyer>
    <Total>118.00</Total>
    <TotalTVA>18.00</TotalTVA>
    <Merchandises>
      <Row Code="A1" Name="Item A" UnitOfMeasure="buc" Quantity="2"
           UnitPriceWithoutTVA="50" TotalPriceWithoutTVA="100" TVA="18" TotalTVA="18" TotalPrice="118"/>
    </Merchandises>
  </SupplierInfo>
</Document>
"""


class TestEFacturaBuyerUtils(FrappeTestCase):
	def test_status_label(self):
		self.assertEqual(status_label(7), "Sent to Buyer")
		self.assertEqual(status_label(1), "Signed by Supplier")
		self.assertEqual(status_label(8), "Signed by Buyer")
		self.assertEqual(status_label(2), "Rejected")
		self.assertEqual(status_label(4), "Signing")
		self.assertEqual(status_label(6), "Archived")
		self.assertEqual(status_label(0), "")
		self.assertEqual(compose_buyer_status(8), "Signed by Buyer")
		self.assertEqual(compose_buyer_status(8, "PINV-001"), "Signed by Buyer")
		self.assertEqual(compose_buyer_status(7, "PINV-001"), "Sent to Buyer")

	def test_is_buyer_actionable_status(self):
		from erpnext_moldova_efactura.utils.buyer_status import is_buyer_actionable_status

		for code in (1, 7, 9):
			self.assertTrue(is_buyer_actionable_status(code), code)
		for code in (2, 3, 5, 8, 10, 11, None, ""):
			self.assertFalse(is_buyer_actionable_status(code), code)

	def test_should_create_incoming_respects_cancelled_setting(self):
		prev = frappe.db.get_single_value("eFactura Settings", "do_not_create_cancelled_invoices")
		try:
			frappe.db.set_single_value("eFactura Settings", "do_not_create_cancelled_invoices", 1)
			self.assertFalse(should_create_incoming(5))
			self.assertTrue(should_create_incoming(8))
			self.assertTrue(should_create_incoming(7))
			self.assertTrue(should_create_incoming(11))
			frappe.db.set_single_value("eFactura Settings", "do_not_create_cancelled_invoices", 0)
			self.assertTrue(should_create_incoming(5))
		finally:
			frappe.db.set_single_value("eFactura Settings", "do_not_create_cancelled_invoices", prev)

	def test_search_statuses_skip_archived_by_default(self):
		from erpnext_moldova_efactura.tasks.supplier_sync import supplier_search_statuses
		from erpnext_moldova_efactura.utils.buyer_status import buyer_search_statuses

		prev_in = frappe.db.get_single_value("eFactura Settings", "load_archived_purchase_efactura")
		prev_out = frappe.db.get_single_value("eFactura Settings", "load_archived_sales_efactura")
		try:
			frappe.db.set_single_value("eFactura Settings", "load_archived_purchase_efactura", 0)
			frappe.db.set_single_value("eFactura Settings", "load_archived_sales_efactura", 0)
			self.assertNotIn(6, buyer_search_statuses())
			self.assertNotIn(6, supplier_search_statuses())
			frappe.db.set_single_value("eFactura Settings", "load_archived_purchase_efactura", 1)
			frappe.db.set_single_value("eFactura Settings", "load_archived_sales_efactura", 1)
			self.assertIn(6, buyer_search_statuses())
			self.assertIn(6, supplier_search_statuses())
			self.assertNotIn(6, buyer_search_statuses()[:-1])
		finally:
			frappe.db.set_single_value("eFactura Settings", "load_archived_purchase_efactura", prev_in or 0)
			frappe.db.set_single_value("eFactura Settings", "load_archived_sales_efactura", prev_out or 0)

	def test_pef_bulk_eligibility(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			_pef_acceptable_skip_reason,
			_pef_signable_skip_reason,
			filter_acceptable,
			filter_signable,
		)

		self.assertIsNone(_pef_signable_skip_reason(frappe._dict(docstatus=1, ef_status=7)))
		self.assertIsNone(_pef_signable_skip_reason(frappe._dict(docstatus=1, ef_status=3)))
		self.assertEqual(
			_pef_signable_skip_reason(frappe._dict(docstatus=0, ef_status=7)),
			frappe._("Not submitted"),
		)
		self.assertEqual(
			_pef_signable_skip_reason(frappe._dict(docstatus=1, ef_status=8)),
			frappe._("Not eligible for signing"),
		)
		self.assertIsNone(_pef_acceptable_skip_reason(frappe._dict(docstatus=1, ef_status=1)))
		self.assertEqual(
			_pef_acceptable_skip_reason(frappe._dict(docstatus=1, ef_status=3)),
			frappe._("Not eligible for accepting"),
		)

		missing = filter_signable(["PEF-DOES-NOT-EXIST", "PEF-DOES-NOT-EXIST"])
		self.assertEqual(missing["signable"], [])
		self.assertEqual(len(missing["skipped"]), 1)
		self.assertEqual(missing["skipped"][0]["reason"], frappe._("Not found"))
		self.assertEqual(filter_acceptable([])["acceptable"], [])

		signable_row = frappe.get_all(
			"Purchase eFactura",
			filters={"docstatus": 1, "ef_status": ["in", ["Signed by Supplier", "Sent to Buyer"]]},
			fields=["name", "status"],
			limit=1,
		)
		if signable_row:
			mixed = filter_signable([signable_row[0].name, "PEF-DOES-NOT-EXIST"])
			self.assertEqual([row["name"] for row in mixed["signable"]], [signable_row[0].name])
			self.assertIn("status", mixed["signable"][0])
			self.assertEqual(mixed["skipped"][0]["name"], "PEF-DOES-NOT-EXIST")
			acceptable = filter_acceptable([signable_row[0].name, "PEF-DOES-NOT-EXIST"])
			self.assertEqual(len(acceptable["skipped"]), 1)
			self.assertTrue("acceptable" in acceptable)

	def test_normalize_idno(self):
		self.assertEqual(normalize_idno("1015 608 001 255"), "1015608001255")
		self.assertEqual(normalize_idno("1015608001255"), "1015608001255")
		self.assertEqual(normalize_idno(None), "")
		self.assertEqual(normalize_idno("IDNO-1015608001255"), "1015608001255")
		self.assertEqual(normalize_idno("1024600026571/0211775"), "1024600026571")
		self.assertEqual(normalize_idno("10246000265710211775"), "1024600026571")

	def test_throw_if_supplier_idno_mismatch_noop_without_supplier(self):
		throw_if_supplier_idno_mismatch(None, "1015608001255")
		throw_if_supplier_idno_mismatch("X", None)
		throw_if_supplier_idno_mismatch("X", "")

	def test_throw_unallocated_items_lists_rows(self):
		from erpnext_moldova_efactura.utils.pi_alloc import throw_unallocated_items

		items = [
			frappe._dict(
				idx=1,
				supplier_item_name="Item A",
				item_code="A",
				item_name="Item A",
				supplier_item_code="A1",
				ef_qty=2,
				qty=2,
				rate=50,
				purchase_invoice=None,
			),
			frappe._dict(
				idx=2,
				supplier_item_name="Item B",
				item_code="B",
				item_name="Item B",
				supplier_item_code="B1",
				ef_qty=1,
				qty=1,
				rate=10,
				purchase_invoice="PINV-1",
				pi_detail="PINV-1-1",
			),
			frappe._dict(
				idx=3,
				supplier_item_name="Item C",
				item_code="C",
				item_name="Item C",
				supplier_item_code="C1",
				ef_qty=4,
				qty=4,
				rate=20,
				purchase_invoice="",
			),
		]
		with self.assertRaises(frappe.ValidationError) as ctx:
			throw_unallocated_items(items, "Allocate all rows to a Purchase Invoice before submit", "MDL")
		msg = str(ctx.exception)
		self.assertIn("Row 1", msg)
		self.assertIn("Item A", msg)
		self.assertIn("Row 3", msg)
		self.assertIn("Item C", msg)
		self.assertNotIn("Item B", msg)
		self.assertIn("<li>", msg)

	def test_sfs_reject_response_errors(self):
		self.assertTrue(_sfs_action_error(None))
		self.assertEqual(_sfs_action_error({"ErrorMessage": "nope"}), "nope")
		self.assertTrue(_sfs_action_error({"Status": 3}))
		self.assertIsNone(_sfs_action_error({"Status": 2}))
		self.assertEqual(
			_sfs_action_error({"Results": {"InvoiceResult": {"Status": 3, "Message": "cannot reject"}}}),
			"cannot reject",
		)

	def test_extract_xml_invoice(self):
		resp = {
			"Results": {
				"XmlInvoice": {
					"Seria": "EBJ",
					"Number": "000066606",
					"InvoiceStatus": 8,
					"Xml": SAMPLE_XML,
				}
			}
		}
		invs = extract_invoices(resp)
		self.assertEqual(len(invs), 1)
		self.assertTrue(invoice_xml(invs[0]).startswith("<?xml"))

	def test_extract_invoices_accepts_list_results_and_soap_envelope(self):
		listed = extract_invoices(
			{
				"Results": [
					{"Seria": "EBL", "Number": "000550282", "InvoiceStatus": 1},
					{"Seria": "EBL", "Number": "000550283", "InvoiceStatus": 1},
				]
			}
		)
		self.assertEqual([inv["Number"] for inv in listed], ["000550282", "000550283"])
		wrapped = extract_invoices(
			{
				"SearchInvoicesResult": {
					"Results": {"Invoice": {"Seria": "EBL", "Number": "000550282", "InvoiceStatus": 1}}
				}
			}
		)
		self.assertEqual(wrapped[0]["Number"], "000550282")

	def test_merge_signed_by_supplier_inbox(self):
		from erpnext_moldova_efactura.tasks.buyer_sync import _merge_signed_by_supplier_inbox

		class _FakeBuyerClient:
			def search_invoices(self, actor_role, parameters, request_id=None):
				self.assert_status = parameters.get("InvoiceStatus")
				return {
					"Results": [
						{"Seria": "EBL", "Number": "000550282", "InvoiceStatus": 1},
					]
				}

			def get_invoices_for_signing(self, actor_role, order, request_id=None):
				if order == 2:
					return {
						"Results": {
							"XmlInvoice": {
								"Seria": "EBL",
								"Number": "000550299",
								"InvoiceStatus": 1,
							}
						}
					}
				return {"Results": {"XmlInvoice": []}}

		seen = {("AAA", "1"): 7}
		_merge_signed_by_supplier_inbox(_FakeBuyerClient(), seen, "Test Company")
		self.assertEqual(seen[("EBL", "000550282")], 1)
		self.assertEqual(seen[("EBL", "000550299")], 1)
		self.assertEqual(seen[("AAA", "1")], 7)

	def test_buying_rate_follows_xml_line_total(self):
		from erpnext_moldova_efactura.utils.buying_rate import buying_rate_for_row

		row = frappe._dict(
			qty=186.763,
			ef_qty=186.763,
			rate=26.08,
			rate_with_vat=31.296,
			net_amount=4870.23,
			amount=5844.28,
		)
		rate = buying_rate_for_row(row, vat_included=False)
		self.assertAlmostEqual(flt(rate * row.qty, 2), 4870.23, places=2)
		self.assertNotAlmostEqual(flt(row.rate * row.qty, 2), 4870.23, places=2)
		self.assertAlmostEqual(flt(row.rate * row.qty, 2), 4870.78, places=2)

	def test_parse_invoice_xml(self):
		parsed = parse_invoice_xml(SAMPLE_XML)
		self.assertEqual(parsed["ef_series"], "EBJ")
		self.assertEqual(parsed["ef_number"], "000066606")
		self.assertEqual(parsed["supplier"]["idno"], "1015608001255")
		self.assertEqual(parsed["supplier"]["taxpayer_type"], "Company")
		self.assertEqual(parsed["buyer"]["taxpayer_type"], "Company")
		self.assertEqual(len(parsed["items"]), 1)
		self.assertEqual(parsed["items"][0]["supplier_item_code"], "A1")
		self.assertEqual(parsed["items"][0]["supplier_uom"], "buc")
		self.assertEqual(parsed["items"][0]["ef_qty"], 2)
		self.assertEqual(parsed["vat_total"], 18)
		self.assertEqual(str(parsed["issue_date"]), "2026-06-09")
		self.assertEqual(get_time(parsed["issue_time"]), get_time("10:38:41"))

	def test_parse_sfs_amount_dot_decimal_only(self):
		self.assertEqual(parse_sfs_amount("586.81"), 586.81)
		self.assertEqual(parse_sfs_amount("186.763"), 186.763)
		self.assertEqual(parse_sfs_amount("8.62480"), 8.6248)
		self.assertEqual(parse_sfs_amount("9781"), 9781.0)
		self.assertEqual(parse_sfs_amount("-10.5"), -10.5)
		self.assertEqual(parse_sfs_amount(""), 0.0)
		# Comma is not allowed; do not strip it into 9781.
		self.assertEqual(parse_sfs_amount("97,81"), 0.0)

	def test_parse_sfs_header_vat_without_decimal_uses_line_sum(self):
		"""Header TotalTVA may drop the decimal (9781). Totals follow the line amounts."""
		xml = SAMPLE_XML.replace("<Total>118.00</Total>", "<Total>586.81</Total>").replace(
			"<TotalTVA>18.00</TotalTVA>", "<TotalTVA>9781</TotalTVA>"
		).replace(
			'TotalPriceWithoutTVA="100" TVA="18" TotalTVA="18" TotalPrice="118"',
			'TotalPriceWithoutTVA="489.00" TVA="20" TotalTVA="97.81" TotalPrice="586.81"',
		)
		parsed = parse_invoice_xml(xml)
		self.assertEqual(parsed["total"], 586.81)
		self.assertEqual(parsed["vat_total"], 97.81)
		self.assertAlmostEqual(parsed["net_total"], 489.0)

	def test_parse_issued_date_with_fractional_seconds(self):
		xml = SAMPLE_XML.replace(
			"<IssuedDate>2026-06-09T10:38:41</IssuedDate>",
			"<IssuedDate>2026-06-26T16:12:59.65</IssuedDate>",
		).replace(
			"<DeliveryDate>2026-06-09T10:38:01</DeliveryDate>",
			"<DeliveryDate>2026-06-26T16:06:15.001Z</DeliveryDate>",
		)
		parsed = parse_invoice_xml(xml)
		self.assertEqual(str(parsed["issue_date"]), "2026-06-26")
		self.assertEqual(get_time(parsed["issue_time"]), get_time("16:12:59"))
		self.assertEqual(str(parsed["delivery_date"]), "2026-06-26")

	def test_parse_unescapes_html_entities_in_bank_name(self):
		xml = SAMPLE_XML.replace(
			'BranchTitle="Bank"',
			'BranchTitle="BC&amp;apos;Moldindconbank&amp;apos;S.A. suc Durlesti"',
		)
		parsed = parse_invoice_xml(xml)
		self.assertEqual(
			parsed["supplier"]["bank_name"],
			"BC'Moldindconbank'S.A. suc Durlesti",
		)

	def test_taxpayer_type_mapping(self):
		self.assertEqual(taxpayer_type_from_sfs("1"), "Company")
		self.assertEqual(taxpayer_type_from_sfs("0"), "Company")
		self.assertEqual(taxpayer_type_from_sfs(0), "Company")
		self.assertEqual(taxpayer_type_to_sfs("Company"), "1")
		self.assertEqual(taxpayer_type_from_sfs(2), "Individual")
		self.assertEqual(taxpayer_type_from_sfs("3"), "Non-Resident")
		self.assertEqual(taxpayer_type_from_sfs("Company"), "Company")
		self.assertEqual(taxpayer_type_from_sfs(""), "")
		self.assertEqual(taxpayer_type_from_sfs(None), "")
		self.assertEqual(taxpayer_type_to_sfs("Company"), "1")
		self.assertEqual(taxpayer_type_to_sfs("Individual"), "2")
		self.assertEqual(taxpayer_type_to_sfs("Non-Resident"), "3")
		self.assertEqual(taxpayer_type_to_sfs("1"), "1")
		self.assertEqual(taxpayer_type_to_sfs(""), "")

	def test_pef_currency_helpers(self):
		payload = remap_xml_item_money({"rate": 10, "amount": 100, "supplier_item_code": "A"})
		self.assertEqual(payload["ef_rate"], 10)
		self.assertEqual(payload["ef_amount"], 100)
		self.assertNotIn("rate", payload)
		self.assertEqual(payload["supplier_item_code"], "A")

		class _Row:
			pass

		class _Doc:
			pass

		doc = _Doc()
		doc.currency = "USD"
		doc.ef_currency = "MDL"
		doc.ef_conversion_rate = 2
		doc.ef_total = 118
		doc.ef_vat_total = 18
		doc.ef_net_total = 100
		row = _Row()
		row.ef_rate = 50
		row.ef_rate_with_vat = 59
		row.ef_amount = 118
		row.ef_net_amount = 100
		row.ef_vat_amount = 18
		doc.items = [row]
		apply_document_amounts_from_ef(doc)
		self.assertEqual(flt(doc.total), 59)
		self.assertEqual(flt(row.amount), 59)
		self.assertEqual(flt(row.net_amount), 50)
		self.assertTrue(default_document_currency())

	def test_unescape_sfs_text_decodes_stored_entities(self):
		self.assertEqual(
			unescape_sfs_text("BC&apos;Moldindconbank&apos;S.A. suc Durlesti"),
			"BC'Moldindconbank'S.A. suc Durlesti",
		)
		self.assertEqual(
			unescape_sfs_text("BC'Moldindconbank'S.A. suc Durlesti"),
			"BC'Moldindconbank'S.A. suc Durlesti",
		)

	def test_normalize_supplier_title(self):
		self.assertEqual(normalize_supplier_title('S.R.L. "PRIM-LOGIST"'), "PRIM-LOGIST SRL")
		self.assertEqual(normalize_supplier_title("PRIM-LOGIST S.R.L."), "PRIM-LOGIST SRL")
		self.assertEqual(normalize_supplier_title("„Hotel Life” s.r.l"), "HOTEL LIFE SRL")
		self.assertEqual(normalize_supplier_title("  already   srl  "), "ALREADY SRL")
		self.assertEqual(normalize_supplier_title("SRL PRIM-LOGIST"), "PRIM-LOGIST SRL")
		self.assertEqual(normalize_supplier_title('S.A. "MOLDOVA-AGRO"'), "MOLDOVA-AGRO SA")
		self.assertEqual(normalize_supplier_title("MOLDOVA-AGRO S.A."), "MOLDOVA-AGRO SA")
		self.assertEqual(normalize_supplier_title("SA MOLDOVA-AGRO"), "MOLDOVA-AGRO SA")
		self.assertEqual(normalize_supplier_title('S.C. "PRIM-LOGIST" S.R.L.'), "PRIM-LOGIST SRL")
		self.assertEqual(normalize_supplier_title("SC PRIM-LOGIST SRL"), "PRIM-LOGIST SRL")
		self.assertEqual(
			normalize_supplier_title("I.C.S METRO CASH & CARRY MOLDOVA S.R.L."),
			"METRO CASH & CARRY MOLDOVA SRL",
		)
		self.assertEqual(
			normalize_supplier_title("I.C.S. METRO CASH & CARRY MOLDOVA SRL"),
			"METRO CASH & CARRY MOLDOVA SRL",
		)
		self.assertEqual(
			normalize_supplier_title("ICS METRO CASH & CARRY MOLDOVA SRL"),
			"METRO CASH & CARRY MOLDOVA SRL",
		)
		self.assertEqual(normalize_supplier_title("SCANIA MOLDOVA"), "SCANIA MOLDOVA")
		self.assertEqual(normalize_supplier_title(""), "")

	def test_new_supplier_defaults_title_and_idno(self):
		field = frappe.db.get_single_value("eFactura Settings", "supplier_idno_field")
		if not field or not frappe.get_meta("Supplier").has_field(field):
			self.skipTest("Supplier IDNO field is not configured")
		defaults = new_supplier_defaults('S.R.L. "PRIM-LOGIST"', "1015608001255")
		self.assertEqual(defaults.get("supplier_name"), "PRIM-LOGIST SRL")
		self.assertEqual(defaults.get(field), "1015608001255")
		if frappe.get_meta("Supplier").has_field("territory"):
			territory = frappe.db.get_single_value("eFactura Settings", "fiscal_territory")
			if territory and frappe.db.exists("Territory", territory):
				self.assertEqual(defaults.get("territory"), territory)


class TestEFacturaBuyerUOM(FrappeTestCase):
	def tearDown(self):
		clear_uom_alias_cache()

	def test_resolve_uom_by_print_name_and_translation(self):
		uom = frappe.db.get_value("UOM", {"name": "Nos"}, "name") or frappe.db.get_value("UOM", {}, "name")
		if not uom:
			self.skipTest("No UOM")

		frappe.db.set_value("UOM", uom, "print_name", "buc-test-alias")
		clear_uom_alias_cache()
		self.assertEqual(resolve_uom("buc-test-alias"), uom)

		if not frappe.db.exists("Translation", {"language": "ro", "source_text": uom}):
			frappe.get_doc(
				{
					"doctype": "Translation",
					"language": "ro",
					"source_text": uom,
					"translated_text": "bucată-test",
				}
			).insert(ignore_permissions=True)
		else:
			frappe.db.set_value(
				"Translation",
				{"language": "ro", "source_text": uom},
				"translated_text",
				"bucată-test",
			)
		clear_uom_alias_cache()
		self.assertEqual(resolve_uom("bucată-test"), uom)

	def test_resolve_item_direct_match(self):
		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "item_name"], as_dict=True)
		if not item:
			self.skipTest("No Item")
		# code only (no name to verify) — accepted
		self.assertEqual(resolve_item_code(None, item.name), item.name)
		# code + matching name — accepted
		if item.item_name:
			self.assertEqual(resolve_item_code(None, item.name, item.item_name), item.name)
			# code hit with wrong name — discarded, then name search may still find it
			self.assertEqual(
				resolve_item_code(None, item.name, "___other product title___"),
				None,
			)
		self.assertIsNone(resolve_item_code(None, "___no_such_item_code___"))

	def test_resolve_item_by_name_when_code_misses(self):
		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "item_name"], as_dict=True)
		if not item or not item.item_name:
			self.skipTest("No Item with item_name")
		# random supplier code should not match; stable name should
		self.assertEqual(
			resolve_item_code(None, "RND-CODE-999", item.item_name),
			item.name,
		)

	def test_resolve_item_by_percent_wildcard_in_supplier_map(self):
		from erpnext_moldova_efactura.utils.item_map import _like_match, upsert_item_map

		self.assertTrue(_like_match("EF-WILDCARD-MILK 1L", "EF-WILDCARD-MILK%"))
		self.assertFalse(_like_match("EF-WILDCARD-BUTTER", "EF-WILDCARD-MILK%"))

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		pattern = "EF-WILDCARD-MILK%"
		exact = "EF-WILDCARD-MILK 1L"
		other = "EF-WILDCARD-BUTTER"
		frappe.db.delete("eFactura Supplier Item Map", {"supplier": sup, "supplier_item_name": pattern})
		frappe.db.delete("eFactura Supplier Item Map", {"supplier": sup, "supplier_item_name": exact})
		upsert_item_map(sup, None, pattern, item.name, item.stock_uom)

		self.assertEqual(resolve_item_code(sup, None, "EF-WILDCARD-MILK 1L"), item.name)
		self.assertEqual(resolve_item_code(sup, "RND", "EF-WILDCARD-MILK 2% fat"), item.name)
		self.assertIsNone(resolve_item_code(sup, None, other))

		self.assertIsNone(upsert_item_map(sup, None, exact, item.name, item.stock_uom))
		self.assertFalse(
			frappe.db.exists(
				"eFactura Supplier Item Map",
				{"supplier": sup, "supplier_item_name": exact},
			)
		)
		self.assertEqual(resolve_item_code(sup, None, exact), item.name)

	def test_compute_stock_qty_from_item_uom_conversion(self):
		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		if not item:
			self.skipTest("No Item")

		# same UOM → 1:1
		same = compute_buyer_item_qtys(item.name, item.stock_uom, 2, item.stock_uom)
		self.assertEqual(same["stock_uom"], item.stock_uom)
		self.assertEqual(same["stock_qty"], 2)
		self.assertEqual(same["qty"], 2)

		# optional non-stock UOM on item
		extra = frappe.db.get_value(
			"UOM Conversion Detail",
			{"parent": item.name, "uom": ["!=", item.stock_uom]},
			["uom", "conversion_factor"],
			as_dict=True,
		)
		if not extra:
			self.skipTest("No extra UOM conversion on item")

		out = compute_buyer_item_qtys(item.name, extra.uom, 2, item.stock_uom)
		self.assertEqual(out["stock_qty"], 2 * float(extra.conversion_factor))
		self.assertEqual(out["qty"], out["stock_qty"])  # PI uom = stock

	def test_compute_uses_stored_conversion_factors(self):
		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		if not item:
			self.skipTest("No Item")

		out = compute_buyer_item_qtys(
			item.name,
			item.stock_uom,
			2,
			item.stock_uom,
			conversion_factor=2,
			ef_conversion_factor=4,
		)
		self.assertEqual(out["stock_qty"], 8)
		self.assertEqual(out["qty"], 4)

	def test_apply_qty_defaults_keeps_stored_factors(self):
		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		if not item:
			self.skipTest("No Item")

		row = frappe._dict(
			item_code=item.name,
			supplier_uom=item.stock_uom,
			ef_uom=item.stock_uom,
			uom=item.stock_uom,
			ef_qty=2,
			conversion_factor=2,
			ef_conversion_factor=4,
			stock_uom=None,
			stock_qty=None,
			qty=None,
		)
		apply_qty_defaults(row)
		self.assertEqual(flt(row.conversion_factor), 2)
		self.assertEqual(flt(row.ef_conversion_factor), 4)
		self.assertEqual(flt(row.stock_qty), 8)
		self.assertEqual(flt(row.qty), 4)

	def test_apply_qty_defaults_captures_when_factors_empty(self):
		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		if not item:
			self.skipTest("No Item")

		extra = frappe.db.get_value(
			"UOM Conversion Detail",
			{"parent": item.name, "uom": ["!=", item.stock_uom]},
			["uom", "conversion_factor"],
			as_dict=True,
		)
		if not extra:
			self.skipTest("No extra UOM conversion on item")

		row = frappe._dict(
			item_code=item.name,
			supplier_uom=extra.uom,
			ef_uom=extra.uom,
			uom=item.stock_uom,
			ef_qty=2,
			conversion_factor=0,
			ef_conversion_factor=0,
			stock_uom=None,
			stock_qty=None,
			qty=None,
		)
		apply_qty_defaults(row)
		self.assertEqual(flt(row.ef_conversion_factor), float(extra.conversion_factor))
		self.assertEqual(flt(row.conversion_factor), 1)
		self.assertEqual(flt(row.stock_qty), 2 * float(extra.conversion_factor))
		self.assertEqual(flt(row.qty), flt(row.stock_qty))

	def test_apply_qty_defaults_force_recaptures_from_item(self):
		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		if not item:
			self.skipTest("No Item")

		row = frappe._dict(
			item_code=item.name,
			supplier_uom=item.stock_uom,
			ef_uom=item.stock_uom,
			uom=item.stock_uom,
			ef_qty=2,
			conversion_factor=99,
			ef_conversion_factor=99,
			stock_uom=None,
			stock_qty=None,
			qty=None,
		)
		apply_qty_defaults(row, force=True)
		self.assertEqual(flt(row.conversion_factor), 1)
		self.assertEqual(flt(row.ef_conversion_factor), 1)
		self.assertEqual(flt(row.stock_qty), 2)
		self.assertEqual(flt(row.qty), 2)


class TestEFacturaBuyerDoc(FrappeTestCase):
	SAMPLE_SUPPLIER_IDNO = "1015608001255"

	def setUp(self):
		super().setUp()
		self.company = frappe.db.get_single_value("Global Defaults", "default_company") or frappe.db.get_value(
			"Company", {}, "name"
		)
		if not self.company:
			self.skipTest("No company")
		self._align_default_supplier_idno()

	def tearDown(self):
		self._restore_default_supplier_idno()
		super().tearDown()

	def _align_default_supplier_idno(self, idno: str | None = None):
		self._idno_field = frappe.db.get_single_value("eFactura Settings", "supplier_idno_field")
		self._idno_supplier = frappe.db.get_value("Supplier", {}, "name")
		self._idno_prev = None
		if not self._idno_field or not self._idno_supplier:
			return
		if not frappe.get_meta("Supplier").has_field(self._idno_field):
			self._idno_field = None
			return
		self._idno_prev = frappe.db.get_value("Supplier", self._idno_supplier, self._idno_field)
		target = idno or self.SAMPLE_SUPPLIER_IDNO
		if normalize_idno(self._idno_prev) != normalize_idno(target):
			frappe.db.set_value(
				"Supplier", self._idno_supplier, self._idno_field, target, update_modified=False
			)

	def _restore_default_supplier_idno(self):
		field = getattr(self, "_idno_field", None)
		supplier = getattr(self, "_idno_supplier", None)
		if not field or not supplier:
			return
		frappe.db.set_value("Supplier", supplier, field, self._idno_prev, update_modified=False)

	def test_supplier_idno_must_match_factura(self):
		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")
		if not self._idno_field:
			self.skipTest("Supplier IDNO field is not configured")

		self._delete_buyer("EBJ", "000066612")
		frappe.db.set_value("Supplier", sup, self._idno_field, "9999999999999", update_modified=False)
		xml = SAMPLE_XML.replace("000066606", "000066612")
		doc = frappe.get_doc(
			{
				"doctype": "Purchase eFactura",
				"naming_series": "ACC-PEF-.YYYY.-",
				"company": self.company,
				"ef_series": "EBJ",
				"ef_number": "000066612",
				"ef_status": 8,
				"supplier_party_type": "Supplier",
				"supplier_party": sup,
			}
		)
		doc.fill_from_xml(xml)
		doc.supplier = sup
		doc.items[0].item_code = item.name
		doc.items[0].ef_uom = item.stock_uom
		doc.items[0].uom = item.stock_uom
		with self.assertRaises(frappe.ValidationError) as ctx:
			doc.insert()
		self.assertIn("IDNO", str(ctx.exception))

		frappe.db.set_value(
			"Supplier", sup, self._idno_field, self.SAMPLE_SUPPLIER_IDNO, update_modified=False
		)
		doc.insert()
		self.assertEqual(doc.supplier, sup)

	def test_make_purchase_invoice_uses_vat_inclusive_rate(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			make_purchase_invoice,
		)

		name = frappe.db.exists(
			"Purchase eFactura",
			{"company": self.company, "ef_series": "EBJ", "ef_number": "000066606"},
		)
		if name:
			doc = frappe.get_doc("Purchase eFactura", name)
			if doc.docstatus == 1:
				doc.cancel()
			frappe.delete_doc("Purchase eFactura", name, force=1)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		prev = frappe.db.get_single_value("eFactura Settings", "vat_included_in_rate")
		try:
			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", 1)
			doc = frappe.get_doc(
				{
					"doctype": "Purchase eFactura",
					"naming_series": "ACC-PEF-.YYYY.-",
					"company": self.company,
					"ef_series": "EBJ",
					"ef_number": "000066606",
					"ef_status": 8,
					"supplier_party_type": "Supplier",
					"supplier_party": sup,
				}
			)
			doc.fill_from_xml(SAMPLE_XML)
			doc.items[0].item_code = item.name
			doc.items[0].ef_uom = item.stock_uom
			doc.items[0].uom = item.stock_uom
			doc.insert()

			pi = make_purchase_invoice(doc.name)
			# SAMPLE_XML: rate=50, rate_with_vat=59 (118/2), qty=2
			self.assertAlmostEqual(flt(pi.items[0].rate), 59.0, places=2)

			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", 0)
			pi_net = make_purchase_invoice(doc.name)
			self.assertAlmostEqual(flt(pi_net.items[0].rate), 50.0, places=2)
		finally:
			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", prev)

	def test_make_purchase_invoice_uses_xml_line_amount(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			make_purchase_invoice,
		)

		name = frappe.db.exists(
			"Purchase eFactura",
			{"company": self.company, "ef_series": "EBJ", "ef_number": "000066610"},
		)
		if name:
			doc = frappe.get_doc("Purchase eFactura", name)
			if doc.docstatus == 1:
				doc.cancel()
			frappe.delete_doc("Purchase eFactura", name, force=1)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		from frappe.model.meta import get_field_precision

		rate_prec = cint(get_field_precision(frappe.get_meta("Purchase Invoice Item").get_field("rate")))
		if rate_prec < 5:
			self.skipTest("Purchase Invoice Item.rate precision is below 5; set it in Customize Form")

		prev = frappe.db.get_single_value("eFactura Settings", "vat_included_in_rate")
		try:
			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", 0)
			xml = (
				SAMPLE_XML.replace("000066606", "000066610")
				.replace('Quantity="2"', 'Quantity="186.763"')
				.replace('UnitPriceWithoutTVA="50"', 'UnitPriceWithoutTVA="26.08"')
				.replace('TotalPriceWithoutTVA="100"', 'TotalPriceWithoutTVA="4870.23"')
				.replace('TotalTVA="18"', 'TotalTVA="974.05"')
				.replace('TVA="18"', 'TVA="20"')
				.replace('TotalPrice="118"', 'TotalPrice="5844.28"')
				.replace("<Total>118.00</Total>", "<Total>5844.28</Total>")
				.replace("<TotalTVA>18.00</TotalTVA>", "<TotalTVA>974.05</TotalTVA>")
			)
			doc = frappe.get_doc(
				{
					"doctype": "Purchase eFactura",
					"naming_series": "ACC-PEF-.YYYY.-",
					"company": self.company,
					"ef_series": "EBJ",
					"ef_number": "000066610",
					"ef_status": 8,
					"supplier_party_type": "Supplier",
					"supplier_party": sup,
				}
			)
			doc.fill_from_xml(xml)
			doc.items[0].item_code = item.name
			doc.items[0].ef_uom = item.stock_uom
			doc.items[0].uom = item.stock_uom
			doc.insert()

			self.assertAlmostEqual(flt(doc.items[0].net_amount), 4870.23, places=2)
			self.assertAlmostEqual(flt(doc.items[0].rate), 26.08, places=2)

			pi = make_purchase_invoice(doc.name)
			self.assertTrue(pi.get_onload("load_after_mapping"))
			if pi.meta.has_field("purchase_efactura"):
				self.assertEqual(pi.purchase_efactura, doc.name)
			self.assertTrue(pi.as_dict().get("__onload", {}).get("load_after_mapping"))
			self.assertEqual(pi.price_list_currency, pi.currency)
			self.assertEqual(flt(pi.conversion_rate), 1)
			self.assertEqual(flt(pi.plc_conversion_rate), 1)
			self.assertAlmostEqual(flt(pi.items[0].amount), 4870.23, places=2)
			self.assertAlmostEqual(flt(pi.items[0].qty * pi.items[0].rate, 2), 4870.23, places=2)
			self.assertNotAlmostEqual(flt(pi.items[0].rate), 26.08, places=4)
		finally:
			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", prev)

	def test_make_purchase_invoice_applies_company_tax_template(self):
		from erpnext.controllers.accounts_controller import get_taxes_and_charges

		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			make_purchase_invoice,
		)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		tmpl = frappe.db.get_value(
			"Purchase Taxes and Charges Template", {"company": self.company}, "name"
		)
		if not item or not sup or not tmpl:
			self.skipTest("Need Item, Supplier, and Purchase Taxes and Charges Template")

		tax_rows = get_taxes_and_charges("Purchase Taxes and Charges Template", tmpl) or []
		vat_account = tax_rows[0].get("account_head") if tax_rows else None

		name = frappe.db.exists(
			"Purchase eFactura",
			{"company": self.company, "ef_series": "EBJ", "ef_number": "000066607"},
		)
		if name:
			doc = frappe.get_doc("Purchase eFactura", name)
			if doc.docstatus == 1:
				doc.cancel()
			frappe.delete_doc("Purchase eFactura", name, force=1)

		prev_itemwise = frappe.db.get_single_value("Accounts Settings", "add_taxes_from_item_tax_template")
		prev_incl = frappe.db.get_single_value("eFactura Settings", "vat_included_in_rate")
		settings = frappe.get_single("eFactura Settings")
		prev_company_settings = [r.as_dict() for r in (settings.company_settings or [])]
		try:
			settings.set("company_settings", [])
			settings.append(
				"company_settings",
				{
					"company": self.company,
					"taxes_and_charges": tmpl,
					"buying_vat_account": vat_account,
				},
			)
			settings.flags.ignore_permissions = True
			settings.save()
			frappe.db.set_single_value("Accounts Settings", "add_taxes_from_item_tax_template", 0)
			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", 0)

			xml = SAMPLE_XML.replace("000066606", "000066607")
			doc = frappe.get_doc(
				{
					"doctype": "Purchase eFactura",
					"naming_series": "ACC-PEF-.YYYY.-",
					"company": self.company,
					"ef_series": "EBJ",
					"ef_number": "000066607",
					"ef_status": 8,
					"supplier_party_type": "Supplier",
					"supplier_party": sup,
				}
			)
			doc.fill_from_xml(xml)
			doc.items[0].item_code = item.name
			doc.items[0].ef_uom = item.stock_uom
			doc.items[0].uom = item.stock_uom
			doc.insert()

			pi = make_purchase_invoice(doc.name)
			self.assertEqual(pi.taxes_and_charges, tmpl)
			self.assertTrue(pi.taxes)
			if vat_account:
				vat_rows = [t for t in pi.taxes if t.account_head == vat_account]
				self.assertTrue(vat_rows)
				self.assertEqual(int(vat_rows[0].included_in_print_rate or 0), 0)

			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", 1)
			pi_inc = make_purchase_invoice(doc.name)
			if vat_account:
				vat_rows = [t for t in (pi_inc.taxes or []) if t.account_head == vat_account]
				self.assertTrue(vat_rows)
				self.assertEqual(int(vat_rows[0].included_in_print_rate or 0), 1)
		finally:
			settings = frappe.get_single("eFactura Settings")
			settings.set("company_settings", [])
			for row in prev_company_settings:
				settings.append("company_settings", row)
			settings.flags.ignore_permissions = True
			settings.save()
			frappe.db.set_single_value("Accounts Settings", "add_taxes_from_item_tax_template", prev_itemwise)
			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", prev_incl)

	def test_make_purchase_invoice_adds_actual_vat_when_no_template(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			make_purchase_invoice,
		)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		account = frappe.db.get_value(
			"Account",
			{"company": self.company, "is_group": 0, "account_type": "Tax"},
			"name",
		) or frappe.db.get_value("Account", {"company": self.company, "is_group": 0}, "name")
		if not item or not sup or not account:
			self.skipTest("Need Item, Supplier, and Account")

		name = frappe.db.exists(
			"Purchase eFactura",
			{"company": self.company, "ef_series": "EBJ", "ef_number": "000066608"},
		)
		if name:
			doc = frappe.get_doc("Purchase eFactura", name)
			if doc.docstatus == 1:
				doc.cancel()
			frappe.delete_doc("Purchase eFactura", name, force=1)

		prev_itemwise = frappe.db.get_single_value("Accounts Settings", "add_taxes_from_item_tax_template")
		prev_incl = frappe.db.get_single_value("eFactura Settings", "vat_included_in_rate")
		settings = frappe.get_single("eFactura Settings")
		prev_company_settings = [r.as_dict() for r in (settings.company_settings or [])]
		try:
			settings.set("company_settings", [])
			settings.append(
				"company_settings",
				{"company": self.company, "buying_vat_account": account},
			)
			settings.flags.ignore_permissions = True
			settings.save()
			frappe.db.set_single_value("Accounts Settings", "add_taxes_from_item_tax_template", 0)
			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", 0)

			xml = SAMPLE_XML.replace("000066606", "000066608")
			doc = frappe.get_doc(
				{
					"doctype": "Purchase eFactura",
					"naming_series": "ACC-PEF-.YYYY.-",
					"company": self.company,
					"ef_series": "EBJ",
					"ef_number": "000066608",
					"ef_status": 8,
					"supplier_party_type": "Supplier",
					"supplier_party": sup,
				}
			)
			doc.fill_from_xml(xml)
			doc.items[0].item_code = item.name
			doc.items[0].ef_uom = item.stock_uom
			doc.items[0].uom = item.stock_uom
			doc.insert()

			pi = make_purchase_invoice(doc.name)
			vat_rows = [t for t in (pi.taxes or []) if t.account_head == account]
			self.assertTrue(vat_rows)
			self.assertEqual(vat_rows[0].charge_type, "Actual")
			self.assertAlmostEqual(flt(vat_rows[0].tax_amount), 18.0, places=2)
			self.assertEqual(int(vat_rows[0].included_in_print_rate or 0), 0)

			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", 1)
			pi_inc = make_purchase_invoice(doc.name)
			vat_rows = [t for t in (pi_inc.taxes or []) if t.account_head == account]
			self.assertTrue(vat_rows)
			self.assertEqual(int(vat_rows[0].included_in_print_rate or 0), 1)
			self.assertNotEqual(vat_rows[0].charge_type, "Actual")
			self.assertAlmostEqual(flt(pi_inc.items[0].rate), 59.0, places=2)
			self.assertAlmostEqual(flt(vat_rows[0].tax_amount), 18.0, places=2)
		finally:
			settings = frappe.get_single("eFactura Settings")
			settings.set("company_settings", [])
			for row in prev_company_settings:
				settings.append("company_settings", row)
			settings.flags.ignore_permissions = True
			settings.save()
			frappe.db.set_single_value("Accounts Settings", "add_taxes_from_item_tax_template", prev_itemwise)
			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", prev_incl)

	def test_make_purchase_invoice_copies_posting_from_factura(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			make_purchase_invoice,
			make_purchase_order,
		)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		name = frappe.db.exists(
			"Purchase eFactura",
			{"company": self.company, "ef_series": "EBJ", "ef_number": "000066609"},
		)
		if name:
			doc = frappe.get_doc("Purchase eFactura", name)
			if doc.docstatus == 1:
				doc.cancel()
			frappe.delete_doc("Purchase eFactura", name, force=1)

		prev = frappe.db.get_single_value("eFactura Settings", "copy_date_from_factura")
		try:
			frappe.db.set_single_value("eFactura Settings", "copy_date_from_factura", 1)
			xml = SAMPLE_XML.replace("000066606", "000066609")
			doc = frappe.get_doc(
				{
					"doctype": "Purchase eFactura",
					"naming_series": "ACC-PEF-.YYYY.-",
					"company": self.company,
					"ef_series": "EBJ",
					"ef_number": "000066609",
					"ef_status": 8,
					"supplier_party_type": "Supplier",
					"supplier_party": sup,
				}
			)
			doc.fill_from_xml(xml)
			doc.items[0].item_code = item.name
			doc.items[0].ef_uom = item.stock_uom
			doc.items[0].uom = item.stock_uom
			doc.insert()

			pi = make_purchase_invoice(doc.name)
			self.assertEqual(int(pi.set_posting_time or 0), 1)
			self.assertEqual(getdate(pi.posting_date), getdate("2026-06-09"))
			self.assertEqual(get_time(pi.posting_time), get_time("10:38:41"))

			po = make_purchase_order(doc.name)
			self.assertEqual(getdate(po.transaction_date), getdate("2026-06-09"))
			if po.meta.has_field("purchase_efactura"):
				self.assertEqual(po.purchase_efactura, doc.name)

			frappe.db.set_single_value("eFactura Settings", "copy_date_from_factura", 0)
			pi_off = make_purchase_invoice(doc.name)
			self.assertNotEqual(getdate(pi_off.posting_date), getdate("2026-06-09"))
			po_off = make_purchase_order(doc.name)
			self.assertNotEqual(getdate(po_off.transaction_date), getdate("2026-06-09"))
		finally:
			frappe.db.set_single_value("eFactura Settings", "copy_date_from_factura", prev)

	def test_pi_from_po_applies_factura_defaults(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			apply_factura_defaults_from_po,
			make_purchase_order,
		)
		from erpnext_moldova_efactura.utils.pi_alloc import find_buyer_by_po, find_source_buyer

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")
		if not frappe.get_meta("Purchase Order").has_field("purchase_efactura"):
			self.skipTest("Purchase Order.purchase_efactura missing")

		name = frappe.db.exists(
			"Purchase eFactura",
			{"company": self.company, "ef_series": "EBJ", "ef_number": "000066611"},
		)
		if name:
			doc = frappe.get_doc("Purchase eFactura", name)
			if doc.docstatus == 1:
				doc.cancel()
			frappe.delete_doc("Purchase eFactura", name, force=1)

		prev = frappe.db.get_single_value("eFactura Settings", "copy_date_from_factura")
		try:
			frappe.db.set_single_value("eFactura Settings", "copy_date_from_factura", 1)
			xml = SAMPLE_XML.replace("000066606", "000066611")
			doc = frappe.get_doc(
				{
					"doctype": "Purchase eFactura",
					"naming_series": "ACC-PEF-.YYYY.-",
					"company": self.company,
					"ef_series": "EBJ",
					"ef_number": "000066611",
					"ef_status": 8,
					"supplier_party_type": "Supplier",
					"supplier_party": sup,
				}
			)
			doc.fill_from_xml(xml)
			doc.items[0].item_code = item.name
			doc.items[0].ef_uom = item.stock_uom
			doc.items[0].uom = item.stock_uom
			doc.insert()

			po = make_purchase_order(doc.name)
			self.assertEqual(po.purchase_efactura, doc.name)

			pi = frappe.new_doc("Purchase Invoice")
			pi.company = doc.company
			pi.supplier = doc.supplier
			pi.purchase_efactura = doc.name
			self.assertTrue(apply_factura_defaults_from_po(pi))
			self.assertEqual(int(pi.set_posting_time or 0), 1)
			self.assertEqual(getdate(pi.posting_date), getdate("2026-06-09"))
			self.assertEqual(get_time(pi.posting_time), get_time("10:38:41"))
			self.assertFalse(pi.bill_date)
			self.assertEqual(pi.purchase_efactura, doc.name)
			self.assertTrue(pi.get_onload("load_after_mapping"))

			try:
				po.flags.ignore_mandatory = True
				po.insert()
			except Exception as e:
				self.skipTest(f"Cannot insert Purchase Order: {e}")

			pi_po = frappe.new_doc("Purchase Invoice")
			pi_po.company = doc.company
			pi_po.supplier = doc.supplier
			pi_po.append(
				"items",
				{
					"item_code": item.name,
					"qty": 2,
					"uom": item.stock_uom,
					"rate": 50,
					"purchase_order": po.name,
				},
			)
			self.assertEqual(find_buyer_by_po(pi_po), doc.name)
			self.assertEqual(find_source_buyer(pi_po), doc.name)
			self.assertTrue(apply_factura_defaults_from_po(pi_po, po.name))
			self.assertEqual(getdate(pi_po.posting_date), getdate("2026-06-09"))
			self.assertEqual(pi_po.purchase_efactura, doc.name)
		finally:
			frappe.db.set_single_value("eFactura Settings", "copy_date_from_factura", prev)

	def test_fill_from_xml_and_unique(self):
		name = frappe.db.exists(
			"Purchase eFactura",
			{"company": self.company, "ef_series": "EBJ", "ef_number": "000066606"},
		)
		if name:
			frappe.delete_doc("Purchase eFactura", name, force=1)

		doc = frappe.get_doc(
			{
				"doctype": "Purchase eFactura",
				"naming_series": "ACC-PEF-.YYYY.-",
				"company": self.company,
				"ef_series": "EBJ",
				"ef_number": "000066606",
				"ef_status": 8,
			}
		)
		# Alias that cannot match Settings UOM Map / UOM name / translations,
		# so this does not depend on the site mapping "buc" → Unit.
		xml = SAMPLE_XML.replace('UnitOfMeasure="buc"', 'UnitOfMeasure="xyz-no-such-uom"')
		doc.fill_from_xml(xml)
		doc.insert()
		self.assertEqual(doc.status, "Draft")
		self.assertEqual(doc.ef_status, "Signed by Buyer")
		self.assertEqual(len(doc.items), 1)
		self.assertEqual(doc.ef_supplier_idno, "1015608001255")
		self.assertEqual(flt(doc.ef_total), 118)
		self.assertEqual(flt(doc.total), flt(doc.ef_total) / (flt(doc.ef_conversion_rate) or 1))
		self.assertEqual(flt(doc.items[0].ef_amount), flt(doc.items[0].amount) * (flt(doc.ef_conversion_rate) or 1))
		self.assertEqual(doc.items[0].supplier_uom, "xyz-no-such-uom")
		self.assertFalse(doc.items[0].ef_uom)
		self.assertFalse(doc.items[0].uom)

		dup = frappe.get_doc(
			{
				"doctype": "Purchase eFactura",
				"naming_series": "ACC-PEF-.YYYY.-",
				"company": self.company,
				"ef_series": "EBJ",
				"ef_number": "000066606",
				"ef_status": 8,
			}
		)
		self.assertRaises(frappe.ValidationError, dup.insert)

		# cannot submit until items mapped
		self.assertRaises(frappe.ValidationError, doc.submit)

		item = frappe.db.get_value("Item", {"disabled": 0}, "name")
		if not item:
			self.skipTest("No Item")
		stock_uom = frappe.db.get_value("Item", item, "stock_uom")
		doc.reload()
		doc.items[0].item_code = item
		if not doc.supplier:
			sup = frappe.db.get_value("Supplier", {}, "name")
			if not sup:
				self.skipTest("No Supplier")
			doc.supplier = sup
		doc.save()
		doc.reload()
		self.assertEqual(doc.items[0].supplier_uom, "xyz-no-such-uom")
		self.assertEqual(doc.items[0].ef_uom, stock_uom)
		self.assertEqual(doc.items[0].stock_uom, stock_uom)
		self.assertEqual(doc.items[0].uom, stock_uom)

		with self.assertRaises(frappe.ValidationError) as ctx:
			doc.submit()
		msg = str(ctx.exception)
		self.assertIn("Row 1", msg)
		self.assertIn("<li>", msg)

		doc.reload()
		doc.items[0].purchase_invoice = "PINV-DUMMY"
		doc.items[0].pi_detail = "PINV-DUMMY-1"
		doc.flags.ignore_links = True
		doc.save()
		doc.flags.ignore_links = True
		doc.submit()
		self.assertEqual(doc.docstatus, 1)
		self.assertEqual(doc.ef_status, "Signed by Buyer")

	def _delete_buyer(self, series: str, number: str):
		name = frappe.db.exists(
			"Purchase eFactura",
			{"company": self.company, "ef_series": series, "ef_number": number},
		)
		if not name:
			return
		doc = frappe.get_doc("Purchase eFactura", name)
		if doc.docstatus == 1:
			doc.cancel()
		frappe.delete_doc("Purchase eFactura", name, force=1)

	def test_item_map_persists_when_supplier_set_after_mapping(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			save_item_mappings,
		)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		self._delete_buyer("EBJ", "000066701")
		frappe.db.delete("eFactura Supplier Item Map", {"supplier": sup, "supplier_item_name": "Item A"})

		# Keep party empty through insert: otherwise IDNO auto-resolve fills Supplier.
		if self._idno_field and self._idno_supplier:
			frappe.db.set_value(
				"Supplier", self._idno_supplier, self._idno_field, "0000000000000", update_modified=False
			)

		doc = frappe.get_doc(
			{
				"doctype": "Purchase eFactura",
				"naming_series": "ACC-PEF-.YYYY.-",
				"company": self.company,
				"ef_series": "EBJ",
				"ef_number": "000066701",
				"ef_status": 8,
			}
		)
		doc.fill_from_xml(SAMPLE_XML)
		doc.supplier = None
		doc.insert()
		self.assertFalse(doc.supplier)
		save_item_mappings(doc.name, [{"idx": 1, "item_code": item.name}])
		self.assertFalse(
			frappe.db.exists(
				"eFactura Supplier Item Map",
				{"supplier": sup, "supplier_item_name": "Item A"},
			)
		)

		if self._idno_field and self._idno_supplier:
			frappe.db.set_value(
				"Supplier",
				self._idno_supplier,
				self._idno_field,
				self.SAMPLE_SUPPLIER_IDNO,
				update_modified=False,
			)

		doc.reload()
		doc.supplier = sup
		if not doc.items[0].ef_uom:
			doc.items[0].ef_uom = item.stock_uom
			doc.items[0].uom = item.stock_uom
		doc.save()
		self.assertTrue(
			frappe.db.exists(
				"eFactura Supplier Item Map",
				{"supplier": sup, "supplier_item_name": "Item A", "item_code": item.name},
			)
		)

	def test_item_map_persists_when_mapping_after_supplier(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			save_item_mappings,
		)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		self._delete_buyer("EBJ", "000066702")
		frappe.db.delete("eFactura Supplier Item Map", {"supplier": sup, "supplier_item_name": "Item A"})

		doc = frappe.get_doc(
			{
				"doctype": "Purchase eFactura",
				"naming_series": "ACC-PEF-.YYYY.-",
				"company": self.company,
				"ef_series": "EBJ",
				"ef_number": "000066702",
				"ef_status": 8,
				"supplier_party_type": "Supplier",
				"supplier_party": sup,
			}
		)
		doc.fill_from_xml(SAMPLE_XML)
		doc.supplier = sup
		doc.insert()
		save_item_mappings(doc.name, [{"idx": 1, "item_code": item.name}])
		self.assertTrue(
			frappe.db.exists(
				"eFactura Supplier Item Map",
				{"supplier": sup, "supplier_item_name": "Item A", "item_code": item.name},
			)
		)

	def test_pef_save_skips_exact_map_when_wildcard_covers_name(self):
		from erpnext_moldova_efactura.utils.item_map import upsert_item_map

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		self._delete_buyer("EBJ", "000066704")
		frappe.db.delete("eFactura Supplier Item Map", {"supplier": sup, "supplier_item_name": "Item A"})
		frappe.db.delete("eFactura Supplier Item Map", {"supplier": sup, "supplier_item_name": "Item%"})
		upsert_item_map(sup, None, "Item%", item.name, item.stock_uom)

		doc = frappe.get_doc(
			{
				"doctype": "Purchase eFactura",
				"naming_series": "ACC-PEF-.YYYY.-",
				"company": self.company,
				"ef_series": "EBJ",
				"ef_number": "000066704",
				"ef_status": 8,
				"supplier_party_type": "Supplier",
				"supplier_party": sup,
			}
		)
		doc.fill_from_xml(SAMPLE_XML.replace("000066606", "000066704"))
		doc.supplier = sup
		doc.items[0].item_code = item.name
		doc.items[0].ef_uom = item.stock_uom
		doc.items[0].uom = item.stock_uom
		doc.insert()
		self.assertFalse(
			frappe.db.exists(
				"eFactura Supplier Item Map",
				{"supplier": sup, "supplier_item_name": "Item A"},
			)
		)
		self.assertTrue(
			frappe.db.exists(
				"eFactura Supplier Item Map",
				{"supplier": sup, "supplier_item_name": "Item%", "item_code": item.name},
			)
		)

	def test_pef_save_allows_same_supplier_code_on_different_names(self):
		from erpnext_moldova_efactura.utils.item_map import upsert_item_map

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		self._delete_buyer("EBJ", "000066703")
		for title in ("Item A", "Item B"):
			frappe.db.delete("eFactura Supplier Item Map", {"supplier": sup, "supplier_item_name": title})

		# Previously mapped under different codes; new XML reuses one SFS Code.
		upsert_item_map(sup, "OLD-A", "Item A", item.name, item.stock_uom)
		upsert_item_map(sup, "OLD-B", "Item B", item.name, item.stock_uom)

		xml = SAMPLE_XML.replace("000066606", "000066703").replace(
			"</Merchandises>",
			'<Row Code="A1" Name="Item B" UnitOfMeasure="buc" Quantity="1"'
			' UnitPriceWithoutTVA="50" TotalPriceWithoutTVA="50" TVA="18" TotalTVA="9" TotalPrice="59"/>\n'
			"    </Merchandises>",
		)
		doc = frappe.get_doc(
			{
				"doctype": "Purchase eFactura",
				"naming_series": "ACC-PEF-.YYYY.-",
				"company": self.company,
				"ef_series": "EBJ",
				"ef_number": "000066703",
				"ef_status": 8,
				"supplier_party_type": "Supplier",
				"supplier_party": sup,
			}
		)
		doc.fill_from_xml(xml)
		doc.supplier = sup
		for row in doc.items:
			row.item_code = item.name
			row.ef_uom = item.stock_uom
			row.uom = item.stock_uom
		doc.insert()
		self.assertEqual(len(doc.items), 2)
		self.assertTrue(
			frappe.db.exists(
				"eFactura Supplier Item Map",
				{"supplier": sup, "supplier_item_name": "Item A", "supplier_item_code": "A1"},
			)
		)
		self.assertTrue(
			frappe.db.exists(
				"eFactura Supplier Item Map",
				{"supplier": sup, "supplier_item_name": "Item B", "supplier_item_code": "A1"},
			)
		)

	def _make_buyer(self, number, supplier, item, qty=2, ef_status=8):
		self._delete_buyer("EBJ", number)
		xml = SAMPLE_XML.replace("000066606", number)
		if qty != 2:
			xml = xml.replace('Quantity="2"', f'Quantity="{qty}"')
			net = 50 * qty
			vat = 9 * qty
			total = net + vat
			xml = xml.replace("<Total>118.00</Total>", f"<Total>{total:.2f}</Total>")
			xml = xml.replace("<TotalTVA>18.00</TotalTVA>", f"<TotalTVA>{vat:.2f}</TotalTVA>")
			xml = xml.replace('TotalPriceWithoutTVA="100"', f'TotalPriceWithoutTVA="{net:.2f}"')
			xml = xml.replace('TotalTVA="18"', f'TotalTVA="{vat:.2f}"')
			xml = xml.replace('TotalPrice="118"', f'TotalPrice="{total:.2f}"')
		doc = frappe.get_doc(
			{
				"doctype": "Purchase eFactura",
				"naming_series": "ACC-PEF-.YYYY.-",
				"company": self.company,
				"ef_series": "EBJ",
				"ef_number": number,
				"ef_status": ef_status,
				"supplier_party_type": "Supplier",
				"supplier_party": supplier,
			}
		)
		doc.fill_from_xml(xml)
		doc.items[0].item_code = item.name
		doc.items[0].ef_uom = item.stock_uom
		doc.items[0].uom = item.stock_uom
		doc.insert()
		return doc

	def _non_livrare_xml(self, number: str) -> str:
		return SAMPLE_XML.replace("000066606", number).replace(
			"<DeliveryDate>2026-06-09T10:38:01</DeliveryDate>",
			"<DeliveryDate>2026-06-09T10:38:01</DeliveryDate>\n    <CreationMotiv>5</CreationMotiv>",
		)

	def test_fill_from_xml_stores_creation_motiv(self):
		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")
		self._delete_buyer("EBJ", "000067001")
		doc = frappe.get_doc(
			{
				"doctype": "Purchase eFactura",
				"naming_series": "ACC-PEF-.YYYY.-",
				"company": self.company,
				"ef_series": "EBJ",
				"ef_number": "000067001",
				"ef_status": 8,
				"supplier_party_type": "Supplier",
				"supplier_party": sup,
			}
		)
		doc.fill_from_xml(self._non_livrare_xml("000067001"))
		doc.items[0].item_code = item.name
		doc.items[0].ef_uom = item.stock_uom
		doc.items[0].uom = item.stock_uom
		doc.insert()
		self.assertEqual(doc.type, "Non-Transfer")
		self.assertEqual(cint(doc.is_return), 0)
		self.assertEqual(doc.supplier_party_type, "Supplier")

	def test_fill_from_xml_resolves_supplier_by_idno(self):
		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		if not item or not self._idno_field or not self._idno_supplier:
			self.skipTest("Need Item and Supplier IDNO field")
		self._delete_buyer("EBJ", "000067011")
		doc = frappe.get_doc(
			{
				"doctype": "Purchase eFactura",
				"naming_series": "ACC-PEF-.YYYY.-",
				"company": self.company,
				"ef_series": "EBJ",
				"ef_number": "000067011",
				"ef_status": 8,
				"supplier_party_type": "Customer",
			}
		)
		doc.fill_from_xml(SAMPLE_XML.replace("000066606", "000067011"))
		doc.items[0].item_code = item.name
		doc.items[0].ef_uom = item.stock_uom
		doc.items[0].uom = item.stock_uom
		self.assertEqual(doc.supplier_party_type, "Supplier")
		self.assertEqual(doc.supplier_party, self._idno_supplier)
		doc.insert()
		self.assertEqual(doc.supplier_party_type, "Supplier")
		self.assertEqual(doc.supplier_party, self._idno_supplier)

	def test_supplier_party_not_editable_after_submit(self):
		df = frappe.get_meta("Purchase eFactura").get_field("supplier_party")
		self.assertFalse(cint(df.allow_on_submit))

	def test_restore_pef_supplier_party_from_linked_pi(self):
		from erpnext_moldova_efactura.patches.v2_1.restore_pef_supplier_party import execute

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		pi = self._make_pi(sup, item.name, 1, item.stock_uom)
		names = []
		try:

			def insert_pef(number, **kwargs):
				self._delete_buyer("EBJ", number)
				doc = frappe.get_doc(
					{
						"doctype": "Purchase eFactura",
						"naming_series": "ACC-PEF-.YYYY.-",
						"company": self.company,
						"ef_series": "EBJ",
						"ef_number": number,
						"ef_status": "Signed by Buyer",
						"supplier_party_type": "Supplier",
						"items": [{"item_name": "X", "qty": 1, "rate": 1}],
						**kwargs,
					}
				)
				doc.flags.ignore_validate = True
				doc.flags.ignore_links = True
				doc.insert(ignore_permissions=True, ignore_mandatory=True)
				names.append(doc.name)
				frappe.db.set_value(
					"Purchase eFactura", doc.name, "supplier_party", "", update_modified=False
				)
				return doc.name

			from_item = insert_pef(
				"000068101",
				is_return=0,
				items=[{"item_name": "X", "qty": 1, "rate": 1, "purchase_invoice": pi.name}],
			)
			return_pef = insert_pef(
				"000068102",
				is_return=1,
				supplier_party_type="Customer",
				items=[{"item_name": "X", "qty": 1, "rate": 1, "purchase_invoice": pi.name}],
			)
			from_reverse = insert_pef("000068103", is_return=0)
			if frappe.get_meta("Purchase Invoice").has_field("purchase_efactura"):
				frappe.db.set_value(
					"Purchase Invoice",
					pi.name,
					"purchase_efactura",
					from_reverse,
					update_modified=False,
				)

			execute()
			self.assertEqual(
				frappe.db.get_value("Purchase eFactura", from_item, "supplier_party"), pi.supplier
			)
			self.assertFalse(frappe.db.get_value("Purchase eFactura", return_pef, "supplier_party"))
			self.assertEqual(
				frappe.db.get_value("Purchase eFactura", from_reverse, "supplier_party"),
				pi.supplier,
			)
		finally:
			for name in names:
				frappe.delete_doc("Purchase eFactura", name, force=1, ignore_permissions=True)
			if pi and frappe.get_meta("Purchase Invoice").has_field("purchase_efactura"):
				frappe.db.set_value(
					"Purchase Invoice", pi.name, "purchase_efactura", "", update_modified=False
				)

	def test_non_livrare_blocks_pi_and_requires_pr_on_submit(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			make_purchase_invoice,
			make_purchase_order,
		)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")
		self._delete_buyer("EBJ", "000067002")
		doc = frappe.get_doc(
			{
				"doctype": "Purchase eFactura",
				"naming_series": "ACC-PEF-.YYYY.-",
				"company": self.company,
				"ef_series": "EBJ",
				"ef_number": "000067002",
				"ef_status": 8,
				"supplier_party_type": "Supplier",
				"supplier_party": sup,
			}
		)
		doc.fill_from_xml(self._non_livrare_xml("000067002"))
		doc.items[0].item_code = item.name
		doc.items[0].ef_uom = item.stock_uom
		doc.items[0].uom = item.stock_uom
		doc.insert()
		with self.assertRaises(frappe.ValidationError) as ctx:
			make_purchase_invoice(doc.name)
		self.assertIn("Non-Transfer", str(ctx.exception))
		with self.assertRaises(frappe.ValidationError):
			make_purchase_order(doc.name)
		with self.assertRaises(frappe.ValidationError) as submit_ctx:
			doc.submit()
		self.assertIn("Purchase Receipt", str(submit_ctx.exception))
		doc.reload()
		doc.items[0].purchase_receipt = "PR-DUMMY"
		doc.items[0].pr_detail = "PR-DUMMY-1"
		doc.flags.ignore_links = True
		doc.save()
		doc.flags.ignore_links = True
		doc.submit()
		self.assertEqual(doc.docstatus, 1)

	def test_mark_as_return_sets_customer_and_requires_dn(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			mark_as_return,
		)
		from erpnext_moldova_efactura.utils.party import get_customer_idno_field

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		cust = frappe.db.get_value("Customer", {}, "name")
		if not item or not sup or not cust:
			self.skipTest("Need Item, Supplier, and Customer")
		self._delete_buyer("EBJ", "000067003")
		idno_field = get_customer_idno_field()
		prev_idno = None
		if idno_field:
			prev_idno = frappe.db.get_value("Customer", cust, idno_field)
			frappe.db.set_value("Customer", cust, idno_field, self.SAMPLE_SUPPLIER_IDNO, update_modified=False)
		try:
			doc = frappe.get_doc(
				{
					"doctype": "Purchase eFactura",
					"naming_series": "ACC-PEF-.YYYY.-",
					"company": self.company,
					"ef_series": "EBJ",
					"ef_number": "000067003",
					"ef_status": 8,
					"supplier_party_type": "Supplier",
					"supplier_party": sup,
				}
			)
			doc.fill_from_xml(self._non_livrare_xml("000067003"))
			doc.items[0].item_code = item.name
			doc.items[0].ef_uom = item.stock_uom
			doc.items[0].uom = item.stock_uom
			doc.insert()
			mark_as_return(doc.name)
			doc.reload()
			self.assertEqual(cint(doc.is_return), 1)
			self.assertEqual(doc.supplier_party_type, "Customer")
			if idno_field:
				self.assertEqual(doc.supplier_party, cust)
			with self.assertRaises(frappe.ValidationError) as ctx:
				doc.submit()
			self.assertIn("Delivery Note", str(ctx.exception))
			doc.reload()
			doc.items[0].delivery_note = "DN-DUMMY"
			doc.items[0].dn_detail = "DN-DUMMY-1"
			doc.flags.ignore_links = True
			doc.save()
			doc.flags.ignore_links = True
			doc.submit()
			self.assertEqual(doc.docstatus, 1)
			self.assertEqual(doc.status, "Return")
			self.assertEqual(doc.ef_status, "Signed by Buyer")
		finally:
			if idno_field:
				frappe.db.set_value("Customer", cust, idno_field, prev_idno, update_modified=False)

	def test_mark_as_return_blocked_when_linked(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			mark_as_return,
		)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")
		self._delete_buyer("EBJ", "000067004")
		doc = frappe.get_doc(
			{
				"doctype": "Purchase eFactura",
				"naming_series": "ACC-PEF-.YYYY.-",
				"company": self.company,
				"ef_series": "EBJ",
				"ef_number": "000067004",
				"ef_status": 8,
				"supplier_party_type": "Supplier",
				"supplier_party": sup,
			}
		)
		doc.fill_from_xml(self._non_livrare_xml("000067004"))
		doc.items[0].item_code = item.name
		doc.items[0].ef_uom = item.stock_uom
		doc.items[0].uom = item.stock_uom
		doc.items[0].purchase_receipt = "PR-DUMMY"
		doc.items[0].pr_detail = "PR-DUMMY-1"
		doc.flags.ignore_links = True
		doc.insert()
		with self.assertRaises(frappe.ValidationError):
			mark_as_return(doc.name)

	def test_unmark_as_return_restores_supplier(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			mark_as_return,
			unmark_as_return,
		)
		from erpnext_moldova_efactura.utils.party import get_customer_idno_field

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		cust = frappe.db.get_value("Customer", {}, "name")
		if not item or not sup or not cust or not self._idno_field:
			self.skipTest("Need Item, Supplier, Customer, and Supplier IDNO field")
		self._delete_buyer("EBJ", "000067012")
		idno_field = get_customer_idno_field()
		prev_idno = None
		if idno_field:
			prev_idno = frappe.db.get_value("Customer", cust, idno_field)
			frappe.db.set_value("Customer", cust, idno_field, self.SAMPLE_SUPPLIER_IDNO, update_modified=False)
		try:
			doc = frappe.get_doc(
				{
					"doctype": "Purchase eFactura",
					"naming_series": "ACC-PEF-.YYYY.-",
					"company": self.company,
					"ef_series": "EBJ",
					"ef_number": "000067012",
					"ef_status": 8,
					"supplier_party_type": "Supplier",
					"supplier_party": sup,
				}
			)
			doc.fill_from_xml(self._non_livrare_xml("000067012"))
			doc.items[0].item_code = item.name
			doc.items[0].ef_uom = item.stock_uom
			doc.items[0].uom = item.stock_uom
			doc.insert()
			mark_as_return(doc.name)
			doc.reload()
			self.assertEqual(cint(doc.is_return), 1)
			self.assertEqual(doc.supplier_party_type, "Customer")
			self.assertNotEqual(doc.status, "Return")
			unmark_as_return(doc.name)
			doc.reload()
			self.assertEqual(cint(doc.is_return), 0)
			self.assertEqual(doc.supplier_party_type, "Supplier")
			self.assertEqual(doc.supplier_party, self._idno_supplier)
			with self.assertRaises(frappe.ValidationError):
				unmark_as_return(doc.name)
		finally:
			if idno_field:
				frappe.db.set_value("Customer", cust, idno_field, prev_idno, update_modified=False)

	def test_unmark_as_return_blocked_when_linked(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			mark_as_return,
			unmark_as_return,
		)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")
		self._delete_buyer("EBJ", "000067013")
		doc = frappe.get_doc(
			{
				"doctype": "Purchase eFactura",
				"naming_series": "ACC-PEF-.YYYY.-",
				"company": self.company,
				"ef_series": "EBJ",
				"ef_number": "000067013",
				"ef_status": 8,
				"supplier_party_type": "Supplier",
				"supplier_party": sup,
			}
		)
		doc.fill_from_xml(self._non_livrare_xml("000067013"))
		doc.items[0].item_code = item.name
		doc.items[0].ef_uom = item.stock_uom
		doc.items[0].uom = item.stock_uom
		doc.insert()
		mark_as_return(doc.name)
		doc.reload()
		doc.items[0].delivery_note = "DN-DUMMY"
		doc.items[0].dn_detail = "DN-DUMMY-1"
		doc.flags.ignore_links = True
		doc.save()
		with self.assertRaises(frappe.ValidationError) as ctx:
			unmark_as_return(doc.name)
		self.assertIn("linked", str(ctx.exception).lower())

	def test_fill_from_xml_drops_pi_links_on_duplicate_supplier_items(self):
		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		number = "000066901"
		self._delete_buyer("EBJ", number)
		xml = SAMPLE_XML.replace("000066606", number).replace(
			"""      <Row Code="A1" Name="Item A" UnitOfMeasure="buc" Quantity="2"
           UnitPriceWithoutTVA="50" TotalPriceWithoutTVA="100" TVA="18" TotalTVA="18" TotalPrice="118"/>""",
			"""      <Row Code="A1" Name="Item A" UnitOfMeasure="buc" Quantity="1"
           UnitPriceWithoutTVA="50" TotalPriceWithoutTVA="50" TVA="18" TotalTVA="9" TotalPrice="59"/>
      <Row Code="A1" Name="Item A" UnitOfMeasure="buc" Quantity="1"
           UnitPriceWithoutTVA="50" TotalPriceWithoutTVA="50" TVA="18" TotalTVA="9" TotalPrice="59"/>""",
		)
		doc = frappe.get_doc(
			{
				"doctype": "Purchase eFactura",
				"naming_series": "ACC-PEF-.YYYY.-",
				"company": self.company,
				"ef_series": "EBJ",
				"ef_number": number,
				"ef_status": 8,
				"supplier_party_type": "Supplier",
				"supplier_party": sup,
			}
		)
		doc.fill_from_xml(xml)
		self.assertEqual(len(doc.items), 2)
		for idx, row in enumerate(doc.items, start=1):
			row.item_code = item.name
			row.ef_uom = item.stock_uom
			row.uom = item.stock_uom
			row.purchase_invoice = "PINV-DUMMY"
			row.pi_detail = f"PINV-DUMMY-{idx}"
		doc.flags.ignore_links = True
		doc.insert()

		doc.flags.allow_sfs_item_refresh = True
		doc.fill_from_xml(xml)
		doc.flags.ignore_links = True
		doc.save()
		self.assertEqual(len(doc.items), 2)
		self.assertEqual(doc.items[0].item_code, item.name)
		self.assertEqual(doc.items[1].item_code, item.name)
		self.assertFalse(doc.items[0].purchase_invoice)
		self.assertFalse(doc.items[1].purchase_invoice)
		self.assertFalse(doc.items[0].pi_detail)
		self.assertFalse(doc.items[1].pi_detail)

	def _make_pi(self, supplier, item_code, qty, uom, rate=50, bill_no=None):
		pi = frappe.new_doc("Purchase Invoice")
		pi.company = self.company
		pi.supplier = supplier
		if bill_no:
			pi.bill_no = bill_no
		pi.append(
			"items",
			{
				"item_code": item_code,
				"qty": qty,
				"uom": uom,
				"rate": rate,
			},
		)
		try:
			pi.insert()
		except Exception as e:
			self.skipTest(f"Cannot insert Purchase Invoice: {e}")
		return pi

	def _align_pi_totals(self, pi, buyer):
		frappe.db.set_value(
			"Purchase Invoice",
			pi.name,
			{
				"grand_total": buyer.total,
				"rounded_total": buyer.total,
				"total_taxes_and_charges": buyer.vat_total,
			},
			update_modified=False,
		)
		pi.reload()

	def test_link_invoice_requires_supplier(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			link_purchase_invoice,
		)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		doc = self._make_buyer("000066801", sup, item, qty=2)
		doc.db_set("supplier_party", None)
		doc.reload()
		pi = self._make_pi(sup, item.name, 2, item.stock_uom)
		self.assertRaises(frappe.ValidationError, link_purchase_invoice, doc.name, pi.name)

	def test_link_invoice_one_to_one(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			link_purchase_invoice,
		)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		doc = self._make_buyer("000066802", sup, item, qty=2)
		prev_incl = frappe.db.get_single_value("eFactura Settings", "vat_included_in_rate")
		frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", 0)
		try:
			pi = self._make_pi(sup, item.name, 2, item.stock_uom, rate=50)
			self._align_pi_totals(pi, doc)
			link_purchase_invoice(doc.name, pi.name)
			doc.reload()
			self.assertEqual(doc.items[0].purchase_invoice, pi.name)
			self.assertTrue(doc.items[0].pi_detail)
			self.assertNotIn("Linked to PI", doc.status or "")
		finally:
			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", prev_incl)

	def test_unlink_purchase_invoice_clears_both_sides(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			link_purchase_invoice,
			unlink_purchase_invoice,
		)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		doc = self._make_buyer("000067021", sup, item, qty=2)
		prev_incl = frappe.db.get_single_value("eFactura Settings", "vat_included_in_rate")
		frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", 0)
		try:
			pi = self._make_pi(sup, item.name, 2, item.stock_uom, rate=50)
			self._align_pi_totals(pi, doc)
			link_purchase_invoice(doc.name, pi.name)
			unlink_purchase_invoice(doc.name)
			doc.reload()
			self.assertFalse(doc.items[0].purchase_invoice)
			self.assertFalse(doc.items[0].pi_detail)
			if frappe.get_meta("Purchase Invoice").has_field("purchase_efactura"):
				self.assertFalse(frappe.db.get_value("Purchase Invoice", pi.name, "purchase_efactura"))
		finally:
			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", prev_incl)

	def test_unlink_blocked_after_submit(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			unlink_purchase_invoice,
		)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		doc = self._make_buyer("000067022", sup, item, qty=2)
		doc.items[0].purchase_invoice = "PINV-DUMMY"
		doc.items[0].pi_detail = "PINV-DUMMY-1"
		doc.flags.ignore_links = True
		doc.save()
		doc.flags.ignore_links = True
		doc.submit()
		with self.assertRaises(frappe.ValidationError) as ctx:
			unlink_purchase_invoice(doc.name)
		self.assertIn("before submitting", str(ctx.exception))

	def test_cancel_unlinks_purchase_invoice(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			link_purchase_invoice,
		)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		doc = self._make_buyer("000067024", sup, item, qty=2)
		prev_incl = frappe.db.get_single_value("eFactura Settings", "vat_included_in_rate")
		frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", 0)
		try:
			pi = self._make_pi(sup, item.name, 2, item.stock_uom, rate=50)
			self._align_pi_totals(pi, doc)
			link_purchase_invoice(doc.name, pi.name)
			doc.reload()
			doc.flags.ignore_links = True
			doc.submit()
			doc.cancel()
			doc.reload()
			self.assertFalse(doc.items[0].purchase_invoice)
			self.assertFalse(doc.items[0].pi_detail)
			if frappe.get_meta("Purchase Invoice").has_field("purchase_efactura"):
				self.assertFalse(frappe.db.get_value("Purchase Invoice", pi.name, "purchase_efactura"))
		finally:
			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", prev_incl)

	def test_unlink_purchase_receipt_clears_rows(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			unlink_purchase_receipt,
		)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")
		self._delete_buyer("EBJ", "000067023")
		doc = frappe.get_doc(
			{
				"doctype": "Purchase eFactura",
				"naming_series": "ACC-PEF-.YYYY.-",
				"company": self.company,
				"ef_series": "EBJ",
				"ef_number": "000067023",
				"ef_status": 8,
				"supplier_party_type": "Supplier",
				"supplier_party": sup,
			}
		)
		doc.fill_from_xml(self._non_livrare_xml("000067023"))
		doc.items[0].item_code = item.name
		doc.items[0].ef_uom = item.stock_uom
		doc.items[0].uom = item.stock_uom
		doc.items[0].purchase_receipt = "PR-DUMMY"
		doc.items[0].pr_detail = "PR-DUMMY-1"
		doc.flags.ignore_links = True
		doc.insert()
		unlink_purchase_receipt(doc.name)
		doc.reload()
		self.assertFalse(doc.items[0].purchase_receipt)
		self.assertFalse(doc.items[0].pr_detail)

	def test_unlink_delivery_note_clears_rows(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			mark_as_return,
			unlink_delivery_note,
		)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")
		self._delete_buyer("EBJ", "000067024")
		doc = frappe.get_doc(
			{
				"doctype": "Purchase eFactura",
				"naming_series": "ACC-PEF-.YYYY.-",
				"company": self.company,
				"ef_series": "EBJ",
				"ef_number": "000067024",
				"ef_status": 8,
				"supplier_party_type": "Supplier",
				"supplier_party": sup,
			}
		)
		doc.fill_from_xml(self._non_livrare_xml("000067024"))
		doc.items[0].item_code = item.name
		doc.items[0].ef_uom = item.stock_uom
		doc.items[0].uom = item.stock_uom
		doc.insert()
		mark_as_return(doc.name)
		doc.reload()
		doc.items[0].delivery_note = "DN-DUMMY"
		doc.items[0].dn_detail = "DN-DUMMY-1"
		doc.flags.ignore_links = True
		doc.save()
		unlink_delivery_note(doc.name)
		doc.reload()
		self.assertFalse(doc.items[0].delivery_note)
		self.assertFalse(doc.items[0].dn_detail)
		self.assertEqual(cint(doc.is_return), 1)

	def test_linkable_purchase_invoices_hides_fully_covered(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			link_purchase_invoice,
			linkable_purchase_invoices,
		)
		from erpnext_moldova_efactura.utils.pi_alloc import purchase_invoice_is_fully_covered

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		doc = self._make_buyer("000066806", sup, item, qty=2)
		prev_incl = frappe.db.get_single_value("eFactura Settings", "vat_included_in_rate")
		frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", 0)
		try:
			covered = self._make_pi(sup, item.name, 2, item.stock_uom, rate=50)
			self._align_pi_totals(covered, doc)
			open_pi = self._make_pi(sup, item.name, 2, item.stock_uom, rate=50)
			link_purchase_invoice(doc.name, covered.name)
			self.assertTrue(purchase_invoice_is_fully_covered(covered.name))
			self.assertFalse(purchase_invoice_is_fully_covered(open_pi.name))
			names = [
				row[0]
				for row in linkable_purchase_invoices(
					"Purchase Invoice",
					"",
					"name",
					0,
					50,
					{"company": self.company, "supplier": sup},
				)
			]
			self.assertNotIn(covered.name, names)
			self.assertIn(open_pi.name, names)
		finally:
			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", prev_incl)

	def test_link_invoice_rejects_partial_qty(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			link_purchase_invoice,
		)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		doc = self._make_buyer("000066803", sup, item, qty=10)
		prev_incl = frappe.db.get_single_value("eFactura Settings", "vat_included_in_rate")
		frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", 0)
		try:
			pi1 = self._make_pi(sup, item.name, 6, item.stock_uom, rate=50)
			self.assertRaises(frappe.ValidationError, link_purchase_invoice, doc.name, pi1.name)
			doc.reload()
			self.assertFalse(any(r.purchase_invoice for r in (doc.items or [])))
		finally:
			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", prev_incl)

	def test_link_invoice_rate_mismatch_writes_nothing(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			link_purchase_invoice,
		)

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		doc = self._make_buyer("000066804", sup, item, qty=2)
		prev_incl = frappe.db.get_single_value("eFactura Settings", "vat_included_in_rate")
		frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", 0)
		try:
			pi = self._make_pi(sup, item.name, 2, item.stock_uom, rate=40)
			self.assertRaises(frappe.ValidationError, link_purchase_invoice, doc.name, pi.name)
			doc.reload()
			self.assertFalse(any(r.purchase_invoice for r in (doc.items or [])))
			self.assertNotIn("Linked to PI", doc.status or "")
		finally:
			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", prev_incl)

	def test_pi_fiscal_status_from_buyer(self):
		from erpnext_moldova_efactura.moldova_efactura.doctype.purchase_efactura.purchase_efactura import (
			link_purchase_invoice,
		)
		from erpnext_moldova_efactura.utils.fiscal_status import determine_pi_fiscal_status

		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		doc = self._make_buyer("000066805", sup, item, qty=2, ef_status=7)
		prev_incl = frappe.db.get_single_value("eFactura Settings", "vat_included_in_rate")
		frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", 0)
		try:
			pi = self._make_pi(sup, item.name, 2, item.stock_uom, rate=50)
			self._align_pi_totals(pi, doc)
			link_purchase_invoice(doc.name, pi.name)
			doc.reload()
			doc.submit()
			pi.reload()
			self.assertIsNone(determine_pi_fiscal_status(pi))
			pi.db_set("docstatus", 1)
			pi.reload()
			supplier_type = frappe.db.get_value("Supplier", sup, "supplier_type")
			if supplier_type == "Individual":
				self.assertEqual(determine_pi_fiscal_status(pi), "Not Required")
			else:
				self.assertEqual(determine_pi_fiscal_status(pi), "In Progress")
				self.assertNotIn("(Draft)", determine_pi_fiscal_status(pi) or "")
				from erpnext_moldova_efactura.utils.fiscal_status import sync_pi_fiscal_status

				doc.reload()
				sync_pi_fiscal_status(pi.name, buyer_override=doc)
				pi.reload()
				self.assertEqual(pi.fiscal_status, "In Progress")
				doc.db_set("ef_status", 8)
				self.assertEqual(determine_pi_fiscal_status(pi), "Completed")
				doc.db_set("ef_status", 4)
				self.assertEqual(determine_pi_fiscal_status(pi), "Pending")
				doc.db_set("docstatus", 0)
				self.assertEqual(determine_pi_fiscal_status(pi), "Pending (Draft)")
		finally:
			frappe.db.set_single_value("eFactura Settings", "vat_included_in_rate", prev_incl)

	def test_sfs_status_update_after_submit(self):
		item = frappe.db.get_value("Item", {"disabled": 0}, ["name", "stock_uom"], as_dict=True)
		sup = frappe.db.get_value("Supplier", {}, "name")
		if not item or not sup:
			self.skipTest("Need Item and Supplier")

		doc = self._make_buyer("000066806", sup, item, qty=2, ef_status=3)
		doc.items[0].purchase_invoice = "PINV-DUMMY"
		doc.items[0].pi_detail = "PINV-DUMMY-1"
		doc.flags.ignore_links = True
		doc.save()
		doc.flags.ignore_links = True
		doc.submit()
		self.assertEqual(doc.status, "Submitted")
		self.assertEqual(doc.ef_status, "Accepted")
		doc.persist_sfs_status(8)
		doc.reload()
		self.assertEqual(doc.ef_status, "Signed by Buyer")
		self.assertEqual(doc.status, "Submitted")
		self.assertTrue(doc.last_status_check)

		doc.ef_status = 3
		doc.last_status_check = now_datetime()
		doc.set_status(update=False)
		doc.flags.ignore_links = True
		doc.save()
		doc.reload()
		self.assertEqual(doc.status, "Submitted")
		self.assertEqual(doc.ef_status, "Accepted")



class TestEFacturaBuyerPIMatch(FrappeTestCase):
	def _pair(self, **pi_header):
		from types import SimpleNamespace

		buyer = SimpleNamespace(
			name="EFB-TEST",
			supplier="SUP-1",
			company="CO-1",
			currency="MDL",
			total=118,
			vat_total=18,
			net_total=100,
			purchase_invoice=None,
			items=[
				SimpleNamespace(
					idx=1,
					name="BI-1",
					supplier_item_name="Item A",
					supplier_item_code="A1",
					item_code=None,
					item_name=None,
					ef_qty=2,
					qty=2,
					uom="Nos",
					ef_uom="Nos",
					rate=50,
					rate_with_vat=59,
					net_amount=100,
					amount=118,
					vat_amount=18,
					purchase_invoice=None,
					pi_detail=None,
				)
			],
		)
		pi = SimpleNamespace(
			name="PINV-TEST",
			supplier="SUP-1",
			company="CO-1",
			currency="MDL",
			grand_total=118,
			total_taxes_and_charges=18,
			docstatus=1,
			purchase_efactura=None,
			items=[
				SimpleNamespace(
					idx=1,
					item_code="ITEM-A",
					item_name="Item A",
					qty=2,
					uom="Nos",
					rate=50,
					amount=100,
				)
			],
		)
		for key, value in pi_header.items():
			setattr(pi, key, value)
		return buyer, pi

	def test_match_ok(self):
		from erpnext_moldova_efactura.utils.pi_match import collect_totals_and_line_errors

		buyer, pi = self._pair()
		errors, pairs = collect_totals_and_line_errors(buyer, pi, mprec=2, qprec=3)
		self.assertEqual(errors, [])
		self.assertEqual(len(pairs), 1)
		self.assertEqual(pairs[0][1].item_code, "ITEM-A")

	def test_grand_total_mismatch(self):
		from erpnext_moldova_efactura.utils.pi_match import collect_totals_and_line_errors

		buyer, pi = self._pair(grand_total=200)
		errors, _ = collect_totals_and_line_errors(buyer, pi, mprec=2, qprec=3)
		self.assertTrue(any("Grand Total" in e for e in errors))

	def test_vat_total_mismatch(self):
		from erpnext_moldova_efactura.utils.pi_match import collect_totals_and_line_errors

		buyer, pi = self._pair(total_taxes_and_charges=0)
		errors, _ = collect_totals_and_line_errors(buyer, pi, mprec=2, qprec=3)
		self.assertTrue(any("VAT Total" in e for e in errors))

	def test_qty_mismatch(self):
		from erpnext_moldova_efactura.utils.pi_match import collect_totals_and_line_errors

		buyer, pi = self._pair()
		pi.items[0].qty = 5
		errors, _ = collect_totals_and_line_errors(buyer, pi, mprec=2, qprec=3)
		self.assertTrue(any("quantity" in e.lower() or "no matching" in e.lower() for e in errors))

	def test_rate_mismatch(self):
		from erpnext_moldova_efactura.utils.pi_match import collect_totals_and_line_errors

		buyer, pi = self._pair()
		pi.items[0].rate = 40
		pi.items[0].amount = 80
		errors, _ = collect_totals_and_line_errors(buyer, pi, mprec=2, qprec=3)
		self.assertTrue(any("rate" in e.lower() or "no matching" in e.lower() for e in errors))

	def test_inverted_credit_signs_detector(self):
		from erpnext_moldova_efactura.utils.pef_mode import (
			apply_erpnext_return_signs,
			has_inverted_credit_signs,
		)

		buyer, _ = self._pair()
		self.assertFalse(has_inverted_credit_signs(buyer))
		buyer.total = -118
		buyer.items[0].rate = -50
		buyer.items[0].rate_with_vat = -59
		buyer.items[0].net_amount = -100
		buyer.items[0].amount = -118
		self.assertTrue(has_inverted_credit_signs(buyer))
		buyer.type = "Non-Transfer"
		self.assertFalse(has_inverted_credit_signs(buyer))
		vals = apply_erpnext_return_signs({"qty": 2, "rate": -50, "amount": -100})
		self.assertEqual(vals["qty"], -2)
		self.assertEqual(vals["rate"], 50)
		self.assertEqual(vals["amount"], -100)

	def test_inverted_credit_matches_return_pi(self):
		from erpnext_moldova_efactura.utils.pi_match import collect_totals_and_line_errors

		buyer, pi = self._pair()
		buyer.total = -118
		buyer.vat_total = -18
		buyer.net_total = -100
		buyer.items[0].rate = -50
		buyer.items[0].rate_with_vat = -59
		buyer.items[0].net_amount = -100
		buyer.items[0].amount = -118
		pi.is_return = 1
		pi.grand_total = -118
		pi.total_taxes_and_charges = -18
		pi.items[0].qty = -2
		pi.items[0].rate = 50
		pi.items[0].amount = -100
		errors, pairs = collect_totals_and_line_errors(buyer, pi, mprec=2, qprec=3)
		self.assertEqual(errors, [])
		self.assertEqual(len(pairs), 1)

	def test_inverted_credit_does_not_match_regular_pi(self):
		from erpnext_moldova_efactura.utils.pi_match import collect_totals_and_line_errors

		buyer, pi = self._pair()
		buyer.total = -118
		buyer.vat_total = -18
		buyer.net_total = -100
		buyer.items[0].rate = -50
		buyer.items[0].rate_with_vat = -59
		buyer.items[0].net_amount = -100
		buyer.items[0].amount = -118
		errors, pairs = collect_totals_and_line_errors(buyer, pi, mprec=2, qprec=3)
		self.assertTrue(errors)
		self.assertNotEqual(len(pairs), 1)

	def test_item_count_mismatch(self):
		from erpnext_moldova_efactura.utils.pi_match import collect_totals_and_line_errors

		from types import SimpleNamespace

		buyer, pi = self._pair()
		pi.items.append(
			SimpleNamespace(
				idx=2,
				item_code="ITEM-B",
				item_name="Item B",
				qty=1,
				uom="Nos",
				rate=10,
				amount=10,
			)
		)
		errors, _ = collect_totals_and_line_errors(buyer, pi, mprec=2, qprec=3)
		self.assertTrue(any("not found on e-Factura" in e for e in errors))

	def test_mapped_item_code_mismatch(self):
		from erpnext_moldova_efactura.utils.pi_match import collect_totals_and_line_errors

		buyer, pi = self._pair()
		buyer.items[0].item_code = "OTHER-ITEM"
		errors, _ = collect_totals_and_line_errors(buyer, pi, mprec=2, qprec=3)
		self.assertTrue(errors)

	def test_compose_status_keeps_sfs_label(self):
		self.assertEqual(compose_buyer_status(3, "PINV-001"), "Accepted")

	def test_pending_fiscal_without_buyer(self):
		from erpnext_moldova_efactura.utils.fiscal_status import determine_pi_fiscal_status

		class Dummy:
			def __init__(self, **kw):
				self.__dict__.update(kw)

			def get(self, key, default=None):
				return getattr(self, key, default)

		self.assertIsNone(determine_pi_fiscal_status(Dummy(docstatus=0, purchase_efactura=None)))
		self.assertIsNone(determine_pi_fiscal_status(Dummy(docstatus=2, purchase_efactura=None)))
		self.assertEqual(determine_pi_fiscal_status(Dummy(docstatus=1, purchase_efactura=None)), "Pending")

	def test_classify_pi_fiscal_status(self):
		from erpnext_moldova_efactura.utils.fiscal_status import classify_pi_fiscal_status

		self.assertEqual(
			classify_pi_fiscal_status(
				individual=True, has_factura=True, total=10, signed=10, in_progress=0, precision=3
			),
			"Not Required",
		)
		self.assertEqual(
			classify_pi_fiscal_status(
				individual=False, has_factura=False, total=10, signed=0, in_progress=0, precision=3
			),
			"Pending",
		)
		self.assertEqual(
			classify_pi_fiscal_status(
				individual=False, has_factura=True, total=10, signed=10, in_progress=0, precision=3
			),
			"Completed",
		)
		self.assertEqual(
			classify_pi_fiscal_status(
				individual=False, has_factura=True, total=10, signed=6, in_progress=0, precision=3
			),
			"Partial",
		)
		self.assertEqual(
			classify_pi_fiscal_status(
				individual=False, has_factura=True, total=10, signed=6, in_progress=4, precision=3
			),
			"Partial",
		)
		self.assertEqual(
			classify_pi_fiscal_status(
				individual=False, has_factura=True, total=10, signed=0, in_progress=10, precision=3
			),
			"In Progress",
		)
		self.assertEqual(
			classify_pi_fiscal_status(
				individual=False, has_factura=True, total=10, signed=0, in_progress=6, precision=3
			),
			"Pending",
		)
		self.assertEqual(
			classify_pi_fiscal_status(
				individual=False, has_factura=True, total=10, signed=0, in_progress=0, precision=3
			),
			"Pending",
		)
		# Return PI (−qty) + inverted-credit PEF (+qty): magnitudes must count as covered.
		self.assertEqual(
			classify_pi_fiscal_status(
				individual=False, has_factura=True, total=-2, signed=2, in_progress=0, precision=3
			),
			"Completed",
		)
		self.assertEqual(
			classify_pi_fiscal_status(
				individual=False, has_factura=True, total=-2, signed=0, in_progress=2, precision=3
			),
			"In Progress",
		)
		# Return PI and PEF both with negative qty (Non-Transfer credit).
		self.assertEqual(
			classify_pi_fiscal_status(
				individual=False, has_factura=True, total=-2, signed=-2, in_progress=0, precision=3
			),
			"Completed",
		)

	def test_apply_draft_suffix(self):
		from erpnext_moldova_efactura.utils.fiscal_status import apply_draft_suffix

		self.assertEqual(apply_draft_suffix("Completed", False), "Completed")
		self.assertEqual(apply_draft_suffix("Completed", True), "Completed (Draft)")
		self.assertEqual(apply_draft_suffix("Partial", True), "Partial (Draft)")
		self.assertEqual(apply_draft_suffix("", True), "")

	def test_buyer_override_drops_draft_suffix_on_submit(self):
		from types import SimpleNamespace

		from erpnext_moldova_efactura.utils.fiscal_status import apply_draft_suffix, _buyer_status_fields

		draft = SimpleNamespace(name="PEF-1", ef_status=7, docstatus=1)
		row = _buyer_status_fields("PEF-1", draft)
		self.assertEqual(cint(row.docstatus), 1)
		self.assertEqual(apply_draft_suffix("In Progress", cint(row.docstatus) == 0), "In Progress")

	def test_split_rows_cover_one_factura_line(self):
		from types import SimpleNamespace

		from erpnext_moldova_efactura.utils.pi_match import collect_totals_and_line_errors

		buyer, pi = self._pair()
		buyer.items[0].item_code = "ITEM-A"
		buyer.items[0].qty = 10
		buyer.items[0].ef_qty = 10
		buyer.items[0].net_amount = 500
		buyer.items[0].amount = 590
		buyer.total = 590
		buyer.vat_total = 90
		pi.grand_total = 590
		pi.total_taxes_and_charges = 90
		pi.items = [
			SimpleNamespace(idx=1, item_code="ITEM-A", item_name="Item A", qty=6, uom="Nos", rate=50, amount=300),
			SimpleNamespace(idx=2, item_code="ITEM-A", item_name="Item A", qty=4, uom="Nos", rate=50, amount=200),
		]
		errors, pairs = collect_totals_and_line_errors(buyer, pi, mprec=2, qprec=3)
		self.assertEqual(errors, [])
		self.assertEqual(len(pairs), 2)
		self.assertEqual({p[1].qty for p in pairs}, {6, 4})

	def test_split_amount_within_tolerance_covers_factura_line(self):
		from types import SimpleNamespace

		from erpnext_moldova_efactura.utils.pi_match import collect_totals_and_line_errors

		buyer, pi = self._pair()
		buyer.items[0].item_code = "ITEM-A"
		buyer.items[0].qty = 10
		buyer.items[0].ef_qty = 10
		buyer.items[0].net_amount = 500
		buyer.items[0].amount = 590
		buyer.total = 590
		buyer.vat_total = 90
		pi.grand_total = 590
		pi.total_taxes_and_charges = 90
		pi.items = [
			SimpleNamespace(idx=1, item_code="ITEM-A", item_name="Item A", qty=6, uom="Nos", rate=50, amount=300.01),
			SimpleNamespace(idx=2, item_code="ITEM-A", item_name="Item A", qty=4, uom="Nos", rate=50, amount=199.99),
		]
		errors, pairs = collect_totals_and_line_errors(buyer, pi, mprec=2, qprec=3)
		self.assertEqual(errors, [])
		self.assertEqual(len(pairs), 2)

	def test_split_qty_mismatch(self):
		from types import SimpleNamespace

		from erpnext_moldova_efactura.utils.pi_match import collect_totals_and_line_errors

		buyer, pi = self._pair()
		buyer.items[0].item_code = "ITEM-A"
		buyer.items[0].qty = 10
		buyer.items[0].ef_qty = 10
		buyer.items[0].net_amount = 500
		buyer.items[0].amount = 590
		buyer.total = 590
		buyer.vat_total = 90
		pi.grand_total = 590
		pi.total_taxes_and_charges = 90
		pi.items = [
			SimpleNamespace(idx=1, item_code="ITEM-A", item_name="Item A", qty=6, uom="Nos", rate=50, amount=300),
			SimpleNamespace(idx=2, item_code="ITEM-A", item_name="Item A", qty=3, uom="Nos", rate=50, amount=150),
		]
		errors, _ = collect_totals_and_line_errors(buyer, pi, mprec=2, qprec=3)
		self.assertTrue(errors)

	def test_remaining_match_partial_qty_rejected(self):
		from erpnext_moldova_efactura.utils.pi_alloc import match_pi_to_remaining

		buyer, pi = self._pair()
		buyer.items[0].name = "BI-1"
		buyer.items[0].item_code = "ITEM-A"
		buyer.items[0].qty = 10
		buyer.items[0].ef_qty = 10
		pi.items[0].name = "PII-1"
		pi.items[0].item_code = "ITEM-A"
		pi.items[0].qty = 6
		pi.items[0].amount = 300
		allocs, errors = match_pi_to_remaining(buyer, pi)
		self.assertTrue(errors)
		self.assertEqual(allocs, [])
		self.assertTrue(any("quantity" in e.lower() for e in errors))

	def test_remaining_match_return_negative_qty(self):
		from erpnext_moldova_efactura.utils.pi_alloc import match_pi_to_remaining

		buyer, pi = self._pair()
		buyer.total = -118
		buyer.vat_total = -18
		buyer.net_total = -100
		buyer.items[0].name = "BI-1"
		buyer.items[0].item_code = "ITEM-A"
		buyer.items[0].qty = -2
		buyer.items[0].ef_qty = -2
		buyer.items[0].rate = 50
		buyer.items[0].net_amount = -100
		buyer.items[0].amount = -118
		pi.is_return = 1
		pi.grand_total = -118
		pi.total_taxes_and_charges = -18
		pi.items[0].name = "PII-1"
		pi.items[0].item_code = "ITEM-A"
		pi.items[0].qty = -2
		pi.items[0].rate = 50
		pi.items[0].amount = -100
		allocs, errors = match_pi_to_remaining(buyer, pi)
		self.assertEqual(errors, [])
		self.assertEqual(len(allocs), 1)
		self.assertEqual(allocs[0]["qty"], -2)

	def test_remaining_match_split_qty(self):
		from types import SimpleNamespace

		from erpnext_moldova_efactura.utils.pi_alloc import match_pi_to_remaining

		buyer, pi = self._pair()
		buyer.items[0].name = "BI-1"
		buyer.items[0].item_code = "ITEM-A"
		buyer.items[0].qty = 80
		buyer.items[0].ef_qty = 80
		buyer.items[0].rate = 10
		buyer.items[0].rate_with_vat = 11.8
		buyer.items[0].net_amount = 800
		buyer.items[0].amount = 944
		pi.items = [
			SimpleNamespace(
				idx=1, name="PII-1", item_code="ITEM-A", item_name="Embroidery", qty=40, uom="Nos", rate=10, amount=400
			),
			SimpleNamespace(
				idx=2, name="PII-2", item_code="ITEM-A", item_name="Embroidery", qty=40, uom="Nos", rate=10, amount=400
			),
		]
		allocs, errors = match_pi_to_remaining(buyer, pi)
		self.assertEqual(errors, [])
		self.assertEqual(len(allocs), 2)
		self.assertEqual({a["pi_detail"] for a in allocs}, {"PII-1", "PII-2"})

	def test_remaining_match_split_qty_uses_pi_rate_when_factura_total_is_gross(self):
		from types import SimpleNamespace

		from erpnext_moldova_efactura.utils.pi_alloc import match_pi_to_remaining

		buyer, pi = self._pair()
		buyer.items[0].name = "BI-1"
		buyer.items[0].item_code = "ITEM-A"
		buyer.items[0].supplier_item_name = "Servicii de brodat"
		buyer.items[0].qty = 80
		buyer.items[0].ef_qty = 80
		buyer.items[0].rate = 14
		buyer.items[0].rate_with_vat = 16.8
		buyer.items[0].net_amount = 0
		buyer.items[0].amount = 1344
		pi.items = [
			SimpleNamespace(
				idx=1,
				name="PII-1",
				item_code="ITEM-A",
				item_name="Some Important Service",
				qty=40,
				uom="Nos",
				rate=14,
				amount=560,
			),
			SimpleNamespace(
				idx=2,
				name="PII-2",
				item_code="ITEM-A",
				item_name="Some Important Service",
				qty=40,
				uom="Nos",
				rate=14,
				amount=560,
			),
		]
		allocs, errors = match_pi_to_remaining(buyer, pi)
		self.assertEqual(errors, [])
		self.assertEqual(len(allocs), 2)

	def test_remaining_match_split_qty_unit_vs_nos(self):
		from types import SimpleNamespace

		from erpnext_moldova_efactura.utils.pi_alloc import match_pi_to_remaining

		buyer, pi = self._pair()
		buyer.items[0].name = "BI-1"
		buyer.items[0].item_code = "INV00001"
		buyer.items[0].uom = "Unit"
		buyer.items[0].ef_uom = "Unit"
		buyer.items[0].qty = 80
		buyer.items[0].ef_qty = 80
		buyer.items[0].rate = 14
		buyer.items[0].rate_with_vat = 14
		buyer.items[0].net_amount = 933.33
		buyer.items[0].amount = 1120
		pi.items = [
			SimpleNamespace(
				idx=1,
				name="PII-1",
				item_code="INV00001",
				item_name="Some Important Service",
				qty=40,
				uom="Unit",
				rate=14,
				amount=560,
			),
			SimpleNamespace(
				idx=2,
				name="PII-2",
				item_code="INV00001",
				item_name="Some Important Service",
				qty=40,
				uom="Nos",
				rate=14,
				amount=560,
			),
		]
		allocs, errors = match_pi_to_remaining(buyer, pi)
		self.assertEqual(errors, [])
		self.assertEqual(len(allocs), 2)

	def test_remaining_match_full_qty(self):
		from erpnext_moldova_efactura.utils.pi_alloc import match_pi_to_remaining

		buyer, pi = self._pair()
		buyer.items[0].name = "BI-1"
		buyer.items[0].item_code = "ITEM-A"
		pi.items[0].name = "PII-1"
		pi.items[0].item_code = "ITEM-A"
		allocs, errors = match_pi_to_remaining(buyer, pi)
		self.assertEqual(errors, [])
		self.assertEqual(len(allocs), 1)
		self.assertEqual(flt(allocs[0]["qty"]), 2)

	def test_remaining_match_one_of_two_factura_lines(self):
		from copy import deepcopy

		from erpnext_moldova_efactura.utils.pi_alloc import match_pi_to_remaining

		buyer, pi = self._pair()
		second = deepcopy(buyer.items[0])
		second.idx = 2
		second.name = "BI-2"
		second.item_code = "ITEM-B"
		second.supplier_item_name = "Item B"
		buyer.items[0].name = "BI-1"
		buyer.items[0].item_code = "ITEM-A"
		buyer.items.append(second)
		pi.items[0].name = "PII-1"
		pi.items[0].item_code = "ITEM-A"
		allocs, errors = match_pi_to_remaining(buyer, pi)
		self.assertEqual(errors, [])
		self.assertEqual(len(allocs), 1)
		self.assertEqual(allocs[0]["buyer_row"].name, "BI-1")

	def test_validate_allocation_rejects_two_links_for_one_pi_item(self):
		from copy import deepcopy

		from erpnext_moldova_efactura.utils.pi_alloc import validate_allocation_qtys

		buyer, _ = self._pair()
		buyer.items[0].purchase_invoice = "PI-1"
		buyer.items[0].pi_detail = "PII-1"
		second = deepcopy(buyer.items[0])
		second.idx = 2
		second.name = "BI-2"
		second.pi_detail = "PII-1"
		buyer.items.append(second)
		with self.assertRaises(frappe.ValidationError):
			validate_allocation_qtys(buyer)

	def test_remaining_match_rate_mismatch(self):
		from erpnext_moldova_efactura.utils.pi_alloc import match_pi_to_remaining

		buyer, pi = self._pair()
		buyer.items[0].name = "BI-1"
		buyer.items[0].item_code = "ITEM-A"
		pi.items[0].name = "PII-1"
		pi.items[0].item_code = "ITEM-A"
		pi.items[0].rate = 40
		pi.items[0].amount = 80
		_, errors = match_pi_to_remaining(buyer, pi)
		self.assertTrue(errors)
		self.assertTrue(any("rate" in e.lower() for e in errors))

	def test_rate_matches_implied_from_line_amount(self):
		from erpnext_moldova_efactura.utils.pi_match import rate_matches

		buyer, pi = self._pair()
		buyer.items[0].qty = 186.763
		buyer.items[0].ef_qty = 186.763
		buyer.items[0].rate = 26.08
		buyer.items[0].net_amount = 4870.23
		pi.items[0].qty = 186.763
		pi.items[0].rate = 4870.23 / 186.763
		pi.items[0].amount = 4870.23
		self.assertTrue(rate_matches(buyer.items[0], pi.items[0], 2))

	def test_rate_matches_converted_booking_uom(self):
		from erpnext_moldova_efactura.utils.pi_match import price_matches, rate_matches, validate_existing_allocations

		buyer, pi = self._pair()
		brow = buyer.items[0]
		brow.ef_qty = 205.83
		brow.ef_uom = "kWh"
		brow.qty = 0.20583
		brow.uom = "MWh"
		brow.rate = 4.6455
		brow.rate_with_vat = 5.5746
		brow.net_amount = 956.21
		brow.amount = 1147.45
		brow.item_code = "ITEM-A"
		brow.purchase_invoice = pi.name
		brow.pi_detail = "PII-1"
		buyer.total = 1147.45
		buyer.vat_total = 191.24
		buyer.net_total = 956.21
		pi.grand_total = 1147.45
		pi.total_taxes_and_charges = 191.24
		prow = pi.items[0]
		prow.name = "PII-1"
		prow.qty = 0.20583
		prow.uom = "MWh"
		prow.rate = 4645.5467
		prow.amount = 1147.45
		self.assertTrue(rate_matches(brow, prow, 2))
		self.assertTrue(price_matches(brow, prow, 2))
		validate_existing_allocations(buyer, pi, submit=True)

	def test_grand_total_one_bani_tolerance(self):
		from erpnext_moldova_efactura.utils.pi_match import collect_totals_and_line_errors

		buyer, pi = self._pair(grand_total=118.01)
		errors, _ = collect_totals_and_line_errors(buyer, pi, mprec=2, qprec=3)
		self.assertFalse(any("Grand Total" in e for e in errors))

	def test_grand_total_rounding_gap_still_fails(self):
		from erpnext_moldova_efactura.utils.pi_match import collect_totals_and_line_errors

		buyer, pi = self._pair(grand_total=118.55)
		errors, _ = collect_totals_and_line_errors(buyer, pi, mprec=2, qprec=3)
		self.assertTrue(any("Grand Total" in e for e in errors))


class TestBuyerStatusSyncOrder(FrappeTestCase):
	SERIES = "ZZSYN"

	def setUp(self):
		super().setUp()
		self.company = frappe.db.get_single_value("Global Defaults", "default_company") or frappe.db.get_value(
			"Company", {}, "name"
		)
		if not self.company:
			self.skipTest("No company")
		self._cleanup()

	def tearDown(self):
		self._cleanup()
		super().tearDown()

	def _cleanup(self):
		names = frappe.get_all("Purchase eFactura", filters={"ef_series": self.SERIES}, pluck="name")
		for name in names:
			frappe.delete_doc("Purchase eFactura", name, force=True, ignore_permissions=True)

	def _insert(self, number: str, ef_status: int, last_status_check: str):
		from erpnext_moldova_efactura.utils.buyer_status import status_label

		label = status_label(ef_status)
		doc = frappe.get_doc(
			{
				"doctype": "Purchase eFactura",
				"naming_series": "ACC-PEF-.YYYY.-",
				"company": self.company,
				"ef_series": self.SERIES,
				"ef_number": number,
				"ef_status": label,
			}
		)
		doc.flags.from_efactura_sync = True
		doc.insert(ignore_permissions=True)
		doc.db_set("ef_status", label, update_modified=False)
		doc.db_set("last_status_check", last_status_check, update_modified=False)
		return doc

	def test_status_sync_rows_prefer_awaiting_action(self):
		from erpnext_moldova_efactura.tasks.buyer_sync import get_buyer_status_sync_rows

		stale_done = self._insert("000000008", 8, "2020-01-01 00:00:00")
		newer_action = self._insert("000000007", 7, "2026-08-01 00:00:00")
		older_action = self._insert("000000001", 1, "2026-01-01 00:00:00")

		rows = get_buyer_status_sync_rows(self.company, batch_size=100000)
		by_name = [row.name for row in rows]
		self.assertIn(older_action.name, by_name)
		self.assertIn(newer_action.name, by_name)
		self.assertIn(stale_done.name, by_name)
		self.assertLess(by_name.index(older_action.name), by_name.index(newer_action.name))
		self.assertLess(by_name.index(newer_action.name), by_name.index(stale_done.name))
