# Copyright (c) 2025, ERPNext OCR Integration Contributors
# For license information, please see license.txt

import frappe
from frappe import _

from erpocr_integration.field_guard import fit
from erpocr_integration.tasks.billing_alert import drive_give_back_fields

# Supported file types for upload (extension → MIME type for Gemini API)
SUPPORTED_FILE_TYPES = {
	".pdf": "application/pdf",
	".jpg": "image/jpeg",
	".jpeg": "image/jpeg",
	".png": "image/png",
}

# Magic byte signatures for file type validation
_MAGIC_BYTES = {
	"application/pdf": (b"%PDF-", 5),
	"image/jpeg": (b"\xff\xd8", 2),
	"image/png": (b"\x89PNG", 4),
}


def validate_file_magic_bytes(content: bytes, mime_type: str) -> bool:
	"""Check file content starts with the expected magic bytes for the given MIME type.

	Returns True if valid (or if MIME type has no known signature), False if mismatch.
	"""
	sig = _MAGIC_BYTES.get(mime_type)
	if not sig:
		return True
	magic, length = sig
	return content[:length] == magic


def is_image_decodable(content: bytes) -> bool:
	"""True if PIL can verify the image — the decode gate behind every image ingest.

	Magic bytes prove only the header. ``Image.verify()`` rejects a file that is
	not a real image (a non-image body, or garbage past a faked header) — the
	class that 500s inside PIL when Frappe later builds a thumbnail.

	We deliberately do NOT force a full pixel decode (``Image.load()``): Frappe
	globally sets ``ImageFile.LOAD_TRUNCATED_IMAGES = True``
	(frappe/core/doctype/file/file.py), so the platform intentionally TOLERATES a
	merely-truncated image — a photo that lost its tail in transit still attaches
	and renders, and does not 500. verify() matches that posture: it passes a
	truncated-but-openable image and rejects only the genuinely broken ones.
	(A bare-Pillow probe shows load() rejecting truncation, but that flag is False
	only outside the Frappe runtime — not in production.)

	Pillow ships with Frappe — no new dependency. Images only — callers must NOT
	pass PDFs (PIL won't raster them).
	"""
	from io import BytesIO

	from PIL import Image

	try:
		Image.open(BytesIO(content)).verify()
		return True
	except Exception:
		return False


@frappe.whitelist(methods=["POST"])
def upload_pdf():
	"""
	Upload PDF or image for Gemini OCR extraction.

	URL: /api/method/erpocr_integration.api.upload_pdf

	Expects multipart/form-data with 'file' field.
	Accepts PDF (.pdf), JPEG (.jpg/.jpeg), and PNG (.png) files.

	Returns:
		dict: {"ocr_import": name, "status": "processing"}
	"""
	# Validate user has permission (Accounts User or System Manager)
	if not frappe.has_permission("OCR Import", "create"):
		frappe.throw(_("You do not have permission to upload invoices"))

	# Per-user pending limit — prevents a single user from flooding the queue
	MAX_PENDING_PER_USER = 20
	user_pending = frappe.db.count(
		"OCR Import",
		filters={"status": "Pending", "uploaded_by": frappe.session.user},
	)
	if user_pending >= MAX_PENDING_PER_USER:
		frappe.throw(
			_(
				"You have {0} imports still processing. Please wait for them to complete before uploading more."
			).format(user_pending)
		)

	# Get uploaded file
	if not frappe.request or not frappe.request.files:
		frappe.throw(_("No file uploaded"))

	file = frappe.request.files.get("file")
	if not file:
		frappe.throw(_("No file found in request"))

	# Validate file type
	filename = file.filename
	file_ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
	mime_type = SUPPORTED_FILE_TYPES.get(file_ext)
	if not mime_type:
		supported = ", ".join(SUPPORTED_FILE_TYPES.keys())
		frappe.throw(_("Unsupported file type. Accepted formats: {0}").format(supported))

	# Validate file size (10MB max)
	file.seek(0, 2)  # Seek to end
	file_size = file.tell()
	file.seek(0)  # Reset to beginning

	max_size = 10 * 1024 * 1024  # 10MB
	if file_size > max_size:
		frappe.throw(
			_("File too large. Maximum size is 10MB. Your file is {0:.2f}MB").format(
				file_size / (1024 * 1024)
			)
		)

	# Read file content
	file_content = file.read()

	# Validate file magic bytes
	if not validate_file_magic_bytes(file_content, mime_type):
		frappe.throw(_("File content does not match its file type. The file may be corrupted."))

	# Decode-verify images (v1.8.0, Q7b) — magic bytes prove only the header;
	# an undecodable body would 500 later inside PIL. Same gate as
	# upload_fleet_slip. PDFs are not raster-decoded by PIL, so they skip this.
	if mime_type.startswith("image/") and not is_image_decodable(file_content):
		frappe.throw(_("That image couldn't be read — it may be corrupted. Please re-scan or re-export it."))

	# Get company from OCR Settings
	settings = frappe.get_single("OCR Settings")
	if not settings.default_company:
		frappe.throw(_("Please set Default Company in OCR Settings"))

	# Create placeholder OCR Import record
	ocr_import = frappe.get_doc(
		{
			"doctype": "OCR Import",
			"status": "Pending",
			"source_filename": filename,
			"source_type": "Gemini Manual Upload",
			"uploaded_by": frappe.session.user,
			"company": settings.default_company,
		}
	)
	ocr_import.insert(ignore_permissions=True)
	frappe.db.commit()

	# Save file as private attachment for retry capability
	frappe.get_doc(
		{
			"doctype": "File",
			"file_name": filename,
			"attached_to_doctype": "OCR Import",
			"attached_to_name": ocr_import.name,
			"content": file_content,
			"is_private": 1,
		}
	).insert(ignore_permissions=True)
	frappe.db.commit()

	# Enqueue background processing. Stagger is handled at ingestion callers
	# (Drive scan, email monitor) by sleeping between successive enqueues. The
	# 600s timeout covers extraction plus the worst-case retry shape in
	# gemini_extract._call_gemini_api (5 attempts, up to 225s of backoff +
	# 5 * 60s request timeouts).
	try:
		frappe.enqueue(
			"erpocr_integration.api.gemini_process",
			queue="long",
			timeout=600,
			pdf_content=file_content,
			filename=filename,
			ocr_import_name=ocr_import.name,
			source_type="Gemini Manual Upload",
			uploaded_by=frappe.session.user,
			mime_type=mime_type,
		)
	except Exception:
		# Enqueue failed — mark placeholder as Error so it doesn't sit as stale Pending
		frappe.db.set_value("OCR Import", ocr_import.name, "status", "Error")
		frappe.db.commit()
		frappe.log_error(
			title="OCR Upload Error",
			message=f"Failed to enqueue processing for {filename}\n{frappe.get_traceback()}",
		)
		frappe.throw(_("Failed to start processing. Please try again."))

	return {"ocr_import": ocr_import.name, "status": "processing"}


