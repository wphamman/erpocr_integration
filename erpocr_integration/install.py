"""Install + migrate-time setup for erpocr_integration.

Conditionally provisions Custom Fields that reference doctypes owned by *optional*
sibling apps. Today the only one is `Fleet Vehicle` (from fleet_management) — but
the pattern is here for future optional integrations.

Why this lives in code and not in fixtures:
    fixtures get loaded unconditionally on install/migrate. A Custom Field whose
    `options` points at "Fleet Vehicle" raises a meta-resolution error on sites
    that don't have fleet_management installed (see v1.1.5 → v1.1.6 hotfix). Code-
    driven install lets us check first and skip cleanly.

Also seeds the app-owned OCR roles create-only (`_seed_roles`, v1.10.4) — see
that function's docstring for why a Role fixture was the wrong tool.
"""

from __future__ import annotations

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

# App-owned roles (was `fixtures/role.json` until v1.10.4). A Role fixture is
# DELETED AND RE-INSERTED on every migrate (`import_doc` -> `delete_old_doc`),
# and on Frappe Press every app's deploy migrates the whole site — so an
# operator disabling one of these roles, or flipping desk_access, was silently
# reverted by an unrelated sibling app's deploy (2026-09-10 portfolio audit:
# our OCR roles' `creation` reset to a payroll app's migrate timestamp).
# Values match the retired fixture exactly.
_SEED_ROLES: tuple[dict, ...] = (
	{
		"role_name": "OCR Manager",
		"is_custom": 1,
		"desk_access": 1,
		"search_bar": 1,
		"notifications": 1,
	},
	{
		"role_name": "OCR Fleet Slip Reader",
		"is_custom": 0,
		"desk_access": 1,
		"disabled": 0,
	},
	{
		"role_name": "OCR Fleet Driver",
		"is_custom": 0,
		"desk_access": 0,
		"disabled": 0,
	},
	# v1.14.7: read-only API role for unattended checks (the portfolio's read-only
	# service logins). Read on the four OCR staging doctypes at level 0 only:
	# no write, no Desk, never OCR Settings or the alias/mapping tables.
	{
		"role_name": "OCR Auditor",
		"is_custom": 0,
		"desk_access": 0,
		"disabled": 0,
	},
)


def _seed_roles() -> None:
	"""Create the app-owned OCR roles if missing. CREATE-ONLY.

	An existing Role (whatever its desk_access / disabled / two_factor_auth /
	any other operator-tuned field) is never touched — no `.save()`, no field
	re-assert. This is deliberate: unlike `fixtures/role.json` (removed
	v1.10.4), which Frappe's `sync_fixtures` deletes and re-inserts on every
	migrate — including migrates triggered by *other* apps' deploys on shared
	Frappe Press hosts — this seed only ever fills a gap, never overwrites an
	operator's edit. See the 2026-09-10 portfolio audit (CLAUDE.md gotcha) and
	the `starpops_maintenance` v0.3.9 precedent this mirrors.
	"""
	for role in _SEED_ROLES:
		if frappe.db.exists("Role", role["role_name"]):
			continue
		frappe.get_doc({"doctype": "Role", **role}).insert(ignore_permissions=True)


# Seed roles that must not have Desk access but that Frappe creates WITH it. A doctype
# JSON that names a role which does not exist yet makes the doctype sync create that role
# with desk_access = 1 (frappe/core/doctype/doctype/doctype.py, the missing-roles loop).
# The sync runs before after_install / after_migrate, so `_seed_roles` finds the role and,
# being create-only, never sets desk_access = 0 (found on the bench smoke, v1.14.7).
# With Desk access the role makes its holder a System User, and a System User can list
# every File attached to any doctype it can read.
_NO_DESK_ROLES: tuple[str, ...] = ("OCR Auditor",)


def remove_auto_desk_access() -> None:
	"""Turn Desk access off on the roles in _NO_DESK_ROLES. Run ONCE per site.

	Called from after_install (fresh install) and from the v1.14.7 patch (upgrade):
	both run right after the doctype sync created the role, before any operator could
	edit it. Never call it from after_migrate: after this one run, desk_access is the
	operator's to change, like every other seeded role field. Saves the Role document
	(not db.set_value) so Role.on_update recalculates the user type of anyone holding it.
	"""
	for role_name in _NO_DESK_ROLES:
		if not frappe.db.exists("Role", role_name):
			continue
		role = frappe.get_doc("Role", role_name)
		# A disabled role is left alone: Role.validate on a disabled role deletes every
		# Has Role row for it (outside review, Grok 4.7, round 1).
		if not role.desk_access or role.disabled:
			continue
		role.desk_access = 0
		role.save(ignore_permissions=True)


def after_install() -> None:
	"""Hook target: `after_install` in hooks.py."""
	_seed_roles()
	remove_auto_desk_access()
	setup_custom_fields()
	setup_optional_custom_fields()


