import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from erpnext_moldova_efactura.tasks.status_sync import (
	CANCELLED_BY_SUPPLIER,
	_cancelled_row_from_invoice,
	sync_efactura_cancelled_from_search_invoices,
)
from erpnext_moldova_efactura.utils.buyer_status import SFS_CANCELED_BY_SUPPLIER


class TestCancelledSearchStatus(unittest.TestCase):
	def test_cancelled_search_uses_sfs_status_code(self):
		self.assertEqual(CANCELLED_BY_SUPPLIER, SFS_CANCELED_BY_SUPPLIER)
		self.assertEqual(CANCELLED_BY_SUPPLIER, 5)

	def test_cancelled_row_keeps_status_5(self):
		row = _cancelled_row_from_invoice({"Seria": "EBL", "Number": "0001", "InvoiceStatus": 5})
		self.assertEqual(row, ("EBL", "0001", 5))

	def test_cancelled_row_rejects_other_status(self):
		self.assertIsNone(
			_cancelled_row_from_invoice({"Seria": "EBL", "Number": "0001", "InvoiceStatus": 1})
		)

	@patch("erpnext_moldova_efactura.tasks.status_sync.frappe.db.commit")
	@patch("erpnext_moldova_efactura.tasks.status_sync._apply_cancelled_status_to_local_docs", return_value=1)
	@patch(
		"erpnext_moldova_efactura.tasks.status_sync.iter_search_invoices",
		return_value=[{"Seria": "EBL", "Number": "0001", "InvoiceStatus": 5}],
	)
	@patch("erpnext_moldova_efactura.tasks.status_sync.EFacturaAPIClient.from_settings")
	@patch(
		"erpnext_moldova_efactura.tasks.status_sync.get_sync_targets",
		return_value=[{"company": "Best Test"}],
	)
	@patch("erpnext_moldova_efactura.tasks.status_sync.now_datetime", return_value="2026-12-13 06:42:50")
	@patch("erpnext_moldova_efactura.tasks.status_sync.frappe.get_single")
	def test_cancelled_fetch_searches_numeric_status(
		self, get_single, _now, _targets, from_settings, search, apply_status, _commit
	):
		get_single.return_value = SimpleNamespace(cancel_sync_lookback_days=365)
		from_settings.return_value = MagicMock()

		sync_efactura_cancelled_from_search_invoices()

		self.assertEqual(search.call_args.kwargs["invoice_status"], 5)
		self.assertIsInstance(search.call_args.kwargs["invoice_status"], int)
		apply_status.assert_called_once()
		self.assertEqual(apply_status.call_args.args[0], [("EBL", "0001", 5)])