def gemini_process(
	pdf_content: bytes,
	filename: str,
	ocr_import_name: str,
	source_type: str = "Gemini Manual Upload",
	uploaded_by: str | None = None,
	mime_type: str = "application/pdf",
):
	"""
	Background job to process PDF/image via Gemini API and create OCR Import(s).

	Supports multi-invoice PDFs — creates one OCR Import per invoice found.
	The first invoice updates the existing placeholder record (ocr_import_name).
	Additional invoices create new OCR Import records.

	Args:
		pdf_content: Raw file bytes (PDF or image)
		filename: Original filename
		ocr_import_name: Name of the OCR Import record to update
		source_type: "Gemini Manual Upload", "Gemini Email", or "Gemini Drive Scan"
		uploaded_by: User who initiated the upload
		mime_type: MIME type for Gemini API (e.g., "application/pdf", "image/jpeg")
	"""
	# Run as the uploading user (not Administrator) for audit trail.
	# Individual calls use ignore_permissions where needed.
	frappe.set_user(uploaded_by or "Administrator")

	try:
		# Update status to "Extracting"
		frappe.db.set_value("OCR Import", ocr_import_name, "status", "Pending")
		frappe.db.commit()

		# Publish realtime update
		frappe.publish_realtime(
			event="ocr_extraction_progress",
			message={
				"ocr_import": ocr_import_name,
				"status": "Extracting",
				"message": "Calling Gemini API...",
			},
			user=uploaded_by,
		)

		# Call Gemini API — returns list of invoices (usually 1, but may be multiple)
		from erpocr_integration.tasks.gemini_extract import extract_invoice_data

		invoice_list = extract_invoice_data(pdf_content, filename, mime_type=mime_type)

		# Publish realtime update
		invoice_count = len(invoice_list)
		msg = "Matching suppliers and items..."
		if invoice_count > 1:
			msg = f"Found {invoice_count} invoices. Matching suppliers and items..."
		frappe.publish_realtime(
			event="ocr_extraction_progress",
			message={"ocr_import": ocr_import_name, "status": "Processing", "message": msg},
			user=uploaded_by,
		)

		settings = frappe.get_cached_doc("OCR Settings")

		# Drive: upload new file now, or defer move for scan files until after processing
		drive_result = {"file_id": None, "shareable_link": None, "folder_path": None}
		existing_drive_file_id = frappe.db.get_value("OCR Import", ocr_import_name, "drive_file_id")
		first_header = invoice_list[0].get("header_fields", {}) if invoice_list else {}

		if not existing_drive_file_id:
			# Upload new file to Drive (manual upload / email)
			try:
				from erpocr_integration.tasks.drive_integration import upload_invoice_to_drive

				drive_result = upload_invoice_to_drive(
					pdf_content=pdf_content,
					filename=filename,
					supplier_name=first_header.get("supplier_name", ""),
					invoice_date=first_header.get("invoice_date"),
				)
				if drive_result.get("file_id"):
					frappe.logger().info(f"Uploaded {filename} to Drive: {drive_result['folder_path']}")
			except Exception as e:
				frappe.log_error(
					title="Drive Upload Failed", message=f"Failed to upload {filename} to Drive: {e!s}"
				)
		else:
			# Drive scan: keep file_id reference, move to archive after processing succeeds
			drive_result = {"file_id": existing_drive_file_id, "shareable_link": None, "folder_path": None}

		# Process each invoice and collect all created OCR Import names
		placeholder_doc = frappe.get_doc("OCR Import", ocr_import_name)
		all_ocr_import_names = []
		# Snapshot of OUR matcher's pick per import, taken here (before
		# auto-draft runs below) — the fixed comparison point for the Jev
		# shadow trial (Q17). Threaded through to run_jev_shadow so a later
		# operator edit to the live fields never overwrites the snapshot.
		jev_matcher_snapshot: dict[str, dict] = {}
		for idx, extracted_data in enumerate(invoice_list):
			if idx == 0:
				ocr_import = placeholder_doc
			else:
				# Additional invoices create new records — copy source metadata
				ocr_import = frappe.get_doc(
					{
						"doctype": "OCR Import",
						"status": "Pending",
						"source_filename": filename,
						"source_type": source_type,
						"uploaded_by": uploaded_by or frappe.session.user,
						"company": settings.default_company,
						"email_message_id": placeholder_doc.email_message_id,
						"drive_file_id": placeholder_doc.drive_file_id,
						"drive_retry_count": placeholder_doc.drive_retry_count,
					}
				)

			_populate_ocr_import(ocr_import, extracted_data, settings, drive_result)
			_run_matching(ocr_import, extracted_data.get("header_fields", {}), settings)

			if idx == 0:
				ocr_import.save(ignore_permissions=True)
			else:
				ocr_import.insert(ignore_permissions=True)

			all_ocr_import_names.append(ocr_import.name)
			jev_matcher_snapshot[ocr_import.name] = {
				"supplier": ocr_import.supplier,
				"supplier_match_status": ocr_import.supplier_match_status,
			}

		frappe.db.commit()

		# Jev shadow trial (Q17, v1.12.0): enqueue ONE shadow job per created
		# import, independent of auto-draft (runs whether it's on or off) and
		# BEFORE it below, using the pre-auto-draft matcher snapshot captured
		# in the loop above. A disabled trial (the default) costs one settings
		# read and nothing else — jev_shadow.run_jev_shadow itself also checks
		# enable_jev_shadow, but skipping the enqueue loop entirely here avoids
		# even queuing dead jobs on every extraction at both sites.
		if getattr(settings, "enable_jev_shadow", 0):
			for doc_name in all_ocr_import_names:
				snapshot = jev_matcher_snapshot.get(doc_name, {})
				try:
					frappe.enqueue(
						"erpocr_integration.tasks.jev_shadow.run_jev_shadow",
						queue="short",
						ocr_import_name=doc_name,
						matcher_supplier=snapshot.get("supplier"),
						matcher_status=snapshot.get("supplier_match_status"),
					)
				except Exception:
					frappe.log_error(
						title="Jev Shadow Enqueue Failed",
						message=f"Failed to enqueue Jev shadow for {doc_name}\n{frappe.get_traceback()}",
					)

		# Drive scan: move file to archive AFTER successful processing
		if existing_drive_file_id:
			try:
				from erpocr_integration.tasks.drive_integration import move_file_to_archive

				drive_result = move_file_to_archive(
					file_id=existing_drive_file_id,
					supplier_name=first_header.get("supplier_name", ""),
					invoice_date=first_header.get("invoice_date"),
				)
				if drive_result.get("folder_path"):
					frappe.logger().info(f"Moved {filename} to Drive archive: {drive_result['folder_path']}")
					# Update all OCR Imports from this PDF with archive info
					for doc_name in frappe.get_all(
						"OCR Import",
						filters={"drive_file_id": existing_drive_file_id},
						pluck="name",
						ignore_permissions=True,
					):
						frappe.db.set_value(
							"OCR Import",
							doc_name,
							{
								# A cross-drive move returns the archive copy's ID (v1.14.6).
								"drive_file_id": drive_result.get("file_id") or existing_drive_file_id,
								"drive_link": drive_result.get("shareable_link"),
								"drive_folder_path": drive_result.get("folder_path"),
							},
						)
					frappe.db.commit()
			except Exception as e:
				frappe.log_error(
					title="Drive Move Failed", message=f"Failed to move {filename} to archive: {e!s}"
				)

		# Auto-draft: attempt to create documents for high-confidence records
		if getattr(settings, "enable_auto_draft", 0):
			from erpocr_integration.tasks.auto_draft import attempt_auto_draft

			for doc_name in all_ocr_import_names:
				try:
					ocr_doc = frappe.get_doc("OCR Import", doc_name)
					attempt_auto_draft(ocr_doc, settings)
				except Exception:
					frappe.log_error(
						title="Auto-Draft Error",
						message=f"Auto-draft failed for {doc_name}\n{frappe.get_traceback()}",
					)
			# Persist auto-draft work — the trailing notification below must not
			# be able to roll back created drafts via the except handler.
			frappe.db.commit()  # nosemgrep

		# Publish realtime update. Best-effort: everything real is committed by
		# now, so a notification failure must NOT reach the except handler —
		# that would roll back nothing but still mark a successful run Error.
		try:
			ocr_import_first = frappe.get_doc("OCR Import", ocr_import_name)
			if getattr(ocr_import_first, "auto_drafted", 0):
				msg = "Auto-drafted! Document created automatically. Please review and submit."
				if invoice_count > 1:
					msg = f"{invoice_count} invoices extracted. High-confidence records auto-drafted."
			else:
				msg = "Extraction complete! Please review and confirm matches."
				if invoice_count > 1:
					msg = f"Extraction complete! {invoice_count} invoices created. Please review."
			frappe.publish_realtime(
				event="ocr_extraction_progress",
				message={
					"ocr_import": ocr_import_name,
					"status": ocr_import_first.status,
					"message": msg,
				},
				user=uploaded_by,
			)
		except Exception:
			frappe.log_error(
				title="OCR Notification Error",
				message=f"Post-extraction notify failed for {ocr_import_name}\n{frappe.get_traceback()}",
			)

	except Exception as e:
		# Roll back the open transaction FIRST. The multi-invoice loop saves the
		# placeholder and inserts additional OCR Imports into one transaction with
		# a single commit after the loop — without this rollback, a failure on
		# invoice N would let the Error-status commit below flush invoices 1..N-1
		# as committed orphans (never archived, dedup-skipped forever, and
		# auto-draftable from a "failed" extraction).
		frappe.db.rollback()  # nosemgrep

		# Update status to Error
		try:
			# Billing failures must not use up the Drive retry cap; the given-back
			# count is written WITH the Error status in one set_value + one commit.
			give_back = drive_give_back_fields(e, "OCR Import", ocr_import_name)
			error_log = frappe.log_error(
				title="OCR Integration Error",
				message=f"Gemini extraction failed for {filename}\n{frappe.get_traceback()}",
			)
			frappe.db.set_value(
				"OCR Import",
				ocr_import_name,
				{"status": "Error", "error_log": error_log.name, **give_back},
			)
			frappe.db.commit()

			# Publish realtime update
			frappe.publish_realtime(
				event="ocr_extraction_progress",
				message={
					"ocr_import": ocr_import_name,
					"status": "Error",
					# Fixed text: the exception can carry OCR text and the form shows this
					# as HTML (security scan 2026-12-03, F2). The detail is in the Error Log.
					"message": "Extraction failed. See the Error Log for details.",
				},
				user=uploaded_by,
			)
		except Exception:
			# Even error handling failed
			frappe.log_error(title="OCR Integration Critical Error", message=frappe.get_traceback())


