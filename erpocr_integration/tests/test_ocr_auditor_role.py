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

from erpocr_integration.install import _SEED_ROLES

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
