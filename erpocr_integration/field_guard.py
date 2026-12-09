# Copyright (c) 2025, ERPNext OCR Integration Contributors
# For license information, please see license.txt

"""Guards for values that come from outside: OCR text and client saves (v1.14.5, security scan 2026-12-03).

- ``fit`` cuts an OCR-extracted value to its Data field length, so a long value
  cannot fail the save. Before this, a failed save put the raw value into an error
  message that Desk shows as HTML.
- ``refuse_client_changes`` stops a client save (Desk form, REST, set_value) from
  changing the fields that say where a record's file came from. A retry trusts
  those fields to fetch the file again.
"""

import frappe
from frappe import _

DATA_FIELD_LENGTH = 140

# Fields that only server code sets: the file's origin and the Drive bookkeeping.
# Server code writes them through insert, db_set/set_value, or save(ignore_permissions=True).
SERVER_OWNED_FIELDS = (
	"source_type",
	"source_filename",
	"drive_file_id",
	"drive_link",
	"drive_folder_path",
	"drive_retry_count",
	"email_message_id",
	"client_request_id",
)


def fit(value, length: int = DATA_FIELD_LENGTH) -> str:
	"""Return value as a string cut to length (None becomes "")."""
	if value is None:
		return ""
	return str(value)[:length]


def refuse_client_changes(doc) -> None:
	"""Throw if a client save changed a server-owned field on an existing record.

	Server code that saves through the document API passes ignore_permissions=True,
	which sets doc.flags.ignore_permissions. A Desk save, a REST PUT and
	frappe.client.set_value do not, so they cannot change these fields.
	"""
	if doc.is_new() or doc.flags.ignore_permissions:
		return
	before = doc.get_doc_before_save()
	if not before:
		return
	changed = [
		field
		for field in SERVER_OWNED_FIELDS
		if (getattr(doc, field, None) or None) != (before.get(field) or None)
	]
	if changed:
		frappe.throw(
			_("These fields are set by the system and cannot be changed: {0}").format(", ".join(changed)),
			frappe.PermissionError,
		)