def _select_tax_template(settings, subtotal: float, tax_amount: float):
	"""Pick the tax template for an extracted invoice.

	- No tax → non_vat_tax_template.
	- Tax present → default (percentage) VAT template, UNLESS an
	  `import_tax_template` is configured and the extracted tax is far from what
	  the default template's percentage rows would compute on the subtotal.
	  Customs brokers (Cargo Compass) bill import VAT as an **Actual** amount
	  unrelated to 15% of their own service charges — observed on prod at
	  7.5x-111% of subtotal vs the expected ~15% — so a large deviation means
	  Actual import VAT and the Actual-charge import template is the right one
	  (create_purchase_invoice injects the extracted amount into its Actual row).

	- The company is not VAT-registered (`company_not_vat_registered`) → none.

	Fails safe: any lookup/shape problem falls back to the default template
	(pre-existing behavior).
	"""
	if getattr(settings, "company_not_vat_registered", 0):
		return None  # VAT is booked into the lines, never as a tax row
	if tax_amount <= 0:
		return settings.non_vat_tax_template

	default_template = settings.default_tax_template
	import_template = getattr(settings, "import_tax_template", None)
	if not import_template or not default_template or subtotal <= 0:
		return default_template

	try:
		template = frappe.get_cached_doc("Purchase Taxes and Charges Template", default_template)
		# Net percentage anchor: Deduct rows subtract (a template with e.g.
		# VAT 15% Add + withholding 15% Deduct nets 0% — summing both to 30%
		# would misroute every ordinary invoice to the import template).
		total_rate = sum(
			float(row.rate or 0) * (-1 if row.add_deduct_tax == "Deduct" else 1)
			for row in template.taxes
			if float(row.rate or 0) > 0
		)
	except Exception:
		return default_template

	if total_rate <= 0:
		return default_template

	expected = subtotal * total_rate / 100.0
	# 25% relative tolerance: OCR noise on a genuine percentage-VAT invoice
	# stays on the default template; import VAT trips it by an order of magnitude.
	if abs(tax_amount - expected) > 0.25 * max(tax_amount, expected):
		return import_template

	return default_template


