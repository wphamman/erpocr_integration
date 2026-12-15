"""Scope test for the OCR Auditor role (v1.14.7).

OCR Auditor is the read-only role for unattended API checks (the portfolio's
read-only service logins). It must read the four OCR staging doctypes at
permlevel 0 and do nothing else: no write or any other right, no permlevel-1
read (the hidden Jev trial fields and raw_payload), and no row on any other
doctype, above all OCR Settings (keys) and the alias/mapping tables.
"""

import glob
import json
import os
from unittest.mock import MagicMock, patch

from erpocr_integration.install import (
	_NO_DESK_ROLES,
	_SEED_ROLES,
	after_migrate,
	remove_auto_desk_access,
)
from erpocr_integration.patches.v1_14_7 import ocr_auditor_no_desk_access as patch_mod

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ROLE_NAME = "OCR Auditor"
READ_DOCTYPES = {"ocr_import", "ocr_delivery_note", "ocr_fleet_slip", "ocr_statement"}
OTHER_RIGHTS = (
	"write",
	"create",
	"delete",
	"submit",
	"cancel",
	"amend",
	"report",
	"export",
	"import",
	"print",
	"email",
	"share",
	"select",
	"set_user_permissions",
)


def _doctype_jsons():
	pattern = os.path.join(APP_ROOT, "erpnext_ocr", "doctype", "*", "*.json")
	for path in glob.glob(pattern):
		name = os.path.basename(os.path.dirname(path))
		if os.path.basename(path) == f"{name}.json":
			yield name, path


def _role_rows(path):
	with open(path) as f:
		doc = json.load(f)
	return [p for p in doc.get("permissions") or [] if p.get("role") == ROLE_NAME]


def test_role_seeded_without_desk():
	entry = next((r for r in _SEED_ROLES if r.get("role_name") == ROLE_NAME), None)
	assert entry is not None, f"{ROLE_NAME} missing from install._SEED_ROLES"
	assert entry.get("desk_access") == 0
	assert entry.get("disabled") == 0


def test_reads_the_four_staging_doctypes_only():
	found = set()
	for name, path in _doctype_jsons():
		rows = _role_rows(path)
		if name not in READ_DOCTYPES:
			assert not rows, f"{ROLE_NAME} must not appear on {name}"
			continue
		assert len(rows) == 1, f"Expected one {ROLE_NAME} row on {name}, got {len(rows)}"
		row = rows[0]
		assert row.get("read") == 1
		assert row.get("permlevel", 0) == 0
		for right in OTHER_RIGHTS:
			assert row.get(right, 0) == 0, f"{ROLE_NAME} must not have {right} on {name}"
		found.add(name)
	assert found == READ_DOCTYPES


# --- Desk access (bench smoke, v1.14.7) --------------------------------------
# The doctype sync creates a role named in a DocPerm row with desk_access = 1 before
# after_install / after_migrate run, so the create-only seed alone never lands
# desk_access = 0. remove_auto_desk_access turns it off once: from after_install and
# from the v1.14.7 patch, never from after_migrate.


class TestRemoveAutoDeskAccess:
	def _role(self, desk_access, disabled=0):
		role = MagicMock()
		role.desk_access = desk_access
		role.disabled = disabled
		return role

	def test_turns_desk_access_off_and_saves(self, mock_frappe):
		role = self._role(1)
		mock_frappe.db.exists.return_value = True
		mock_frappe.get_doc.return_value = role
		remove_auto_desk_access()
		mock_frappe.get_doc.assert_called_once_with("Role", ROLE_NAME)
		assert role.desk_access == 0
		role.save.assert_called_once_with(ignore_permissions=True)
		mock_frappe.db.set_value.assert_not_called()

	def test_leaves_a_role_without_desk_alone(self, mock_frappe):
		role = self._role(0)
		mock_frappe.db.exists.return_value = True
		mock_frappe.get_doc.return_value = role
		remove_auto_desk_access()
		role.save.assert_not_called()

	def test_leaves_a_disabled_role_alone(self, mock_frappe):
		# Saving a disabled Role deletes its Has Role rows (Role.validate -> disable_role).
		role = self._role(1, disabled=1)
		mock_frappe.db.exists.return_value = True
		mock_frappe.get_doc.return_value = role
		remove_auto_desk_access()
		assert role.desk_access == 1
		role.save.assert_not_called()

	def test_missing_role_is_a_no_op(self, mock_frappe):
		mock_frappe.db.exists.return_value = False
		remove_auto_desk_access()
		mock_frappe.get_doc.assert_not_called()

	def test_only_the_auditor_role(self):
		assert _NO_DESK_ROLES == (ROLE_NAME,)

	def test_patch_runs_it(self):
		with patch(
			"erpocr_integration.patches.v1_14_7.ocr_auditor_no_desk_access.remove_auto_desk_access"
		) as fn:
			patch_mod.execute()
		fn.assert_called_once_with()

	def test_patch_is_listed_after_model_sync(self):
		with open(os.path.join(APP_ROOT, "patches.txt")) as f:
			text = f.read()
		post = text.split("[post_model_sync]", 1)[1]
		assert "erpocr_integration.patches.v1_14_7.ocr_auditor_no_desk_access" in post

	def test_after_migrate_does_not_run_it(self, mock_frappe):
		# After the one run, desk_access is the operator's to change.
		with (
			patch("erpocr_integration.install.remove_auto_desk_access") as fn,
			patch("erpocr_integration.install.create_custom_fields"),
			patch("erpocr_integration.install.heal_v16_sidebar"),
		):
			after_migrate()
		fn.assert_not_called()
