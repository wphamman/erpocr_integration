"""v1.14.6: bug fixes from the code audit of 2026-12-09.

#2 the DN, fleet and statement job handlers roll back before writing Error.
#1 OCR Delivery Note learning uses the shared alias upserts (corrections, 140 guard).
(#5, the classifier's short retry, is tested in test_billing_alert.TestClassifier.)
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import erpocr_integration.tasks.gemini_extract as gx

# ---------------------------------------------------------------------------
# #2 rollback before the Error write
# ---------------------------------------------------------------------------


def _record_order(mock_frappe):
	order = []
	mock_frappe.db.rollback = MagicMock(side_effect=lambda *a, **k: order.append("rollback"))

	def _set_value(*args, **kwargs):
		values = args[2] if len(args) > 2 and isinstance(args[2], dict) else {}
		order.append(("set_value", values.get("status")))

	mock_frappe.db.set_value = MagicMock(side_effect=_set_value)
	return order


@pytest.mark.parametrize(
	"call",
	[
		pytest.param(
			lambda: __import__("erpocr_integration.dn_api", fromlist=["x"]).dn_gemini_process(
				file_content=b"%PDF", filename="dn.pdf", ocr_dn_name="OCR-DN-1"
			),
			id="delivery-note",
		),
		pytest.param(
			lambda: __import__("erpocr_integration.fleet_api", fromlist=["x"]).fleet_gemini_process(
				file_content=b"%PDF", filename="slip.pdf", ocr_fleet_name="OCR-FS-1"
			),
			id="fleet",
		),
		pytest.param(
			lambda: __import__("erpocr_integration.statement_api", fromlist=["x"]).statement_gemini_process(
				file_content=b"%PDF", filename="st.pdf", ocr_statement_name="OCR-ST-1"
			),
			id="statement",
		),
	],
)
def test_failure_rolls_back_before_writing_error(call, mock_frappe):
	order = _record_order(mock_frappe)
	boom = Exception("extraction failed")
	with (
		patch.object(gx, "extract_delivery_note_data", side_effect=boom),
		patch.object(gx, "extract_fleet_slip_data", side_effect=boom),
		patch.object(gx, "extract_statement_data", side_effect=boom),
	):
		call()
	error_writes = [i for i, entry in enumerate(order) if entry == ("set_value", "Error")]
	assert error_writes, f"no Error write recorded: {order}"
	assert "rollback" in order[: error_writes[0]], f"rollback must come before the Error write: {order}"


# ---------------------------------------------------------------------------
# #1 OCR Delivery Note learning
# ---------------------------------------------------------------------------


def _dn(**fields):
	from erpocr_integration.erpnext_ocr.doctype.ocr_delivery_note.ocr_delivery_note import OCRDeliveryNote

	doc = OCRDeliveryNote.__new__(OCRDeliveryNote)
	defaults = {
		"supplier": "Acme Ltd",
		"supplier_name_ocr": "Acme OCR",
		"supplier_match_status": "Auto Matched",
		"items": [],
	}
	for key, value in {**defaults, **fields}.items():
		setattr(doc, key, value)
	doc.has_value_changed = MagicMock(return_value=False)
	doc.get_doc_before_save = MagicMock(return_value=None)
	return doc


def _row(name="row1", item_code="SR-12", description_ocr="Steel Rod 12mm", match_status="Confirmed"):
	return SimpleNamespace(
		name=name, item_code=item_code, description_ocr=description_ocr, match_status=match_status
	)


MODULE = "erpocr_integration.erpnext_ocr.doctype.ocr_delivery_note.ocr_delivery_note"


class TestDeliveryNoteLearning:
	def test_confirmed_supplier_uses_shared_upsert(self):
		doc = _dn(supplier_match_status="Confirmed")
		doc.has_value_changed.return_value = True
		with patch(f"{MODULE}._upsert_supplier_alias") as upsert:
			doc.on_update()
		upsert.assert_called_once_with("Acme OCR", "Acme Ltd")

	def test_confirmed_item_uses_shared_upsert_supplier_scoped(self):
		doc = _dn(items=[_row()])
		with patch(f"{MODULE}._upsert_item_alias") as upsert:
			doc.on_update()
		upsert.assert_called_once_with("Steel Rod 12mm", "Acme Ltd", "SR-12", allow_update=True)

	def test_unchanged_row_on_resave_cannot_rewrite_an_alias(self):
		row = _row()
		doc = _dn(items=[row])
		doc.get_doc_before_save.return_value = SimpleNamespace(
			items=[SimpleNamespace(name="row1", item_code="SR-12", match_status="Confirmed")]
		)
		with patch(f"{MODULE}._upsert_item_alias") as upsert:
			doc.on_update()
		upsert.assert_called_once_with("Steel Rod 12mm", "Acme Ltd", "SR-12", allow_update=False)

	def test_changed_row_may_correct_an_alias(self):
		doc = _dn(items=[_row(item_code="SR-16")])
		doc.get_doc_before_save.return_value = SimpleNamespace(
			items=[SimpleNamespace(name="row1", item_code="SR-12", match_status="Confirmed")]
		)
		with patch(f"{MODULE}._upsert_item_alias") as upsert:
			doc.on_update()
		assert upsert.call_args.kwargs["allow_update"] is True

	def test_wrong_supplier_alias_is_corrected(self, mock_frappe):
		"""The old DN copy only inserted; a confirmed correction was dropped."""
		mock_frappe.db.get_value = MagicMock(return_value="Wrong Supplier")
		mock_frappe.db.set_value = MagicMock()
		doc = _dn(supplier_match_status="Confirmed")
		doc.has_value_changed.return_value = True
		doc.on_update()
		mock_frappe.db.set_value.assert_called_once_with(
			"OCR Supplier Alias", "Acme OCR", {"supplier": "Acme Ltd", "source": "Auto"}
		)

	def test_text_over_140_is_skipped_not_thrown(self, mock_frappe):
		mock_frappe.get_doc = MagicMock()
		mock_frappe.get_all = MagicMock(return_value=[])
		doc = _dn(items=[_row(description_ocr="x" * 141)])
		doc.on_update()
		mock_frappe.get_doc.assert_not_called()


# ---------------------------------------------------------------------------
# Cross-drive archive: the record keeps the archive copy's ID (outside review)
# ---------------------------------------------------------------------------


def test_dn_stores_the_archive_copy_id(mock_frappe):
	import erpocr_integration.dn_api as dn_api
	import erpocr_integration.tasks.drive_integration as drive

	mock_frappe.db.set_value = MagicMock()
	mock_frappe.get_doc = MagicMock(
		return_value=MagicMock(drive_file_id="original", supplier_name_ocr="Acme", delivery_date=None)
	)
	moved = {"file_id": "archive-copy", "shareable_link": "link", "folder_path": "2026/12/Acme"}
	with (
		patch.object(gx, "extract_delivery_note_data", return_value={"header_fields": {}, "line_items": []}),
		patch.object(dn_api, "_populate_ocr_dn"),
		patch.object(dn_api, "_run_dn_matching"),
		patch.object(drive, "move_file_to_archive", return_value=moved),
	):
		dn_api.dn_gemini_process(file_content=b"%PDF", filename="dn.pdf", ocr_dn_name="OCR-DN-1")
	written = [
		c.args[2]
		for c in mock_frappe.db.set_value.call_args_list
		if len(c.args) > 2 and isinstance(c.args[2], dict)
	]
	assert {
		"drive_file_id": "archive-copy",
		"drive_link": "link",
		"drive_folder_path": "2026/12/Acme",
	} in written