def after_migrate() -> None:
	"""Hook target: `after_migrate` in hooks.py.

	Idempotent — safe to run on every migrate. `_seed_roles` runs first so the
	roles exist before anything (Custom DocPerm, a future grant) references
	them.
	"""
	_seed_roles()
	setup_custom_fields()
	setup_optional_custom_fields()
	heal_v16_sidebar()


# --- v16 app-owned Sidebar (Q22, v1.14.0) -----------------------------------
#
# The standard Sidebar itself is a FILE: erpnext_ocr/sidebar/erpnext_ocr/erpnext_ocr.json.
# frappe 16 imports it during the schema-sync phase of migrate and keeps it past the
# orphan sweep (which only deletes standard Sidebars with no file). frappe 15 never walks
# a `sidebar` folder (model/sync.py IMPORTABLE_DOCTYPES has no sidebar), so the file is
# inert there. This hook does only the two tidy-ups a file cannot do, and is a no-op on v15.

SIDEBAR_NAME = "ERPNext OCR"
CONVERTED_SIDEBAR = "ERPNext OCR (Custom)"
GHOST_MODULE = "ERPNext OCR (Custom)"
_GHOST_CONTENT_DOCTYPES = ("Workspace", "DocType", "Report", "Page")


def heal_v16_sidebar() -> None:
	"""Idempotent v16 sidebar tidy-up. Never raises; no-op where there is no Sidebar doctype."""
	try:
		if not frappe.db.exists("DocType", "Sidebar"):
			return
		_restore_standard_sidebar()
		_neutralise_converted_sidebar()
		_delete_ghost_module()
	except Exception:
		frappe.log_error(title="ERPNext OCR sidebar tidy-up failed", message=frappe.get_traceback())


def _restore_standard_sidebar() -> None:
	"""If our standard row exists but lost `standard`/`app`/`module`, put them back.

	The file only re-imports when it is newer than the row, so an edited row would
	otherwise stay edited. Items and everything else are left alone. Written directly
	(not via save): a Sidebar save is developer-mode-only.
	"""
	row = frappe.db.get_value("Sidebar", SIDEBAR_NAME, ["standard", "app", "module"], as_dict=True)
	if not row:
		return
	want = {"standard": 1, "app": "erpocr_integration", "module": "ERPNext OCR"}
	changed = {k: v for k, v in want.items() if row.get(k) != v}
	if changed:
		frappe.db.set_value("Sidebar", SIDEBAR_NAME, changed, update_modified=False)


def _neutralise_converted_sidebar() -> None:
	"""The sidebar converted from an operator custom must not be standard or own an app."""
	row = frappe.db.get_value("Sidebar", CONVERTED_SIDEBAR, ["standard", "app"], as_dict=True)
	if row and (row.get("standard") or row.get("app")):
		frappe.db.set_value("Sidebar", CONVERTED_SIDEBAR, {"standard": 0, "app": None}, update_modified=False)


def _delete_ghost_module() -> None:
	"""Delete Module Def 'ERPNext OCR (Custom)' (made by the v16 conversion) when it is empty.

	Only when it is a custom module and nothing but the converted sidebar lives in it.
	Deleting a Module Def also deletes the Sidebars filed under it.
	"""
	module = frappe.db.get_value("Module Def", GHOST_MODULE, ["custom"], as_dict=True)
	if not module or not module.get("custom"):
		return
	for doctype in _GHOST_CONTENT_DOCTYPES:
		if frappe.db.exists(doctype, {"module": GHOST_MODULE}):
			return
	# Module Def.on_trash also deletes every Custom Sidebar (site or per-user
	# customisation) filed under the module: never destroy those.
	if frappe.db.exists("DocType", "Custom Sidebar") and frappe.db.exists(
		"Custom Sidebar", {"module": GHOST_MODULE}
	):
		return
	others = frappe.get_all(
		"Sidebar",
		filters={"module": GHOST_MODULE, "name": ["!=", CONVERTED_SIDEBAR]},
		pluck="name",
		order_by="name asc",
	)
	if others:
		return
	frappe.delete_doc("Module Def", GHOST_MODULE, force=True, ignore_permissions=True)


def _duplicate_bill_fields() -> list[dict]:
	"""Q20 (v1.13.0): the approval fields on Purchase Invoice.

	Plain fields only — NO Section/Column Break — chained after `bill_date`, so
	nothing of ours lands inside a stock section (portfolio layout tripwire).
	`no_copy` so an amended/duplicated PI never inherits an approval.
	"""
	gate = "eval:doc.custom_duplicate_bill_override"
	common = {"no_copy": 1}
	return [
		dict(
			common,
			fieldname="custom_duplicate_bill_override",
			label="Approve duplicate invoice number",
			fieldtype="Check",
			insert_after="bill_date",
			in_standard_filter=1,
		),
		dict(
			common,
			fieldname="custom_duplicate_bill_reason",
			label="Reason",
			fieldtype="Small Text",
			insert_after="custom_duplicate_bill_override",
			depends_on=gate,
			mandatory_depends_on=gate,
		),
		dict(
			common,
			fieldname="custom_duplicate_bill_approved_by",
			# The login, kept for audit but not shown: staff read the full name below.
			label="Approved By (login)",
			fieldtype="Link",
			options="User",
			insert_after="custom_duplicate_bill_reason",
			read_only=1,
			hidden=1,
			depends_on=gate,
		),
		dict(
			common,
			fieldname="custom_duplicate_bill_approved_by_name",
			label="Approved By",
			fieldtype="Data",
			insert_after="custom_duplicate_bill_approved_by",
			read_only=1,
			depends_on=gate,
		),
		dict(
			common,
			fieldname="custom_duplicate_bill_approved_at",
			label="Approved At",
			fieldtype="Datetime",
			insert_after="custom_duplicate_bill_approved_by_name",
			read_only=1,
			depends_on=gate,
		),
	]


