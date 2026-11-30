"""A company that is not VAT-registered books the invoice's VAT into its lines (2026-11-30).

The MD's ruling: "On businesses not registered for VAT, VAT shouldn't be treated separately.
It's just part of the income and expenses they are charged on."
"""

from types import SimpleNamespace

from erpocr_integration.api import _select_tax_template
from erpocr_integration.erpnext_ocr.doctype.ocr_import.ocr_import import _vat_inclusive_line_totals
from erpocr_integration.tests.test_ocr_import import (
	_db_get_value_handler,
	_make_item,
	_make_ocr_import,
	_setup_frappe_for_create,
)


def _exclusive_invoice(**overrides):
	"""A normal tax invoice: lines print WITHOUT VAT, VAT added at the bottom."""
	defaults = dict(
		tax_template="SA VAT 15%",
		subtotal=1000.00,
		tax_amount=150.00,
		total_amount=1150.00,
		items=[
			_make_item(description_ocr="Line A", rate=400, qty=1, amount=400),
			_make_item(description_ocr="Line B", rate=300, qty=2, amount=600),
		],
	)
	defaults.update(overrides)
	return _make_ocr_import(**defaults)


def _not_registered(sample_settings):
	sample_settings.company_not_vat_registered = 1
	return sample_settings


def _built_total(lines):
	return round(sum(line["qty"] * line["rate"] for line in lines), 2)


class TestVatInclusiveLineTotals:
	def test_scales_exclusive_lines_up_to_the_invoice_total(self, sample_settings):
		doc = _exclusive_invoice()
		gross = _vat_inclusive_line_totals(doc, _not_registered(sample_settings))
		assert [gross[id(item)] for item in doc.items] == [460.00, 690.00]

	def test_rounding_cent_lands_on_the_largest_line(self, sample_settings):
		# 3 x 10.00 + 5.00 VAT = 35.00; each line scales to 11.666…, which rounds to 11.67
		# three times (35.01). The largest line (the first, on a tie) gives the cent back.
		doc = _exclusive_invoice(
			subtotal=30.00,
			tax_amount=5.00,
			total_amount=35.00,
			items=[_make_item(description_ocr=name, rate=10, amount=10) for name in "ABC"],
		)
		gross = _vat_inclusive_line_totals(doc, _not_registered(sample_settings))
		assert [gross[id(item)] for item in doc.items] == [11.66, 11.67, 11.67]
		assert round(sum(gross.values()), 2) == 35.00

	def test_lines_already_inclusive_are_left_alone(self, sample_settings):
		doc = _exclusive_invoice(items=[_make_item(rate=1150, qty=1, amount=1150)])
		assert _vat_inclusive_line_totals(doc, _not_registered(sample_settings)) is None

	def test_no_vat_on_the_invoice_is_left_alone(self, sample_settings):
		doc = _exclusive_invoice(tax_amount=0, total_amount=1000.00)
		assert _vat_inclusive_line_totals(doc, _not_registered(sample_settings)) is None

	def test_vat_with_no_line_amounts_is_refused_not_dropped(self, mock_frappe, sample_settings):
		mock_frappe.throw.side_effect = Exception("refused")
		doc = _exclusive_invoice(items=[_make_item(rate=0, qty=1, amount=0)])
		try:
			_vat_inclusive_line_totals(doc, _not_registered(sample_settings))
		except Exception as exc:
			assert str(exc) == "refused"
		else:
			raise AssertionError("a VAT invoice with zero lines must not build silently")
		assert "Correct the line amounts" in mock_frappe.throw.call_args[0][0]
		mock_frappe.throw.side_effect = None

	def test_switch_off_changes_nothing(self, sample_settings):
		assert _vat_inclusive_line_totals(_exclusive_invoice(), sample_settings) is None


class TestBuildersWhenNotVatRegistered:
	def test_pi_lines_carry_the_vat_and_no_tax_rows(self, mock_frappe, sample_settings):
		doc = _exclusive_invoice(document_type="Purchase Invoice")
		_setup_frappe_for_create(mock_frappe, _not_registered(sample_settings), "PI-NVR")

		doc.create_purchase_invoice()

		pi_dict = mock_frappe.get_doc.call_args[0][0]
		assert "taxes_and_charges" not in pi_dict
		assert "taxes" not in pi_dict
		assert _built_total(pi_dict["items"]) == 1150.00
		assert pi_dict["items"][1]["rate"] == 345.00  # 690.00 over qty 2

	def test_partial_pr_gives_each_built_line_its_own_vat(self, mock_frappe, sample_settings):
		doc = _exclusive_invoice(
			document_type="Purchase Receipt",
			status="Matched",
			items=[
				_make_item(description_ocr="Matched", rate=400, qty=1, amount=400),
				_make_item(description_ocr="Unmatched", item_code=None, rate=600, qty=1, amount=600),
			],
		)
		_setup_frappe_for_create(mock_frappe, _not_registered(sample_settings), "PR-NVR")
		mock_frappe.db.get_value.side_effect = _db_get_value_handler(item_is_stock=1)

		doc.create_purchase_receipt()

		pr_dict = mock_frappe.get_doc.call_args[0][0]
		assert "taxes" not in pr_dict
		assert len(pr_dict["items"]) == 1
		assert pr_dict["items"][0]["rate"] == 460.00

	def test_je_has_no_vat_line_and_balances_at_the_invoice_total(self, mock_frappe, sample_settings):
		doc = _exclusive_invoice(
			document_type="Journal Entry",
			credit_account="2100 - Accounts Payable - TC",
		)
		_setup_frappe_for_create(mock_frappe, _not_registered(sample_settings), "JE-NVR")

		doc.create_journal_entry()

		accounts = mock_frappe.get_doc.call_args[0][0]["accounts"]
		debits = [a["debit_in_account_currency"] for a in accounts if a["debit_in_account_currency"]]
		assert debits == [460.00, 690.00]
		assert accounts[-1]["credit_in_account_currency"] == 1150.00


class TestTemplateSelectionWhenNotVatRegistered:
	def test_no_template_is_picked_with_or_without_vat(self):
		settings = SimpleNamespace(
			company_not_vat_registered=1,
			default_tax_template="SA VAT 15%",
			non_vat_tax_template="Non-VAT",
			import_tax_template=None,
		)
		assert _select_tax_template(settings, 1000.0, 150.0) is None
		assert _select_tax_template(settings, 1000.0, 0.0) is None