def _populate_ocr_import(ocr_import, extracted_data: dict, settings, drive_result: dict):
	"""Populate an OCR Import record with extracted invoice data and Drive info."""
	header_fields = extracted_data.get("header_fields", {})
	line_items = extracted_data.get("line_items", [])

	ocr_import.extraction_time = extracted_data.get("extraction_time", 0.0)
	ocr_import.supplier_name_ocr = fit(header_fields.get("supplier_name", ""))
	ocr_import.supplier_tax_id = fit(header_fields.get("supplier_tax_id", ""))
	ocr_import.invoice_number = fit(header_fields.get("invoice_number", ""))
	ocr_import.invoice_date = header_fields.get("invoice_date")
	ocr_import.due_date = header_fields.get("due_date")
	ocr_import.subtotal = header_fields.get("subtotal", 0.0)
	ocr_import.tax_amount = header_fields.get("tax_amount", 0.0)
	ocr_import.total_amount = header_fields.get("total_amount", 0.0)
	ocr_import.currency = header_fields.get("currency", "")
	try:
		raw_confidence = float(header_fields.get("confidence") or 0.0)
	except (ValueError, TypeError):
		raw_confidence = 0.0
	ocr_import.confidence = max(0.0, min(100.0, raw_confidence * 100))  # Clamp to 0-100
	ocr_import.raw_payload = extracted_data.get("raw_response", "")

	# Auto-set tax template based on whether tax was detected (and, for
	# customs/import invoices, whether the tax looks like an Actual amount
	# rather than a percentage of the subtotal — see _select_tax_template).
	tax_amount = float(header_fields.get("tax_amount") or 0)
	subtotal = float(header_fields.get("subtotal") or 0)
	ocr_import.tax_template = _select_tax_template(settings, subtotal, tax_amount)

	# Add line items
	ocr_import.items = []
	for line in line_items:
		description = line.get("description", "")
		product_code = line.get("product_code", "")
		ocr_import.append(
			"items",
			{
				"description_ocr": description,
				"product_code": fit(product_code),
				"item_name": fit(description),
				"qty": line.get("quantity", 1.0),
				"rate": line.get("unit_price", 0.0),
				"discount_percentage": line.get("discount_percentage") or 0.0,
				"amount": line.get("amount", 0.0),
				"match_status": "Unmatched",
			},
		)

	# Drive info (shared across all invoices from same PDF)
	if drive_result.get("file_id"):
		ocr_import.drive_file_id = drive_result["file_id"]
		ocr_import.drive_link = drive_result["shareable_link"]
		ocr_import.drive_folder_path = drive_result["folder_path"]


def _run_matching(ocr_import, header_fields: dict, settings):
	"""Run supplier and item matching on an OCR Import record.

	Item matching pipeline (precedence order; v1.8.0 split the alias tier):
	  1. `match_item_by_supplier_part` — Item Supplier lookup (supplier, product_code)
	  2. `match_item` — supplier-scoped alias → global alias → Item.item_name /
	     Item.name exact match on description (Q7c: a supplier-scoped alias
	     beats the global one; every pre-v1.8.0 alias stays global)
	  3. `match_service_item` — pattern-based service mapping
	  4. `match_item_fuzzy` — difflib similarity on description
	  5. `default_item` fallback — set in OCR Settings, status "Suggested"
	"""
	from erpocr_integration.tasks.matching import (
		match_item,
		match_item_by_supplier_part,
		match_item_fuzzy,
		match_service_item,
		match_supplier,
		match_supplier_fuzzy,
	)

	fuzzy_threshold = settings.matching_threshold or 80
	default_item = (settings.get("default_item") or "").strip()

	# Supplier matching
	if ocr_import.supplier_name_ocr:
		matched_supplier, match_status = match_supplier(ocr_import.supplier_name_ocr)
		if matched_supplier:
			ocr_import.supplier = matched_supplier
			ocr_import.supplier_match_status = match_status
		else:
			# Fuzzy fallback for supplier
			fuzzy_supplier, fuzzy_status, _score = match_supplier_fuzzy(
				ocr_import.supplier_name_ocr, fuzzy_threshold
			)
			if fuzzy_supplier:
				ocr_import.supplier = fuzzy_supplier
				ocr_import.supplier_match_status = fuzzy_status  # "Suggested"
			else:
				ocr_import.supplier = ""
				ocr_import.supplier_match_status = "Unmatched"
	else:
		ocr_import.supplier = ""
		ocr_import.supplier_match_status = "Unmatched"

	# Item matching for each line
	for item in ocr_import.items:
		matched_item, match_status = None, "Unmatched"

		# Tier 1: Item Supplier lookup (supplier, product_code) → item_code.
		# Highest precision: supplier-scoped, deterministic. Runs first so a
		# correct supplier-product mapping isn't shadowed by a global (non
		# supplier-scoped) description alias from OCR Item Alias.
		# Auto-populated as users confirm matches (see _enqueue_item_supplier_learning).
		if ocr_import.supplier and item.product_code:
			supplier_part_item, supplier_part_status = match_item_by_supplier_part(
				ocr_import.supplier, item.product_code, supplier_status=ocr_import.supplier_match_status
			)
			if supplier_part_item:
				matched_item = supplier_part_item
				# "Auto Matched", or capped to "Suggested" if the supplier itself
				# is a fuzzy guess (Q10 — confidence is the min of the chain).
				match_status = supplier_part_status

		# Tier 2: alias (supplier-scoped beats global) / exact name / exact item_code
		if not matched_item and item.description_ocr:
			matched_item, match_status = match_item(
				item.description_ocr,
				supplier=ocr_import.supplier,
				supplier_status=ocr_import.supplier_match_status,
			)

		# Tier 3: service mapping (pattern → item + name + GL + CC)
		if not matched_item and item.description_ocr:
			service_match = match_service_item(
				item.description_ocr, company=ocr_import.company, supplier=ocr_import.supplier
			)
			if service_match:
				matched_item = service_match["item_code"]
				match_status = service_match["match_status"]
				item.expense_account = service_match.get("expense_account")
				item.cost_center = service_match.get("cost_center")
				if service_match.get("item_name"):
					item.item_name = service_match["item_name"]

		# Tier 4: fuzzy on description (alias pool scoped: global + this supplier)
		if not matched_item and item.description_ocr:
			fuzzy_item, fuzzy_status, _score = match_item_fuzzy(
				item.description_ocr, fuzzy_threshold, supplier=ocr_import.supplier
			)
			if fuzzy_item:
				matched_item = fuzzy_item
				match_status = fuzzy_status  # "Suggested"

		# Tier 5: default_item fallback — only fires if explicitly configured.
		# Status "Suggested" so user still confirms (and so auto_draft skips it).
		if not matched_item and default_item:
			matched_item = default_item
			match_status = "Suggested"

		if matched_item:
			item.item_code = matched_item
			item.match_status = match_status

			# Even when item matched via alias/fuzzy, check service mapping for accounting fields
			if not item.expense_account and item.description_ocr:
				service_match = match_service_item(
					item.description_ocr, company=ocr_import.company, supplier=ocr_import.supplier
				)
				if service_match:
					item.expense_account = service_match.get("expense_account")
					item.cost_center = service_match.get("cost_center")
					if service_match.get("item_name"):
						item.item_name = service_match["item_name"]
		else:
			item.match_status = "Unmatched"

	# document_type left blank — user selects before creating document