def setup_custom_fields() -> None:
	"""Install Custom Fields on core ERPNext doctypes (always present — no gating).

	Back-links from the created accounting documents to their OCR staging record,
	so a user on a Purchase Invoice can click through to the OCR source (raw
	extraction, match state, retry). Targets are core doctypes and the link
	target (OCR Import) is this app's own doctype, so no feature-detection is
	needed. Idempotent via create_custom_fields.
	"""
	backlink = {
		"fieldname": "custom_ocr_import",
		"label": "OCR Import",
		"fieldtype": "Link",
		"options": "OCR Import",
		"insert_after": "bill_no",
		"read_only": 1,
		"no_copy": 1,
		"description": "OCR staging record this document was created from.",
	}
	create_custom_fields(
		{
			"Purchase Invoice": [dict(backlink), *_duplicate_bill_fields()],
			"Purchase Receipt": [dict(backlink, insert_after="supplier_delivery_note")],
			"Journal Entry": [dict(backlink, insert_after="cheque_no")],
		},
		ignore_validate=True,
	)


def _fleet_anchor() -> str | None:
	"""`insert_after` for `custom_ocr_section`: fleet's last field, `driver_name`.

	If Fleet Vehicle lacks it, return None (field is appended) and log; never crash.
	"""
	if frappe.get_meta("Fleet Vehicle").has_field("driver_name"):
		return "driver_name"
	frappe.log_error(
		title="OCR Fleet Vehicle anchor missing",
		message="Fleet Vehicle has no `driver_name`; custom_ocr_section left unanchored (appended).",
	)
	return None


def setup_optional_custom_fields() -> None:
	"""Install Custom Fields whose targets are owned by optional sibling apps.

	Each block is gated on the target doctype existing. Re-runnable; the underlying
	`create_custom_fields` call is itself idempotent (updates existing fields in
	place, never duplicates).

	The Fleet Vehicle-parented fields below were previously shipped as fixtures
	(fixtures/custom_field.json) — the exact anti-pattern this module's docstring
	warns about: fixture sync runs unconditionally and inserts Custom Fields whose
	parent doctype ("Fleet Vehicle") doesn't exist on sites without fleet_management,
	breaking a standalone install. Moved here (gated) in the 2026-07 roadmap build.
	"""
	if frappe.db.exists("DocType", "Fleet Vehicle"):
		create_custom_fields(
			{
				"OCR Import": [
					{
						"fieldname": "fleet_vehicle",
						"label": "Fleet Vehicle (optional)",
						"fieldtype": "Link",
						"options": "Fleet Vehicle",
						"insert_after": "supplier",
						"description": (
							"Tag if this invoice is a vehicle-specific expense (repairs, tyres, "
							"service, etc.). Flows through to the Purchase Invoice on creation so "
							"it appears in per-vehicle cost reports."
						),
					}
				],
				"Fleet Vehicle": [
					{
						"fieldname": "custom_ocr_section",
						"label": "OCR Fleet Slip Settings",
						"fieldtype": "Section Break",
						# Q19: was "wesbank_cost_code", removed by fleet_management 2026-03-06.
						# driver_name is the last field of fleet's last section.
						"insert_after": _fleet_anchor(),
						"collapsible": 1,
					},
					{
						"fieldname": "custom_fleet_card_provider",
						"label": "Fleet Card Provider",
						"fieldtype": "Link",
						"options": "Supplier",
						"insert_after": "custom_ocr_section",
						"description": (
							"Fleet card company (e.g., WesBank). If set, fleet slips create "
							"Purchase Invoices against this supplier."
						),
					},
					{
						"fieldname": "custom_fleet_control_account",
						"label": "Fleet Control Account",
						"fieldtype": "Link",
						"options": "Account",
						"insert_after": "custom_fleet_card_provider",
						"description": "Control/clearing account debited on fleet card Purchase Invoices",
					},
					{
						"fieldname": "custom_column_break_ocr",
						"fieldtype": "Column Break",
						"insert_after": "custom_fleet_control_account",
					},
					{
						"fieldname": "custom_cost_center",
						"label": "Cost Center",
						"fieldtype": "Link",
						"options": "Cost Center",
						"insert_after": "custom_column_break_ocr",
						"ignore_user_permissions": 1,
						"description": "Cost center for expense allocation on fleet slips for this vehicle",
					},
				],
			},
			ignore_validate=True,
		)
