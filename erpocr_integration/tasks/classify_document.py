"""Gemini-based document classification.

Classifies uploaded documents as 'invoice' or 'statement' before routing
to the appropriate processing pipeline. Defaults to 'invoice' on any
error to avoid breaking the existing pipeline.
"""

import base64
import json
import time

import frappe
import requests
from frappe import _

from erpocr_integration.tasks.billing_alert import (
	GeminiBillingError,
	is_billing_failure,
	on_gemini_success,
	record_billing_failure,
)

_CLASSIFICATION_PROMPT = """Classify this document as one of:
- "invoice": A single invoice or a PDF containing multiple invoices. Has line items with quantities, unit prices, and amounts. May have a single supplier and invoice number.
- "statement": A supplier/vendor account statement. Lists multiple invoice references, payments, credits, and a running balance over a period. Typically has opening balance, closing balance, and an aging summary.

Look at the overall structure, not just the title. A document with columns like "Date | Reference | Debit | Credit | Balance" is a statement. A document with "Qty | Description | Unit Price | Amount" is an invoice.

Return ONLY the document type."""

_CLASSIFICATION_SCHEMA = {
	"type": "object",
	"properties": {
		"document_type": {
			"type": "string",
			"description": "Either 'invoice' or 'statement'",
		},
		"confidence": {
			"type": "number",
			"description": "Confidence score 0.0 to 1.0",
		},
	},
	"required": ["document_type", "confidence"],
}


# Short retry for the classifier (see _call_classification_api).
_RETRY_STATUSES = (429, 500, 503)
_RETRY_WAITS = (2, 5)
# Retry only after a reply this fast, and give retries a shorter timeout, so one file
# never takes longer than the 30 s it could before v1.14.6 (outside review): worst case
# about 5 + 2 + 5 + 5 + 10 = 27 s.
_FAST_REPLY_SECONDS = 5
_RETRY_TIMEOUT = 10


def classify_document(
	file_content: bytes,
	filename: str,
	mime_type: str = "application/pdf",
) -> tuple[str, float]:
	"""Classify a document as 'invoice' or 'statement' using Gemini.

	Returns (doc_type, confidence). Defaults to ('invoice', 0.0) on any error.
	"""
	try:
		settings = frappe.get_single("OCR Settings")
		api_key = settings.get_password("gemini_api_key")
		if not api_key:
			return "invoice", 0.0

		model = settings.gemini_model or "gemini-3.5-flash-lite"
		result = _call_classification_api(file_content, api_key, model, mime_type)

		doc_type = result.get("document_type", "").lower().strip()
		confidence = float(result.get("confidence", 0.0))
		if doc_type == "statement":
			return "statement", confidence
		return "invoice", confidence

	except GeminiBillingError:
		# Google refused payment: extraction would fail the same way. Let the
		# Drive poller stop and leave the file untouched (no Error placeholder),
		# so it is picked up again once billing works.
		raise
	except Exception:
		frappe.log_error(
			title="Document Classification Error",
			message=f"Classification failed for {filename}, defaulting to invoice\n{frappe.get_traceback()}",
		)
		return "invoice", 0.0


def _call_classification_api(
	file_content: bytes,
	api_key: str,
	model: str,
	mime_type: str,
) -> dict:
	"""Call Gemini API for document classification. Returns parsed response."""
	url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

	file_base64 = base64.b64encode(file_content).decode("utf-8")

	payload = {
		"contents": [
			{
				"parts": [
					{"text": _CLASSIFICATION_PROMPT},
					{"inline_data": {"mime_type": mime_type, "data": file_base64}},
				]
			}
		],
		"generationConfig": {
			"response_mime_type": "application/json",
			"response_schema": _CLASSIFICATION_SCHEMA,
		},
	}

	headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}

	# v1.14.6 (audit 2026-12-09 #5): retry a FAST 429/5xx reply briefly. Without it one
	# transient error sent a supplier statement down the invoice pipeline. This runs
	# inside the Drive poll (300 s job), file by file, so a timeout or a slow error
	# reply is NOT retried (outside review of v1.14.6): it costs what it did before.
	for attempt in range(len(_RETRY_WAITS) + 1):
		last_try = attempt == len(_RETRY_WAITS)
		started = time.monotonic()
		response = requests.post(
			url, json=payload, headers=headers, timeout=30 if attempt == 0 else _RETRY_TIMEOUT
		)
		fast_reply = time.monotonic() - started < _FAST_REPLY_SECONDS
		try:
			response.raise_for_status()
		except requests.exceptions.HTTPError:
			if is_billing_failure(response.status_code, response.text):
				record_billing_failure()
				raise GeminiBillingError(
					_("Google refused payment for the AI service (HTTP {0}).").format(response.status_code)
				) from None
			if response.status_code in _RETRY_STATUSES and fast_reply and not last_try:
				time.sleep(_RETRY_WAITS[attempt])
				continue
			raise
		break

	on_gemini_success()
	data = response.json()
	candidates = data.get("candidates", [])
	text = candidates[0]["content"]["parts"][0]["text"]
	return json.loads(text)