@frappe.whitelist(methods=["POST"])
def retry_gemini_extraction(ocr_import: str):
	"""
	Retry Gemini extraction for a failed OCR Import.

	Args:
		ocr_import: Name of the OCR Import record
	"""
	if not frappe.has_permission("OCR Import", "write", ocr_import):
		frappe.throw(_("You do not have permission to retry this extraction"))

	# Per-user pending limit — same guard as upload_pdf()
	MAX_PENDING_PER_USER = 20
	user_pending = frappe.db.count(
		"OCR Import",
		filters={"status": "Pending", "uploaded_by": frappe.session.user},
	)
	if user_pending >= MAX_PENDING_PER_USER:
		frappe.throw(
			_(
				"You have {0} imports still processing. Please wait for them to complete before retrying."
			).format(user_pending)
		)

	ocr_import_doc = frappe.get_doc("OCR Import", ocr_import)

	# v1.10.2 (E): admin-only re-extraction migration tool, not an operator
	# workflow. Error stays open to everyone — today's behaviour, unchanged.
	# Needs Review / Matched additionally require System Manager: re-running
	# the same model over the same image with the same schema mostly
	# reproduces the same wrong answer AND discards any operator corrections
	# already made (qty/rate/amount edits are all editable in the grid) — the
	# genuinely useful case is pulling already-captured records onto a NEW
	# extraction after a schema/prompt change (exactly this release), which is
	# an admin migration action, not something every OCR Manager should reach
	# for on a routine mis-match.
	if ocr_import_doc.status == "Error":
		pass
	elif ocr_import_doc.status in ("Needs Review", "Matched"):
		if "System Manager" not in frappe.get_roles(frappe.session.user):
			frappe.throw(_("Only a System Manager can re-extract a record that is not in Error status."))
	else:
		frappe.throw(_("Can only retry failed, Needs Review, or Matched extractions"))

	# Refuse once a document has been created from this import — Unlink & Reset
	# comes first. Checked on the fields directly (not just status) for defence
	# in depth: status alone could theoretically lag a stale link. getattr
	# guards test doubles / any doc shape that predates these fields.
	if (
		getattr(ocr_import_doc, "purchase_invoice", None)
		or getattr(ocr_import_doc, "purchase_receipt", None)
		or getattr(ocr_import_doc, "journal_entry", None)
	):
		frappe.throw(
			_(
				"Cannot re-extract — a document has already been created from this "
				"import. Unlink & Reset it first."
			)
		)

	if ocr_import_doc.source_type not in ("Gemini Manual Upload", "Gemini Email", "Gemini Drive Scan"):
		frappe.throw(_("Can only retry Gemini extractions"))

	# Get file content: try Drive first, then local attachment
	pdf_content = None

	if ocr_import_doc.drive_file_id:
		from erpocr_integration.tasks.drive_integration import download_file_from_drive

		pdf_content = download_file_from_drive(ocr_import_doc.drive_file_id)

	if not pdf_content:
		# Try reading from attached file
		attached = frappe.get_all(
			"File",
			filters={
				"attached_to_doctype": "OCR Import",
				"attached_to_name": ocr_import_doc.name,
			},
			fields=["name", "file_url"],
			limit=1,
			order_by="creation desc",
		)
		if attached:
			file_doc = frappe.get_doc("File", attached[0].name)
			pdf_content = file_doc.get_content()

	if not pdf_content:
		frappe.throw(_("Original file not available. Please re-upload the file."))

	# Determine MIME type from original filename
	source_filename = ocr_import_doc.source_filename or ""
	file_ext = ("." + source_filename.rsplit(".", 1)[-1].lower()) if "." in source_filename else ""
	file_mime_type = SUPPORTED_FILE_TYPES.get(file_ext, "application/pdf")

	# Reset status and clear stale links from previous run so re-extraction
	# starts clean (prevents stale supplier/item matches from persisting).
	ocr_import_doc.db_set(
		{
			"status": "Pending",
			"supplier": "",
			"supplier_match_status": "",
			"purchase_order": "",
			"purchase_receipt_link": "",
			"document_type": "",
		}
	)
	frappe.db.delete("OCR Import Item", {"parent": ocr_import_doc.name})
	frappe.db.commit()

	# Re-enqueue extraction (single file — no stagger needed)
	try:
		frappe.enqueue(
			"erpocr_integration.api.gemini_process",
			queue="long",
			timeout=600,
			pdf_content=pdf_content,
			filename=ocr_import_doc.source_filename,
			ocr_import_name=ocr_import_doc.name,
			source_type=ocr_import_doc.source_type,
			uploaded_by=frappe.session.user,
			mime_type=file_mime_type,
		)
	except Exception:
		# Enqueue failed — revert to Error so it doesn't sit as stale Pending
		ocr_import_doc.db_set("status", "Error")
		frappe.db.commit()
		frappe.log_error(
			title="OCR Retry Enqueue Error",
			message=f"Failed to enqueue retry for {ocr_import_doc.name}\n{frappe.get_traceback()}",
		)
		frappe.throw(_("Failed to start retry. Please try again."))

	return {"message": _("Retry queued. The extraction will run in the background.")}


def update_ocr_import_on_submit(doc, method):
	"""Hook: when a PI/PR/JE is submitted, mark the linked OCR Import as Completed.

	Also runs submit-time learning (v1.11.0, Fix A / Q18): the submitted
	document is the strongest human-validated signal available — stronger than
	an operator accepting a pre-filled "Suggested" match without ever touching
	it, which `OCRImport.on_update`'s Confirmed-only gate never sees (that hole
	is why the same printed supplier name kept returning "Suggested" forever).
	See `_learn_from_submitted_document`.
	"""
	field_map = {
		"Purchase Invoice": "purchase_invoice",
		"Purchase Receipt": "purchase_receipt",
		"Journal Entry": "journal_entry",
	}
	field = field_map.get(doc.doctype)
	if not field:
		return

	ocr_imports = frappe.get_all(
		"OCR Import",
		filters={field: doc.name, "status": "Draft Created"},
		pluck="name",
	)
	for idx, name in enumerate(ocr_imports):
		frappe.db.set_value("OCR Import", name, "status", "Completed")

		# Isolation (Fix A point 3; savepoint added on review): learning must
		# never block or fail the submit, AND a partial learning write (e.g.
		# the supplier upsert succeeds, the item upsert then raises) must not
		# ship an inconsistent alias/mapping row when the caller's outer
		# transaction commits. Per-import savepoint AFTER the status write
		# above — same pattern as fleet_api.bulk_mark_recorded /
		# tasks/auto_record.py (grep `savepoint`) — so a learning failure
		# rolls back only the learning writes, never the Completed status.
		# No frappe.db.commit() here — the caller's transaction owns that.
		# The savepoint NAME is interpolated unquoted into `SAVEPOINT <name>` by
		# frappe.db.savepoint — a record name like OCR-IMP-00957 is a MariaDB syntax
		# error that aborts the whole submit (bench-caught 2026-09-19; the mock
		# could not see it). Use the loop index, never a document name.
		# Doctype tag keeps PI and PR learning savepoints distinct if both hooks
		# ever run in one transaction (a reused name replaces the older marker).
		savepoint = f"ocr_submit_learning_{'pr' if doc.doctype == 'Purchase Receipt' else 'pi'}_{idx}"
		frappe.db.savepoint(savepoint)
		try:
			_learn_from_submitted_document(doc, name)
		except Exception:
			frappe.db.rollback(save_point=savepoint)
			frappe.clear_messages()
			frappe.log_error(
				title="OCR Submit Learning Failed",
				message=(f"OCR Import {name} / {doc.doctype} {doc.name}\n{frappe.get_traceback()}"),
			)


