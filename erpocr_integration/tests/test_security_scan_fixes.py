"""v1.14.5: fixes for the security scan of 2026-12-03 (F1, F2, F3).

F1/F2: exception text (which can carry OCR text) never reaches a field or an alert
that Desk renders as HTML, and OCR Data fields are cut to their length.
F3: a client save cannot change where a record's file came from, and the app only
downloads or moves Drive files inside its own configured folders.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import erpocr_integration.api
import erpocr_integration.tasks.drive_integration as drive
import erpocr_integration.tasks.gemini_extract
from erpocr_integration.field_guard import (
	FILE_POINTER_FIELDS,
	SERVER_OWNED_FIELDS,
	fit,
	refuse_client_changes,
)

# ---------------------------------------------------------------------------
# fit
# ---------------------------------------------------------------------------


class TestFit:
	def test_none_becomes_empty(self):
		assert fit(None) == ""

	def test_long_value_cut_to_140(self):
		assert len(fit("x" * 500)) == 140

	def test_short_value_unchanged(self):
		assert fit("Engen Midrand") == "Engen Midrand"

	def test_non_string_converted(self):
		assert fit(12345) == "12345"

	def test_angle_brackets_removed_before_cut(self):
		"""Frappe sanitises AFTER its length check; a tag cut mid-way grew past 140 on a real bench."""
		value = fit("<b>X</b>" * 60)
		assert "<" not in value and ">" not in value
		assert len(value) <= 140

	def test_ampersand_kept(self):
		assert fit("Smith & Sons (Pty) Ltd") == "Smith & Sons (Pty) Ltd"


# ---------------------------------------------------------------------------
# refuse_client_changes
# ---------------------------------------------------------------------------


def _doc(before: dict | None, now: dict, *, new=False, ignore_permissions=False):
	doc = SimpleNamespace(**now)
	doc.flags = SimpleNamespace(ignore_permissions=ignore_permissions)
	doc.is_new = lambda: new
	doc.get_doc_before_save = lambda: before
	return doc


class TestRefuseClientChanges:
	def test_client_change_of_drive_file_id_refused(self, mock_frappe):
		doc = _doc({"drive_file_id": "scan-file"}, {"drive_file_id": "someone-elses-file"})
		with pytest.raises(Exception):
			refuse_client_changes(doc)
		message = mock_frappe.throw.call_args.args[0]
		assert "drive_file_id" in str(mock_frappe._.call_args) or "drive_file_id" in str(message)

	@pytest.mark.parametrize("field", SERVER_OWNED_FIELDS)
	def test_every_server_owned_field_refused(self, field, mock_frappe):
		doc = _doc({field: "old"}, {field: "new"})
		with pytest.raises(Exception):
			refuse_client_changes(doc)

	def test_server_save_with_ignore_permissions_allowed(self, mock_frappe):
		doc = _doc({"drive_file_id": "a"}, {"drive_file_id": "b"}, ignore_permissions=True)
		refuse_client_changes(doc)
		mock_frappe.throw.assert_not_called()

	def test_new_record_without_file_pointer_allowed(self, mock_frappe):
		doc = _doc(None, {"source_type": "Gemini Manual Upload", "drive_retry_count": 0}, new=True)
		refuse_client_changes(doc)
		mock_frappe.throw.assert_not_called()

	@pytest.mark.parametrize("field", FILE_POINTER_FIELDS)
	def test_client_insert_with_file_pointer_refused(self, field, mock_frappe):
		"""Outside review of v1.14.5: a REST POST could create an Error record pointing at any file."""
		doc = _doc(None, {field: "chosen-by-client"}, new=True)
		with pytest.raises(Exception):
			refuse_client_changes(doc)

	def test_server_insert_with_file_pointer_allowed(self, mock_frappe):
		doc = _doc(None, {"drive_file_id": "scan-file"}, new=True, ignore_permissions=True)
		refuse_client_changes(doc)
		mock_frappe.throw.assert_not_called()

	def test_unchanged_values_allowed(self, mock_frappe):
		values = {"drive_file_id": "a", "source_type": "Gemini Drive Scan", "status": "Error"}
		refuse_client_changes(_doc(dict(values), dict(values)))
		mock_frappe.throw.assert_not_called()

	def test_other_fields_free(self, mock_frappe):
		doc = _doc({"supplier": "A", "drive_file_id": "x"}, {"supplier": "B", "drive_file_id": "x"})
		refuse_client_changes(doc)
		mock_frappe.throw.assert_not_called()

	def test_zero_and_blank_are_the_same(self, mock_frappe):
		doc = _doc({"drive_retry_count": None}, {"drive_retry_count": 0})
		refuse_client_changes(doc)
		mock_frappe.throw.assert_not_called()

	def test_no_before_save_snapshot_allowed(self, mock_frappe):
		refuse_client_changes(_doc(None, {"drive_file_id": "b"}))
		mock_frappe.throw.assert_not_called()


@pytest.mark.parametrize(
	"module_path, class_name",
	[
		("erpocr_integration.erpnext_ocr.doctype.ocr_import.ocr_import", "OCRImport"),
		("erpocr_integration.erpnext_ocr.doctype.ocr_delivery_note.ocr_delivery_note", "OCRDeliveryNote"),
		("erpocr_integration.erpnext_ocr.doctype.ocr_fleet_slip.ocr_fleet_slip", "OCRFleetSlip"),
		("erpocr_integration.erpnext_ocr.doctype.ocr_statement.ocr_statement", "OCRStatement"),
	],
)
def test_each_staging_doctype_runs_the_guard_in_validate(module_path, class_name):
	import importlib

	module = importlib.import_module(module_path)
	fake = object()
	with patch.object(module, "refuse_client_changes") as guard:
		getattr(module, class_name).validate(fake)
	guard.assert_called_once_with(fake)


# ---------------------------------------------------------------------------
# Drive: only files inside the configured OCR folders
# ---------------------------------------------------------------------------

_FOLDERS = {
	"drive_scan_folder_id": "SCAN",
	"drive_archive_folder_id": "ARCHIVE",
	"dn_scan_folder_id": "",
	"dn_archive_folder_id": None,
	"fleet_scan_folder_id": "FLEET",
}


def _settings(**extra):
	values = {**_FOLDERS, **extra}
	settings = MagicMock()
	settings.get = lambda key, default=None: values.get(key, default)
	for key, value in values.items():
		setattr(settings, key, value)
	settings.get_password = MagicMock(return_value='{"type": "service_account"}')
	return settings


def _service(tree: dict):
	"""A Drive service whose files().get(fileId=X).execute() returns tree[X]."""
	service = MagicMock()
	service.files.return_value.get.side_effect = lambda fileId, **kw: MagicMock(
		execute=MagicMock(return_value=tree.get(fileId, {}))
	)
	return service


class TestFileInOcrFolders:
	def test_file_directly_in_scan_folder(self):
		assert drive._file_in_ocr_folders(_service({"f": {"parents": ["SCAN"]}}), "f", _settings())

	def test_file_four_levels_down_in_archive(self):
		tree = {
			"f": {"parents": ["supplier"]},
			"supplier": {"parents": ["month"]},
			"month": {"parents": ["year"]},
			"year": {"parents": ["ARCHIVE"]},
		}
		assert drive._file_in_ocr_folders(_service(tree), "f", _settings())

	def test_file_elsewhere_refused(self):
		tree = {"f": {"parents": ["hr-folder"]}, "hr-folder": {"parents": ["shared-drive-root"]}}
		assert not drive._file_in_ocr_folders(_service(tree), "f", _settings())

	def test_no_folders_configured_refuses(self):
		blank = _settings(drive_scan_folder_id="", drive_archive_folder_id="", fleet_scan_folder_id="")
		assert not drive._file_in_ocr_folders(_service({"f": {"parents": ["SCAN"]}}), "f", blank)

	def test_blank_file_id_refused(self):
		assert not drive._file_in_ocr_folders(_service({}), "", _settings())

	def test_parent_loop_ends(self):
		tree = {"f": {"parents": ["a"]}, "a": {"parents": ["b"]}, "b": {"parents": ["a"]}}
		assert not drive._file_in_ocr_folders(_service(tree), "f", _settings())

	def test_deeper_than_limit_refused(self):
		tree = {f"n{i}": {"parents": [f"n{i + 1}"]} for i in range(10)}
		tree["n10"] = {"parents": ["ARCHIVE"]}
		assert not drive._file_in_ocr_folders(_service(tree), "n0", _settings())


class TestDownloadAndMoveRefuseOutsideFiles:
	def test_download_refuses_file_outside_folders(self, mock_frappe):
		service = _service({"f": {"parents": ["someone-elses-folder"]}})
		mock_frappe.get_single = MagicMock(return_value=_settings())
		with patch.object(drive, "_get_drive_service", return_value=service):
			assert drive.download_file_from_drive("f") is None
		service.files.return_value.get_media.assert_not_called()
		titles = [c.kwargs.get("title") for c in mock_frappe.log_error.call_args_list]
		assert "Drive File Outside OCR Folders" in titles

	def test_move_refuses_file_outside_folders(self, mock_frappe):
		service = _service({"f": {"parents": ["someone-elses-folder"]}})
		mock_frappe.get_single = MagicMock(return_value=_settings(drive_integration_enabled=1))
		with (
			patch.object(drive, "_get_drive_service", return_value=service),
			patch.object(drive, "_build_folder_structure") as build,
		):
			result = drive.move_file_to_archive("f", supplier_name="X", invoice_date="2026-12-01")
		assert result == {"file_id": "f", "shareable_link": None, "folder_path": None}
		build.assert_not_called()
		service.files.return_value.update.assert_not_called()
		service.files.return_value.copy.assert_not_called()
		service.files.return_value.delete.assert_not_called()

	def test_move_still_works_for_scan_folder_file(self, mock_frappe):
		tree = {"f": {"parents": ["SCAN"], "webViewLink": "link"}, "target": {}}
		service = _service(tree)
		service.files.return_value.update.return_value.execute.return_value = {
			"id": "f",
			"webViewLink": "link2",
		}
		mock_frappe.get_single = MagicMock(return_value=_settings(drive_integration_enabled=1))
		with (
			patch.object(drive, "_get_drive_service", return_value=service),
			patch.object(drive, "_build_folder_structure", return_value=("2026/12/X", "target")),
		):
			result = drive.move_file_to_archive("f", supplier_name="X", invoice_date="2026-12-01")
		assert result["folder_path"] == "2026/12/X"
		service.files.return_value.update.assert_called_once()


# ---------------------------------------------------------------------------
# F2: the extraction-failure alert carries fixed text only
# ---------------------------------------------------------------------------


def test_extraction_failure_alert_has_no_exception_text(mock_frappe, sample_settings):
	mock_frappe.publish_realtime = MagicMock()  # the shared mock is not reset between tests
	mock_frappe.get_cached_doc = MagicMock(return_value=sample_settings)
	mock_frappe.get_doc = MagicMock(return_value=MagicMock(items=[], email_message_id=None))
	with patch.object(
		erpocr_integration.tasks.gemini_extract,
		"extract_invoice_data",
		side_effect=Exception("<img src=x onerror=alert(1)>"),
	):
		erpocr_integration.api.gemini_process(
			pdf_content=b"%PDF-1.4",
			filename="invoice.pdf",
			ocr_import_name="OCR-IMP-XSS",
			source_type="Gemini Manual Upload",
			uploaded_by="Administrator",
		)
	error_messages = [
		c.kwargs["message"]["message"]
		for c in mock_frappe.publish_realtime.call_args_list
		if isinstance(c.kwargs.get("message"), dict) and c.kwargs["message"].get("status") == "Error"
	]
	assert error_messages == ["Extraction failed. See the Error Log for details."]


# ---------------------------------------------------------------------------
# Outside review of v1.14.5: item rows use fit(); auto-draft reason escaped
# ---------------------------------------------------------------------------


def test_invoice_item_rows_use_fit(mock_frappe, sample_settings):
	from erpocr_integration.api import _populate_ocr_import

	doc = MagicMock()
	doc.items = []
	rows = []
	doc.append = lambda table, row: rows.append(row)
	long_html = "<b>X</b>" * 40
	_populate_ocr_import(
		doc,
		{
			"header_fields": {"total_amount": 1},
			"line_items": [{"description": long_html, "product_code": long_html}],
		},
		sample_settings,
		{},
	)
	assert rows and all(
		"<" not in rows[0][k] and len(rows[0][k]) <= 140 for k in ("item_name", "product_code")
	)


def test_dn_item_name_uses_fit(mock_frappe):
	from erpocr_integration.dn_api import _populate_ocr_dn

	doc = MagicMock()
	rows = []
	doc.append = lambda table, row: rows.append(row)
	_populate_ocr_dn(
		doc, {"header_fields": {}, "line_items": [{"description": "<i>Y</i>" * 40}]}, MagicMock()
	)
	assert rows and "<" not in rows[0]["item_name"] and len(rows[0]["item_name"]) <= 140


def test_auto_draft_failure_reason_is_escaped(mock_frappe):
	import erpocr_integration.tasks.auto_draft as ad

	doc = MagicMock(purchase_invoice=None, purchase_receipt=None, journal_entry=None, status="Matched")
	with (
		patch.object(ad, "_is_high_confidence", return_value=(True, "")),
		patch.object(ad, "_invoice_date_in_fiscal_year", return_value=(True, "")),
		patch.object(ad, "_totals_reconcile", return_value=(True, "")),
		patch.object(ad, "_duplicate_bill_reason", return_value=""),
		patch.object(ad, "_auto_link_purchase_order", side_effect=Exception("<img src=x onerror=alert(1)>")),
	):
		try:
			ad.attempt_auto_draft(doc, MagicMock(enable_auto_draft=1))
		except Exception:
			pass
	reason = str(doc.auto_draft_skipped_reason)
	assert reason.startswith("Auto-draft failed")
	assert "<img" not in reason and "&lt;img" in reason


def test_cross_drive_move_trashes_original_never_deletes(mock_frappe):
	"""Security ruling 2026-12-09: Content Manager may trash on a shared drive; delete needs Manager."""
	tree = {
		"f": {"parents": ["FLEET"], "driveId": "production-drive", "name": "slip.jpg", "webViewLink": "old"},
		"target": {"driveId": "archive-drive"},
	}
	service = _service(tree)
	service.files.return_value.copy.return_value.execute.return_value = {"id": "copy", "webViewLink": "new"}
	mock_frappe.get_single = MagicMock(return_value=_settings(drive_integration_enabled=1))
	with (
		patch.object(drive, "_get_drive_service", return_value=service),
		patch.object(drive, "_build_folder_structure", return_value=("2026/12/X", "target")),
	):
		result = drive.move_file_to_archive("f", supplier_name="X", invoice_date="2026-12-01")
	service.files.return_value.delete.assert_not_called()
	service.files.return_value.update.assert_called_once_with(
		fileId="f", body={"trashed": True}, supportsAllDrives=True
	)
	assert (
		result["file_id"] == "copy"
		and result["shareable_link"] == "new"
		and result["folder_path"] == "2026/12/X"
	)


def test_cross_drive_trash_failure_keeps_original_id_and_logs(mock_frappe):
	"""Outside review of v1.14.6 pass 2: copy archived, trash failed -> record points at the
	copy's link but keeps the original's ID, so the poll does not import it again."""
	tree = {
		"f": {"parents": ["FLEET"], "driveId": "production-drive", "name": "slip.jpg", "webViewLink": "old"},
		"target": {"driveId": "archive-drive"},
	}
	service = _service(tree)
	service.files.return_value.copy.return_value.execute.return_value = {"id": "copy", "webViewLink": "new"}
	service.files.return_value.update.return_value.execute.side_effect = Exception(
		"insufficientFilePermissions"
	)
	mock_frappe.log_error = MagicMock()
	mock_frappe.get_single = MagicMock(return_value=_settings(drive_integration_enabled=1))
	with (
		patch.object(drive, "_get_drive_service", return_value=service),
		patch.object(drive, "_build_folder_structure", return_value=("2026/12/X", "target")),
	):
		result = drive.move_file_to_archive("f", supplier_name="X", invoice_date="2026-12-01")
	assert result == {"file_id": "f", "shareable_link": "new", "folder_path": "2026/12/X"}
	service.files.return_value.copy.assert_called_once()
	titles = [c.kwargs.get("title") for c in mock_frappe.log_error.call_args_list]
	assert "Drive Original Not Trashed" in titles
