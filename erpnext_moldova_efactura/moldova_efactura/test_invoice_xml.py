import unittest

from erpnext_moldova_efactura.utils.invoice_xml import parse_invoice_xml


class TestInvoiceXML(unittest.TestCase):
    def test_totals_come_from_lines_not_header(self):
        # Header Total/TotalTVA are optional on import and may be 0 or wrong.
        xml = '''<?xml version="1.0" encoding="UTF-8"?>
        <Invoice>
            <SupplierInfo>
                <Merchandises>
                    <Row Quantity="1" UnitPriceWithoutTVA="100" TotalPrice="100" TotalPriceWithoutTVA="80" TotalTVA="20" Code="A" Name="ItemA" UnitOfMeasure="pcs" />
                    <Row Quantity="2" UnitPriceWithoutTVA="50" TotalPrice="110" TotalPriceWithoutTVA="100" TotalTVA="10" Code="B" Name="ItemB" UnitOfMeasure="pcs" />
                </Merchandises>
                <Total>0</Total>
                <TotalTVA>999</TotalTVA>
            </SupplierInfo>
        </Invoice>'''

        parsed = parse_invoice_xml(xml)
        self.assertAlmostEqual(parsed.get("total", 0), 210)
        self.assertAlmostEqual(parsed.get("vat_total", 0), 30)
        self.assertAlmostEqual(parsed.get("net_total", 0), 180)


if __name__ == "__main__":
    unittest.main()