def _learn_from_submitted_document(doc, ocr_import_name):
	"""Learn supplier + item mappings from a submitted PI/PR (v1.11.0, Fix A / Q18).

	`OCRImport.on_update` only learns when the OPERATOR explicitly changes a
	field to "Confirmed" — an operator who accepts a correct pre-filled fuzzy
	("Suggested") match without touching it teaches nothing, so the same
	printed name/description returns "Suggested" forever. The submitted
	document is the strongest signal available: whatever supplier/item ended
	up on it is what the human validated, Suggested or not.

	Journal Entry has neither `supplier` nor comparable `items` — the
	`field_map` in `update_ocr_import_on_submit` already routes it here only
	for the status update; this function is a deliberate no-op for it (and for
	any doctype without a resolvable `supplier`).
	"""
	if doc.doctype not in ("Purchase Invoice", "Purchase Receipt"):
		return

	supplier = (getattr(doc, "supplier", None) or "").strip()
	if not supplier:
		return

	from erpocr_integration.erpnext_ocr.doctype.ocr_import.ocr_import import (
		_upsert_item_alias,
		_upsert_service_mapping,
		_upsert_supplier_alias,
	)

	ocr_import = frappe.get_doc("OCR Import", ocr_import_name)

	# Auto-drafted records never reach a "Suggested" match — auto_draft only
	# fires on high-confidence (Auto Matched/Confirmed) supplier + every item
	# (see tasks/auto_draft._is_high_confidence), so there is nothing this
	# function could learn from that on_update/tier matching didn't already
	# capture. Skipping here makes "unattended creation never trains aliases"
	# an explicit, testable rule rather than an accident of the confidence
	# gate (review item, v1.11.0).
	if getattr(ocr_import, "auto_drafted", None):
		return

	# 1. Supplier alias — only when the record's OWN supplier match wasn't
	# already a strong signal: "Auto Matched" means an alias/exact match
	# already produced it (nothing new to learn), "Confirmed" means on_update
	# already saved it (would just re-write the same row). Anything weaker
	# (Suggested / Unmatched / blank) means the operator accepted or picked a
	# supplier that on_update never learned from.
	ocr_supplier_name = (ocr_import.supplier_name_ocr or "").strip()
	if ocr_supplier_name and ocr_import.supplier_match_status not in ("Auto Matched", "Confirmed"):
		_upsert_supplier_alias(ocr_supplier_name, supplier)

	# 2. Item rows — only "Suggested" rows (Auto Matched/Confirmed already
	# learned; Unmatched carries no item_code signal to learn FROM on this OCR
	# row, so it's out of scope here — see kickoff spec). Skip the OCR Settings
	# lookup entirely when there are no rows to evaluate.
	default_item = ""
	if ocr_import.items:
		default_item = (frappe.get_cached_doc("OCR Settings").get("default_item") or "").strip()

	# Build a description -> line map + a count map on the SUBMITTED doc, and a
	# count map on the OCR Import's own rows. A description that appears more
	# than once on either side is ambiguous — which submitted line corresponds
	# to which OCR row can't be determined — so both counts must be exactly 1.
	doc_desc_counts: dict[str, int] = {}
	doc_lines_by_desc: dict[str, object] = {}
	for line in doc.items:
		desc = (getattr(line, "description", None) or "").strip()
		if not desc:
			continue
		doc_desc_counts[desc] = doc_desc_counts.get(desc, 0) + 1
		doc_lines_by_desc.setdefault(desc, line)

	ocr_desc_counts: dict[str, int] = {}
	for row in ocr_import.items:
		desc = (row.description_ocr or "").strip()
		if not desc:
			continue
		ocr_desc_counts[desc] = ocr_desc_counts.get(desc, 0) + 1

	for row in ocr_import.items:
		if row.match_status != "Suggested":
			continue
		desc = (row.description_ocr or "").strip()
		if not desc:
			continue
		if ocr_desc_counts.get(desc, 0) != 1:
			continue  # duplicated among this OCR Import's own rows — ambiguous
		if doc_desc_counts.get(desc, 0) != 1:
			continue  # 0 or >1 matching lines on the submitted doc — ambiguous/no match

		line = doc_lines_by_desc[desc]
		line_item_code = (getattr(line, "item_code", None) or "").strip()
		if not line_item_code:
			continue

		line_expense_account = getattr(line, "expense_account", None)
		line_cost_center = getattr(line, "cost_center", None)

		if line_item_code == default_item:
			# Catch-all item: a description->item alias is useless (the item is
			# always the default). But the GL coding IS worth learning — same
			# rule as on_update's default-item branch.
			if line_expense_account:
				_upsert_service_mapping(
					desc,
					supplier,
					line_item_code,
					getattr(line, "item_name", None),
					line_expense_account,
					line_cost_center,
					doc.company,
				)
			continue

		_upsert_item_alias(desc, supplier, line_item_code, allow_update=True)
		if line_expense_account:
			_upsert_service_mapping(
				desc,
				supplier,
				line_item_code,
				getattr(line, "item_name", None),
				line_expense_account,
				line_cost_center,
				doc.company,
			)


def update_ocr_import_on_cancel(doc, method):
	"""Hook: when a PI/PR/JE is cancelled, clear the link and recompute OCR Import status.

	Clearing the link (not just reverting status) avoids a dead-end where the OCR Import
	is stuck in 'Draft Created' pointing to a cancelled document that can't be unlinked
	or recreated from.

	Status is recomputed via _update_status() (triggered by save) so it returns to the
	correct state (Matched or Needs Review) based on actual supplier/item match state.
	"""
	field_map = {
		"Purchase Invoice": "purchase_invoice",
		"Purchase Receipt": "purchase_receipt",
		"Journal Entry": "journal_entry",
	}
	field = field_map.get(doc.doctype)
	if not field:
		return

	ocr_imports = frappe.get_all(
		"OCR Import",
		filters={field: doc.name, "status": "Completed"},
		pluck="name",
	)
	for name in ocr_imports:
		ocr_doc = frappe.get_doc("OCR Import", name)
		ocr_doc.set(field, "")
		ocr_doc.document_type = ""
		ocr_doc.status = "Pending"  # neutral — _update_status() will recompute on save
		ocr_doc.save(ignore_permissions=True)


@frappe.whitelist()
def check_duplicates(ocr_import):
	"""Return potential duplicates for the given OCR Import.

	Matches on:
	  1. Another OCR Import with same invoice_number + supplier_name_ocr
	  2. Another OCR Import with same source_filename
	  3. Existing Purchase Invoice with same bill_no + supplier (matched)

	Excludes the record itself and OCR Imports with status "Error".
	Each returned row includes a "doctype" field so the client can build
	the correct link ("OCR Import" or "Purchase Invoice").
	"""
	if not frappe.has_permission("OCR Import", "read", ocr_import):
		frappe.throw(_("You don't have permission to view this record."))

	doc = frappe.get_cached_doc("OCR Import", ocr_import)
	duplicates = {}  # (doctype, name) → record dict

	# Check 1: same invoice_number + supplier_name_ocr
	inv_num = (doc.invoice_number or "").strip()
	supplier_ocr = (doc.supplier_name_ocr or "").strip()
	if inv_num and supplier_ocr:
		for row in frappe.get_list(
			"OCR Import",
			filters={
				"name": ["!=", ocr_import],
				"status": ["!=", "Error"],
				"invoice_number": inv_num,
				"supplier_name_ocr": supplier_ocr,
			},
			fields=["name", "status", "creation", "source_type", "invoice_number"],
			limit_page_length=10,
			order_by="creation desc",
		):
			row["doctype"] = "OCR Import"
			row["match_reason"] = "Same invoice number"
			duplicates[("OCR Import", row["name"])] = row

	# Check 2: same source_filename
	filename = (doc.source_filename or "").strip()
	if filename:
		for row in frappe.get_list(
			"OCR Import",
			filters={
				"name": ["!=", ocr_import],
				"status": ["!=", "Error"],
				"source_filename": filename,
			},
			fields=["name", "status", "creation", "source_type", "invoice_number"],
			limit_page_length=10,
			order_by="creation desc",
		):
			key = ("OCR Import", row["name"])
			if key not in duplicates:
				row["doctype"] = "OCR Import"
				row["match_reason"] = "Same filename"
				duplicates[key] = row

	# Check 3: existing Purchase Invoice with same bill_no + matched supplier.
	# Requires the supplier to be matched so we don't cross-match bill_no
	# across different suppliers (e.g., "INV-001" is extremely common).
	# Scoped to the OCR Import's company to avoid cross-company false positives
	# in shared-supplier setups, and excludes the PI that this OCR Import has
	# already produced (that's the expected linked document, not a duplicate).
	supplier = (getattr(doc, "supplier", None) or "").strip()
	if inv_num and supplier:
		pi_filters = {"bill_no": inv_num, "supplier": supplier}
		company = (getattr(doc, "company", None) or "").strip()
		if company:
			pi_filters["company"] = company
		own_pi = (getattr(doc, "purchase_invoice", None) or "").strip()
		if own_pi:
			pi_filters["name"] = ["!=", own_pi]
		for row in frappe.get_list(
			"Purchase Invoice",
			filters=pi_filters,
			fields=["name", "docstatus", "creation", "bill_no", "supplier"],
			limit_page_length=10,
			order_by="creation desc",
		):
			# Translate docstatus to a readable status string for the banner
			row["status"] = {0: "Draft", 1: "Submitted", 2: "Cancelled"}.get(row.get("docstatus"), "")
			row["doctype"] = "Purchase Invoice"
			row["source_type"] = ""
			row["invoice_number"] = row.pop("bill_no", "") or ""
			row["match_reason"] = "Existing Purchase Invoice"
			duplicates[("Purchase Invoice", row["name"])] = row

	return list(duplicates.values())


@frappe.whitelist()
def get_open_purchase_orders(supplier, company):
	"""Return open Purchase Orders for a given supplier and company."""
	if not frappe.has_permission("Purchase Order", "read"):
		frappe.throw(_("You don't have permission to view Purchase Orders."))

	# Use get_list (not get_all) to respect user-permission restrictions
	return frappe.get_list(
		"Purchase Order",
		filters={
			"supplier": supplier,
			"company": company,
			"docstatus": 1,
			"status": ["in", ["To Receive and Bill", "To Receive", "To Bill"]],
		},
		fields=["name", "transaction_date", "grand_total", "status"],
		order_by="transaction_date desc",
		limit_page_length=20,
	)


@frappe.whitelist()
def get_purchase_receipts_for_po(purchase_order):
	"""Return Purchase Receipts that have items linked to the given PO.

	The PO reference lives on PR child rows (Purchase Receipt Item.purchase_order),
	not the PR header, so a plain Link filter won't work.
	"""
	if not frappe.has_permission("Purchase Order", "read"):
		frappe.throw(_("You don't have permission to view Purchase Orders."))
	if not frappe.has_permission("Purchase Order", "read", purchase_order):
		frappe.throw(_("You don't have permission to access this Purchase Order."))
	if not frappe.has_permission("Purchase Receipt", "read"):
		frappe.throw(_("You don't have permission to view Purchase Receipts."))

	pr_names = frappe.db.sql(
		"""
		SELECT DISTINCT pri.parent
		FROM `tabPurchase Receipt Item` pri
		INNER JOIN `tabPurchase Receipt` pr ON pr.name = pri.parent
		WHERE pri.purchase_order = %s
		  AND pr.docstatus = 1
		""",
		purchase_order,
		as_list=True,
	)

	if not pr_names:
		return []

	# Use get_list (not get_all) to respect user-permission restrictions
	pr_name_list = [r[0] for r in pr_names]
	return frappe.get_list(
		"Purchase Receipt",
		filters={"name": ["in", pr_name_list]},
		fields=["name", "posting_date", "status"],
		order_by="posting_date desc",
	)


@frappe.whitelist()
def purchase_receipt_link_query(doctype, txt, searchfield, start, page_len, filters):
	"""Frappe Link query for purchase_receipt_link field.

	Returns PRs linked to the selected PO. Required signature for set_query().
	Enforces read permission on both Purchase Receipt and Purchase Order,
	and scopes results to the PO's company. Per-document permission filtering
	ensures user-permission restrictions are respected.
	"""
	if not frappe.has_permission("Purchase Receipt", "read"):
		return []
	if not frappe.has_permission("Purchase Order", "read"):
		return []

	purchase_order = filters.get("purchase_order") if filters else None
	if not purchase_order:
		return []

	# Verify user can access this specific PO
	if not frappe.has_permission("Purchase Order", "read", purchase_order):
		return []

	# Scope to the PO's company to prevent cross-company enumeration
	po_company = frappe.db.get_value("Purchase Order", purchase_order, "company")
	if not po_company:
		return []

	# Cap txt length + escape LIKE wildcards so a malicious/garbage search
	# string can't force a full-table LIKE scan or mismatch via embedded
	# %/_ characters. 80 chars covers every real PR naming series.
	txt = (txt or "")[:80]
	txt = txt.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

	# Fetch candidate PR names via SQL (needed for child-table JOIN)
	# then filter through per-document permission check
	candidates = frappe.db.sql(
		"""
		SELECT DISTINCT pr.name, pr.posting_date, pr.status
		FROM `tabPurchase Receipt` pr
		INNER JOIN `tabPurchase Receipt Item` pri ON pri.parent = pr.name
		WHERE pri.purchase_order = %(purchase_order)s
		  AND pr.docstatus = 1
		  AND pr.company = %(company)s
		  AND pr.name LIKE %(txt)s
		ORDER BY pr.posting_date DESC
		""",
		{
			"purchase_order": purchase_order,
			"txt": f"%{txt}%",
			"company": po_company,
		},
		as_dict=True,
	)

	# Per-document permission filter (respects user-permission restrictions)
	start = int(start or 0)
	page_len = int(page_len or 20)
	results = []
	for row in candidates:
		if frappe.has_permission("Purchase Receipt", "read", row.name):
			results.append([row.name, f"{row.posting_date} — {row.status}"])
			if len(results) >= start + page_len:
				break

	return results[start:]


@frappe.whitelist()
def match_po_items(ocr_import, purchase_order):
	"""Match OCR Import items to Purchase Order items by item_code.

	Validates supplier/company match, then returns proposed matches for user review.
	"""
	if not frappe.has_permission("OCR Import", "write", ocr_import):
		frappe.throw(_("You don't have permission to modify this OCR Import."))
	if not frappe.has_permission("Purchase Order", "read", purchase_order):
		frappe.throw(_("You don't have permission to view this Purchase Order."))

	ocr_doc = frappe.get_doc("OCR Import", ocr_import)
	po_doc = frappe.get_doc("Purchase Order", purchase_order)

	# Validate supplier and company match
	if po_doc.supplier != ocr_doc.supplier:
		frappe.throw(
			_("PO supplier '{0}' does not match OCR Import supplier '{1}'.").format(
				po_doc.supplier, ocr_doc.supplier
			)
		)
	if po_doc.company != ocr_doc.company:
		frappe.throw(
			_("PO company '{0}' does not match OCR Import company '{1}'.").format(
				po_doc.company, ocr_doc.company
			)
		)

	# Build a pool of PO items (FIFO for duplicate item_codes)
	po_items_pool = []
	for po_item in po_doc.items:
		po_items_pool.append(
			{
				"name": po_item.name,
				"item_code": po_item.item_code,
				"item_name": po_item.item_name,
				"qty": po_item.qty,
				"rate": po_item.rate,
				"matched": False,
			}
		)

	# Match OCR items to PO items by item_code (FIFO)
	matches = []
	for item in ocr_doc.items:
		match = None
		if item.item_code:
			for po_item in po_items_pool:
				if not po_item["matched"] and po_item["item_code"] == item.item_code:
					po_item["matched"] = True
					match = {
						"purchase_order_item": po_item["name"],
						"po_item_code": po_item["item_code"],
						"po_item_name": po_item["item_name"],
						"po_qty": po_item["qty"],
						"po_rate": po_item["rate"],
					}
					break

		matches.append(
			{
				"idx": item.idx,
				"description_ocr": item.description_ocr,
				"item_code": item.item_code,
				"item_name": item.item_name,
				"qty": item.qty,
				"rate": item.rate,
				"match": match,
			}
		)

	# Collect unmatched PO items
	unmatched_po = [p for p in po_items_pool if not p["matched"]]

	# Get available PRs for this PO
	purchase_receipts = get_purchase_receipts_for_po(purchase_order)

	return {
		"matches": matches,
		"unmatched_po": unmatched_po,
		"purchase_receipts": purchase_receipts,
	}


@frappe.whitelist()
def match_pr_items(ocr_import, purchase_receipt):
	"""Match OCR Import items to Purchase Receipt items by item_code.

	Validates that the PR belongs to the selected PO (server-side check).
	"""
	if not frappe.has_permission("OCR Import", "write", ocr_import):
		frappe.throw(_("You don't have permission to modify this OCR Import."))
	if not frappe.has_permission("Purchase Receipt", "read", purchase_receipt):
		frappe.throw(_("You don't have permission to view this Purchase Receipt."))

	ocr_doc = frappe.get_doc("OCR Import", ocr_import)
	pr_doc = frappe.get_doc("Purchase Receipt", purchase_receipt)

	# Validate the PR belongs to the selected PO
	if not ocr_doc.purchase_order:
		frappe.throw(_("Please select a Purchase Order first."))

	pr_has_po_link = False
	for pr_item in pr_doc.items:
		if pr_item.purchase_order == ocr_doc.purchase_order:
			pr_has_po_link = True
			break

	if not pr_has_po_link:
		frappe.throw(
			_("Purchase Receipt '{0}' is not linked to Purchase Order '{1}'.").format(
				purchase_receipt, ocr_doc.purchase_order
			)
		)

	# Build PR items pool (FIFO for duplicate item_codes)
	pr_items_pool = []
	for pr_item in pr_doc.items:
		if pr_item.purchase_order == ocr_doc.purchase_order:
			pr_items_pool.append(
				{
					"name": pr_item.name,
					"item_code": pr_item.item_code,
					"item_name": pr_item.item_name,
					"qty": pr_item.qty,
					"rate": pr_item.rate,
					"matched": False,
				}
			)

	# Match OCR items to PR items by item_code (FIFO)
	matches = []
	for item in ocr_doc.items:
		match = None
		if item.item_code:
			for pr_item in pr_items_pool:
				if not pr_item["matched"] and pr_item["item_code"] == item.item_code:
					pr_item["matched"] = True
					match = {
						"pr_detail": pr_item["name"],
						"pr_item_code": pr_item["item_code"],
						"pr_qty": pr_item["qty"],
						"pr_rate": pr_item["rate"],
					}
					break

		matches.append(
			{
				"idx": item.idx,
				"item_code": item.item_code,
				"match": match,
			}
		)

	return {"matches": matches}
