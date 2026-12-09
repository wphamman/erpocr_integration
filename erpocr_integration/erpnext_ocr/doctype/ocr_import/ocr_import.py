# Copyright (c) 2025, ERPNext OCR Integration Contributors
# For license information, please see license.txt

import re

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt

from erpocr_integration.field_guard import refuse_client_changes

# Month names used by _extract_service_pattern to strip variable date parts
_MONTH_NAMES = frozenset(
	{
		"january",
		"february",
		"march",
		"april",
		"may",
		"june",
		"july",
		"august",
		"september",
		"october",
		"november",
		"december",
		"jan",
		"feb",
		"mar",
		"apr",
		"jun",
		"jul",
		"aug",
		"sep",
		"sept",
		"oct",
		"nov",
		"dec",
	}
)

_TRAILING_STOP_WORDS = re.compile(r"\b(?:for|of|on|in|at|to|the|a|an)\s*$")
_STOP_WORDS = frozenset(
	{"for", "of", "on", "in", "at", "to", "the", "a", "an", "and", "or", "is", "by", "from", "with"}
)


def _resolve_ocr_description(ocr_item) -> str:
	"""Pick the description to restore onto a created PI/PR row.

	Priority:
	  1. `description_ocr` (OCR-extracted line text) if non-empty.
	  2. `item_name` if it has been edited away from the raw product code
	     (i.e. differs from the linked `item_code`). This preserves manual
	     user edits made on the OCR Import grid before creating the document.
	  3. Empty — caller should leave the Item master description untouched.
	"""
	desc = (getattr(ocr_item, "description_ocr", None) or "").strip()
	if desc:
		return desc
	item_name = (getattr(ocr_item, "item_name", None) or "").strip()
	item_code = (getattr(ocr_item, "item_code", None) or "").strip()
	if item_name and item_name != item_code:
		return item_name
	return ""


def _extract_service_pattern(description: str) -> str:
	"""Extract a reusable matching pattern from an OCR description.

	Strips variable parts (dates, month names, years) that change between
	invoices so the pattern matches future invoices for the same service.

	Examples:
	    "Monthly Software Subscription Feb 2026" → "monthly software subscription"
	    "Afrihost VDSL Line Rental - February 2026" → "afrihost vdsl line rental"
	    "Delivery 15/01/2026" → "delivery"
	    "Service fee - 1st Jan 2025" → "service fee"

	Falls back to the full lowered description if stripping produces
	a pattern shorter than 3 characters.
	"""
	text = description.lower().strip()
	full_text = text  # Keep original for fallback

	# 1. Strip date formats: DD/MM/YYYY, MM/DD/YYYY, YYYY-MM-DD, DD.MM.YYYY
	#    Requires at least one 4-digit component (the year) and plausible day/month bounds.
	#    This avoids stripping invoice-like codes (e.g., INV-12/34-5678).
	text = re.sub(
		r"\b(?:"
		r"(?:0?[1-9]|[12]\d|3[01])[/\-.](?:0?[1-9]|1[0-2])[/\-.](?:19|20|21)\d{2}"  # DD/MM/YYYY
		r"|(?:0?[1-9]|1[0-2])[/\-.](?:0?[1-9]|[12]\d|3[01])[/\-.](?:19|20|21)\d{2}"  # MM/DD/YYYY
		r"|(?:19|20|21)\d{2}[/\-.](?:0?[1-9]|1[0-2])[/\-.](?:0?[1-9]|[12]\d|3[01])"  # YYYY-MM-DD
		r")\b",
		"",
		text,
	)

	# 2. Strip ordinal day numbers (1st, 2nd, 3rd, 15th)
	text = re.sub(r"\b\d{1,2}(?:st|nd|rd|th)\b", "", text)

	# 3. Strip standalone 4-digit years (1900-2199)
	text = re.sub(r"\b(?:19|20|21)\d{2}\b", "", text)

	# 4. Strip month names (including with trailing punctuation like commas)
	words = text.split()
	words = [w for w in words if w.rstrip(".,;:") not in _MONTH_NAMES]
	text = " ".join(words)

	# 5. Collapse whitespace and clean up trailing junk
	#    Run separator + stop-word stripping in a loop since each pass can
	#    reveal new trailing separators/prepositions (e.g., "plan - to" → "plan -" → "plan")
	text = re.sub(r"\s+", " ", text).strip()
	for _pass in range(3):
		text = re.sub(r"[\s\-/|:;,]+$", "", text).strip()
		text = _TRAILING_STOP_WORDS.sub("", text).strip()

	# 6. Normalize punctuation (so stored pattern matches regardless of hyphens, slashes, etc.)
	from erpocr_integration.tasks.matching import normalize_for_matching

	text = normalize_for_matching(text)

	# 7. Fallback: if too short or purely stopwords after stripping, use normalized full description.
	#    Require at least 1 meaningful (non-stopword) token to avoid patterns like "for" or
	#    "of the" matching unrelated invoices. Single words like "delivery" are fine.
	content_tokens = [t for t in text.split() if t not in _STOP_WORDS]
	if len(text) < 3 or not content_tokens:
		full_normalized = normalize_for_matching(full_text)
		full_content = [t for t in full_normalized.split() if t not in _STOP_WORDS]
		# If even the full text lacks content, return whatever we have
		if len(full_content) >= 2:
			return full_normalized
		return text or full_normalized

	return text


#: Fields fetched (in the same query as the existing PO/PR ref lookup) so a
#: reference row's uom/conversion_factor/project can be inherited onto the
#: built PI/PR row (v1.10.1). See _inherit_ref_fields.
REF_ITEM_FETCH_FIELDS = ["item_code", "uom", "conversion_factor", "project"]


def _inherit_ref_fields(target: dict, ref) -> None:
	"""Copy uom+conversion_factor and project from a PO/PR reference row onto a
	built PI/PR item dict.

	When a child row carries a previous-doc reference (po_detail/pr_detail on a
	PI row, purchase_order_item on a PR row), ERPNext's validate_with_previous_doc
	compares project/item_code/uom between the new row and the reference row and
	hard-throws on any mismatch. Left unset, ERPNext derives `uom` from the Item
	master (purchase_uom or stock_uom) at insert time — which can legitimately
	differ from the uom the reference row was actually raised in. Inheriting the
	reference row's own values makes the new row compare against itself instead.

	uom and conversion_factor are inherited as a PAIR, never one without the
	other — conversion_factor drives `stock_qty = qty * conversion_factor`, so
	inheriting uom alone would leave ERPNext re-deriving a mismatched factor and
	silently mis-stating received stock. `amount = qty * rate` is unaffected
	either way — no money changes.

	Blank/None on the reference row means: don't set the field at all (fall
	through to ERPNext's own default resolution) — setting an explicit empty
	string is worse than leaving it unset.

	`ref` is expected to be a frappe._dict / attribute-accessible row (or None
	when nothing was inherited, e.g. the stale-ref guard dropped it).
	"""
	if not ref:
		return
	uom = getattr(ref, "uom", None)
	if uom:
		target["uom"] = uom
		target["conversion_factor"] = getattr(ref, "conversion_factor", None) or 1
	project = getattr(ref, "project", None)
	if project:
		target["project"] = project


#: Tolerance for the (D) divergence warnings — a rounding-noise-tolerant band,
#: NOT an exact compare. Deliberately separate from auto_draft.py's
#: _TOTALS_TOLERANCE_* (that gate is auto-draft-only and must stay decoupled).
_DIVERGENCE_TOLERANCE_ABS = 0.02
_DIVERGENCE_TOLERANCE_PCT = 0.005


def _amounts_diverge(a: float, b: float) -> bool:
	"""True when `a` and `b` differ beyond max(R0.02, 0.5% of the larger
	magnitude) — used by the (D) manual-create divergence warnings (v1.10.2).
	Loose enough that ERPNext's own qty*rate re-derivation at its working
	precision (a few cents on a large invoice) never spuriously warns."""
	tolerance = max(_DIVERGENCE_TOLERANCE_ABS, _DIVERGENCE_TOLERANCE_PCT * max(abs(a), abs(b)))
	return abs(a - b) > tolerance


def _effective_line_total(item) -> float:
	"""Effective line total for a PI/PR row: the extracted `amount` (the
	printed, possibly-discounted line total) wins over qty*rate when present
	and non-zero — same precedence as create_journal_entry's existing
	`item.amount or (qty * rate)` (v1.10.2, ElectraHertz per-line discount:
	Gemini extracts unit_price=53.00 list price and amount=437.25 discounted
	total; billing at qty*unit_price over-charges the discounted amount).

	`amount` is read defensively via getattr — some test doubles (and any
	future caller) may hand us a row shape that predates this field.

	Known, accepted limitation (v1.10.2 round-2 review): a genuinely FREE
	line (amount == 0.00, e.g. a 100%-discount / no-charge item) is
	indistinguishable from "amount not extracted" — both are falsy — so this
	falls back to qty*rate and bills the line at the undiscounted rate
	instead of R0. The database cannot tell the two cases apart, and (D)
	check 2 (`_check_document_total_divergence`) still catches the resulting
	document-level mismatch. Mirrors the pre-existing `create_journal_entry`
	precedence this release generalised from — left as-is deliberately, not
	an oversight.
	"""
	amount = flt(getattr(item, "amount", None))
	return amount or flt(item.qty or 1) * flt(item.rate or 0)


def _vat_inclusive_line_totals(ocr_import, settings) -> dict | None:
	"""For a company that is NOT VAT-registered (OCR Settings
	`company_not_vat_registered`, the MD's ruling 2026-11-30: "VAT shouldn't be treated
	separately. It's just part of the income and expenses they are charged on"):
	the gross total for each line, keyed by id(row), so the VAT on the invoice is
	carried in the lines and they add up to the invoice total, with no tax row.

	Scaled across ALL the record's lines (not just the ones a builder keeps), so a
	partial Purchase Receipt still gives each line its own VAT share; the rounding
	remainder goes on the largest line, so the full set sums to `total_amount`
	exactly. Returns None when there is nothing to add: the switch is off, the
	invoice shows no VAT, or its lines already include VAT (existing detector).
	Throws when the invoice shows VAT but its lines carry no amount to spread it
	over: building a zero document with the VAT silently dropped is worse than
	asking the reviewer to fix the lines (external review, v1.14.3).
	"""
	if not settings.get("company_not_vat_registered"):
		return None
	total_amount = flt(ocr_import.total_amount, 2)
	if flt(ocr_import.tax_amount) <= 0 or total_amount <= 0 or _detect_tax_inclusive_rates(ocr_import):
		return None
	nets = [(item, _effective_line_total(item)) for item in ocr_import.items]
	net_sum = sum(net for _item, net in nets)
	if net_sum <= 0:
		frappe.throw(
			_(
				"This company is not VAT-registered, so the invoice's VAT ({0}) is booked into "
				"the line amounts, but the lines add up to {1}. Correct the line amounts first."
			).format(f"{flt(ocr_import.tax_amount):.2f}", f"{net_sum:.2f}")
		)
	factor = total_amount / net_sum
	gross = {id(item): flt(net * factor, 2) for item, net in nets}
	largest = max(nets, key=lambda pair: abs(pair[1]))[0]
	gross[id(largest)] = flt(gross[id(largest)] + total_amount - sum(gross.values()), 2)
	return gross


def _line_rate(item, gross_totals: dict | None):
	"""Line rate for a built PI/PR row: the VAT-inclusive total over the same
	`qty or 1` the builders use when `gross_totals` applies, else the usual
	amount-aware rate (_effective_line_rate)."""
	if gross_totals is not None and id(item) in gross_totals:
		return gross_totals[id(item)] / flt(item.qty or 1)
	return _effective_line_rate(item)


def _effective_line_rate(item):
	"""Derive the PI/PR line rate so the built line total (qty * rate)
	reproduces the extracted (possibly discounted) `amount`, instead of
	billing at the undiscounted unit price (v1.10.2).

	v1.10.2 round-2 review correction: derives against the same EFFECTIVE
	quantity the builders actually use (`item.qty or 1` — both
	create_purchase_invoice and create_purchase_receipt coerce a qty of 0 to
	1 before building the line), not raw `item.qty`. The original version
	returned the OCR row's raw `rate` when qty was 0 to dodge a
	ZeroDivisionError — but since the builder then bills 1 unit at that raw
	rate, a qty-0 row with a genuine discounted `amount` under-billed instead
	of reproducing the extracted amount (qty 0 / rate 53.00 / amount 437.25
	built a line of 1 x 53.00 = 53.00, not 437.25). Dividing by the same
	`item.qty or 1` the builders use keeps this function's output and the
	built line in agreement for every qty, including 0.

	Falls back to the OCR row's own `rate` only when there's no `amount` to
	reproduce at all (absent/0 — the pre-existing regression-safety case,
	unchanged). Deliberately NOT rounded here: ERPNext recomputes
	`amount = qty * rate` at its own working precision when the line is
	inserted.

	KNOWN LIMITATION (accepted, external review 2026-07-27): when the printed
	amount is not exactly divisible by qty, ERPNext rounds the derived rate to
	the Currency precision (`currency_precision`, else the number format's 2dp
	— frappe/model/meta.py::get_field_precision) and the posted line can differ
	from the printed total by a cent. e.g. qty 3 / amount 10.00 → rate 3.33 →
	posts 9.99. This is inherent to ERPNext's per-unit rate model, not
	introduced here — no rate can represent 3 units totalling exactly 10.00 —
	and it is bounded by a cent per line, versus the whole discount (R384.25 on
	one live line) that this function exists to stop losing. The (D) warning
	tolerance deliberately absorbs it so it doesn't generate noise; ERPNext's
	own document-level rounding adjustment handles the residue.
	"""
	amount = flt(getattr(item, "amount", None))
	if not amount:
		return flt(item.rate or 0)
	return amount / (flt(item.qty) or 1)


def _check_line_divergence(item) -> str | None:
	"""(D) check 1 — is the line internally consistent GIVEN its own stated
	discount? Compares `qty * rate * (1 - discount_percentage/100)` (the
	EXPECTED total once the declared discount is applied) against the
	extracted `amount`, NOT raw `qty * rate` against `amount`.

	v1.10.2 architect correction: the original version compared raw qty*rate
	vs amount, which fires on EVERY line for a supplier who discounts every
	line (ElectraHertz) — every invoice would warn on every line, all saying
	nothing beyond "this line has a discount" (already visible on the OCR
	record), training operators to click through warnings and destroying the
	value of check 2 (the document-level check that catches a genuine
	defect). A discounted line that reconciles with its own declared
	discount_percentage is NOT a data problem and must be silent.

	Still warns when discount_percentage is 0/absent but amount diverges from
	qty*rate anyway — that's a legacy record (extracted before this release,
	so no discount was captured) or an undeclared/mis-keyed discount, and is
	genuinely worth a reviewer's eye. Also still warns when a DECLARED
	discount doesn't reconcile with the extracted amount (mis-keyed
	percentage or a real data problem).

	Returns a message fragment, or None when there's nothing to compare
	against (`amount` absent/0 — the regression fallback case) or the
	expected and extracted totals are within tolerance.
	"""
	amount = flt(getattr(item, "amount", None))
	if not amount:
		return None
	list_total = flt(item.qty or 1) * flt(item.rate or 0)
	discount_percentage = flt(getattr(item, "discount_percentage", None))
	expected_total = list_total * (1 - discount_percentage / 100)
	if not _amounts_diverge(expected_total, amount):
		return None
	desc = getattr(item, "description_ocr", None) or getattr(item, "item_name", None) or "line"
	return _(
		"Line '{0}': qty x rate = {1} with a {2}% discount expects {3}, but the "
		"extracted amount is {4} (the line was built at a derived rate to match "
		"the printed total — review for a mis-keyed discount or a data-entry "
		"mismatch)."
	).format(
		desc,
		f"{list_total:.2f}",
		f"{discount_percentage:g}",
		f"{expected_total:.2f}",
		f"{amount:.2f}",
	)


def _check_document_total_divergence(ocr_import) -> str | None:
	"""(D) check 2 — Sum(effective line total) vs the CORRECT reference total.

	v1.10.2 round-2 review correction: the original version always compared
	against `subtotal`, which is tax-inclusivity-blind. On a tax-INCLUSIVE
	invoice the line amounts already include tax, so the line sum reconciles
	against `total_amount`, not `subtotal` — comparing against subtotal would
	false-warn every clean inclusive invoice by exactly the tax amount. This
	is the SAME trap `tasks/auto_draft.py::_totals_reconcile` was already
	corrected for (ADR-0014, v1.9.0); the reference-selection logic below
	mirrors that function (deliberately not its tolerance constants, which
	stay auto-draft-only per that ADR).

	Independent of any discount handling otherwise: catches a
	self-contradictory OCR record, e.g. a line whose qty/rate/amount were
	extracted from a DIFFERENT invoice on the same scanned page (live:
	OCR-IMP-01106 line 3 — qty 4 / R159.00 belonged to invoice D0237213, not
	D0236754).

	Degenerate cases (no usable reference) return None — never warn, mirroring
	_totals_reconcile's fail-open posture.
	"""
	if _detect_tax_inclusive_rates(ocr_import):
		reference = flt(getattr(ocr_import, "total_amount", None))
		ref_label = "total"
	else:
		reference = flt(getattr(ocr_import, "subtotal", None))
		ref_label = "subtotal"
		if reference <= 0:
			# Gemini emits subtotal "0 if not shown" — fall back to the pre-tax total.
			reference = flt(getattr(ocr_import, "total_amount", None)) - flt(
				getattr(ocr_import, "tax_amount", None)
			)
	if reference <= 0:
		return None  # no usable reference — can't validate

	line_sum = sum(_effective_line_total(item) for item in ocr_import.items)
	if not _amounts_diverge(line_sum, reference):
		return None
	return _(
		"Sum of line amounts ({0}) does not match the extracted {1} ({2}) — "
		"the OCR record may be self-inconsistent; review the line items."
	).format(f"{line_sum:.2f}", ref_label, f"{reference:.2f}")


def _detect_tax_inclusive_rates(ocr_import) -> bool:
	"""Detect whether OCR-extracted item rates already include tax.

	Compares sum(effective line total) against subtotal (excl tax) and total_amount
	(incl tax) to determine which is closer. This is country-agnostic — works with
	any tax system (SA VAT, EU VAT, GST, sales tax, etc.) without hardcoding any tax
	rate.

	The per-line sum uses `_effective_line_total` (extracted `amount` when present,
	else qty*rate) rather than raw qty*rate (v1.10.2). A per-line discount inflates
	qty*rate above the true (discounted) line total, which used to fool this
	detector into misreading a discounted, tax-EXCLUSIVE invoice as inclusive (live:
	ElectraHertz D0236754 — qty*rate sums closer to total_amount than to the correct
	subtotal purely because of the undiscounted rate). Once the effective total is
	used, a fully-discounted invoice's line sum equals its subtotal exactly and the
	detector self-corrects. For a normal (non-discounted) invoice `amount` already
	equals qty*rate, so this is a no-op there.

	An ambiguity threshold prevents misclassification on mixed/discounted invoices:
	if neither distance is clearly closer (within 5% of the tax amount), we default
	to exclusive (False) since that's safer — adding tax on top is easier to spot
	and correct than silently back-calculating an incorrect exclusive rate.

	Returns True if rates appear to include tax, False otherwise.
	"""
	tax_amount = flt(ocr_import.tax_amount)
	subtotal = flt(ocr_import.subtotal)
	total_amount = flt(ocr_import.total_amount)

	# Only relevant when there's tax and we have both subtotal and total to compare
	if tax_amount <= 0 or subtotal <= 0 or total_amount <= subtotal:
		return False

	rate_qty_sum = sum(_effective_line_total(item) for item in ocr_import.items)
	if rate_qty_sum <= 0:
		return False

	diff_to_subtotal = abs(rate_qty_sum - subtotal)
	diff_to_total = abs(rate_qty_sum - total_amount)

	# Ambiguity guard: if the two distances are within 5% of the tax amount,
	# the signal is too weak to classify confidently — default to exclusive.
	ambiguity_threshold = tax_amount * 0.05
	if abs(diff_to_subtotal - diff_to_total) < ambiguity_threshold:
		return False

	return diff_to_total < diff_to_subtotal


def _build_taxes_from_template(
	tax_template: str | None,
	company: str | None,
	tax_amount,
	rates_include_tax: bool,
) -> tuple[str, list[dict]] | tuple[None, None]:
	"""Build a taxes list from a Purchase Taxes and Charges Template.

	Explicit-parameter contract (Q9, v1.9.0): the caller passes real values, not
	a doc-like object. This replaced a `SimpleNamespace` proxy the fleet path used
	to fake an OCR Import — a proxy that would AttributeError on prod the moment
	this helper read a new attribute, while the mocked suite stayed green. Both
	callers (invoice PI/PR and fleet Direct-Expense PI) now pass values directly.

	The inclusive-rate signal is computed by the caller and passed in as
	`rates_include_tax` (invoice: `_detect_tax_inclusive_rates(self)`; fleet: a
	slip is a single amount with no per-line rates → False), so this helper no
	longer needs the OCR Import's items/subtotal/total.

	Validates the template belongs to `company`, and injects the extracted
	`tax_amount` into a pure-Actual template's Actual row (customs/import VAT).
	Returns the template name + taxes list ready to assign to a PI/PR dict, or
	(None, None) if no template is set.
	"""
	if not tax_template:
		return None, None

	template = frappe.get_cached_doc("Purchase Taxes and Charges Template", tax_template)
	if template.company and template.company != company:
		frappe.throw(
			_("Tax Template '{0}' belongs to company '{1}', not '{2}'").format(
				tax_template, template.company, company
			)
		)

	taxes = [
		{
			"category": tax_row.category,
			"add_deduct_tax": tax_row.add_deduct_tax,
			"charge_type": tax_row.charge_type,
			"row_id": tax_row.row_id,
			"account_head": tax_row.account_head,
			"description": tax_row.description,
			"rate": tax_row.rate,
			"cost_center": tax_row.cost_center,
			"account_currency": tax_row.account_currency,
			# Never force included_in_print_rate onto an Actual row — ERPNext's
			# validate_inclusive_tax rejects Actual + inclusive at insert time.
			"included_in_print_rate": (
				1
				if (rates_include_tax and tax_row.charge_type != "Actual")
				else tax_row.included_in_print_rate
			),
			"included_in_paid_amount": tax_row.included_in_paid_amount,
		}
		for tax_row in template.taxes
	]

	# Actual-charge templates (customs/import VAT — e.g. "9 - Import with Std VAT")
	# carry no percentage; the tax IS the extracted amount. Inject it into the
	# template's first Actual row so the draft posts the real import VAT instead
	# of 0 (previously the accountant re-keyed the tax table on every customs
	# invoice). ONLY for pure-Actual templates: a mixed template (percentage rows
	# plus an auxiliary Actual row, e.g. a freight line kept in a standard VAT
	# template) must not get the extracted VAT injected on top of its computed
	# percentage rows — that would silently double-tax ordinary invoices.
	extracted_tax = flt(tax_amount, 2)
	charge_rows = [t for t in taxes if t.get("account_head")]
	actual_rows = [t for t in charge_rows if t.get("charge_type") == "Actual"]
	if extracted_tax > 0 and charge_rows and len(actual_rows) == len(charge_rows):
		actual_rows[0]["tax_amount"] = extracted_tax
		if len(actual_rows) > 1:
			# Multi-Actual-row template (e.g. import VAT + duty as separate
			# Actual rows): the split can't be inferred — the full amount went
			# to the first row. Same loud-warning treatment as the JE path.
			frappe.msgprint(
				_(
					"Tax template '{0}' has multiple Actual rows but the split cannot "
					"be inferred — the full tax amount was placed on '{1}'. "
					"Review the tax table on the draft."
				).format(tax_template, actual_rows[0].get("account_head")),
				indicator="orange",
			)

	return tax_template, taxes


def _is_ignorable_zero_line(item) -> bool:
	"""True when a zero-value OCR row is safe to ignore for readiness / confidence /
	PI-building purposes (v1.11.0, Fix B / Q18).

	Some suppliers print a genuine R0 line (e.g. a haulier's return leg, on every
	invoice) that Gemini faithfully extracts as a second row: rate 0, amount 0,
	usually the default_item with no expense_account. That row used to block
	BOTH the Matched-readiness gate (`_update_status` — a non-stock item with no
	expense_account routes to Needs Review) and the auto-draft confidence gate
	(`auto_draft._is_high_confidence`), forcing an operator to delete it by hand
	before every create.

	ALL of the following must hold:
	  - `rate == 0` AND `amount == 0` — a genuine R0 print, not merely unpriced.
	    A row with a real `amount` but `rate` 0 (e.g. a lump-sum line) still
	    counts as real.
	  - no PO/PR reference. OCR Import Item carries a SINGLE field
	    (`purchase_order_item`) that create_purchase_invoice reads to build the
	    PI dict's `po_detail` key — there is no separate `po_detail` source
	    field on this child table, just the one that feeds both PI and PR
	    builders — plus `pr_detail`. A row tied to a real PO/PR line is a real
	    transaction line, never noise.
	  - `item_code` is blank, OR resolves to a non-stock Item. A genuinely FREE
	    stock item (amount 0, rate 0) still needs a real receipt/invoice line —
	    inventory quantity moved — so it is NEVER ignorable. A `item_code` that
	    does NOT resolve at all (the Item record is missing — `get_value`
	    returns None, not `0`) is treated as NOT ignorable too (review item,
	    v1.11.0): only an explicit, existing, non-stock Item earns the skip —
	    a dangling/renamed item_code must surface for review, not vanish.
	"""
	if flt(getattr(item, "rate", None)) != 0:
		return False
	if flt(getattr(item, "amount", None)) != 0:
		return False
	if getattr(item, "purchase_order_item", None) or getattr(item, "pr_detail", None):
		return False
	item_code = (getattr(item, "item_code", None) or "").strip()
	if not item_code:
		return True
	is_stock = frappe.db.get_value("Item", item_code, "is_stock_item")
	if is_stock is None:
		return False  # Item record missing/lookup failed — treat as real, not noise
	return not is_stock


#: `ocr_text` (both alias doctypes) and `description_pattern` are Data fields:
#: Frappe throws CharacterLengthExceededError past 140 chars, which used to abort
#: the whole learning write (bench-caught 2026-09-19 on a 200-char cable line).
_LEARN_TEXT_MAX = 140


def _fit_service_pattern(pattern: str) -> str:
	"""Trim a service pattern to the field length at a word boundary.

	Safe for matching: `match_service_item` tests `pattern in description`, and a
	word-boundary prefix of a normalized description is still a substring of it.
	(Aliases are exact-match, so they are SKIPPED when too long, never trimmed.)
	"""
	if len(pattern) <= _LEARN_TEXT_MAX:
		return pattern
	cut = pattern[:_LEARN_TEXT_MAX]
	return cut.rsplit(" ", 1)[0] if " " in cut else cut


def _upsert_supplier_alias(ocr_text: str, supplier: str) -> None:
	"""Save (or correct) an OCR-text -> Supplier alias for future auto-matching.

	Upserts: a later confirmation/observation with a different supplier UPDATES
	the existing alias instead of being silently dropped — otherwise the first
	mapping wins forever and a wrong alias keeps auto-matching at tier-1
	confidence (high enough to auto-draft). Alias controllers are pass-only, so
	db.set_value (one round-trip) is safe for the update.

	Module-level (v1.11.0, Fix A / Q18) so both `OCRImport.on_update` (the
	Confirmed-status path) and `api._learn_from_submitted_document` (submit-time
	learning) share one implementation instead of duplicating the upsert logic.
	"""
	ocr_text = (ocr_text or "").strip()
	if not ocr_text or not supplier or len(ocr_text) > _LEARN_TEXT_MAX:
		return  # too long for the name field; an exact-match alias cannot be trimmed

	# One read answers both "exists?" (None = no row; supplier is required so a
	# row never carries NULL) and "changed?".
	existing_supplier = frappe.db.get_value("OCR Supplier Alias", ocr_text, "supplier")
	if existing_supplier is None:
		frappe.get_doc(
			{
				"doctype": "OCR Supplier Alias",
				"ocr_text": ocr_text,
				"supplier": supplier,
				"source": "Auto",
			}
		).insert(ignore_permissions=True)
	elif existing_supplier != supplier:
		frappe.db.set_value("OCR Supplier Alias", ocr_text, {"supplier": supplier, "source": "Auto"})


def _upsert_item_alias(ocr_text: str, supplier: str, item_code: str, allow_update: bool = True) -> None:
	"""Save (or correct) an OCR-text -> Item alias for future auto-matching.

	Same upsert reasoning as `_upsert_supplier_alias`. `allow_update=False` (a
	re-save/observation that didn't itself change anything) still inserts a
	missing alias but never rewrites an existing one — otherwise a later,
	unrelated save/observation could silently revert a newer curated alias.

	Supplier-scoped (v1.8.0, Q7c): when `supplier` is set, the correction/insert
	targets ONLY that supplier's row — a confirm for supplier A can never
	clobber the mapping supplier B relies on. Blank supplier stays the global
	fallback tier.

	Module-level (v1.11.0, Fix A / Q18) — see `_upsert_supplier_alias`.
	"""
	ocr_text = (ocr_text or "").strip()
	if not ocr_text or not item_code or len(ocr_text) > _LEARN_TEXT_MAX:
		return  # too long for the Data field; an exact-match alias cannot be trimmed

	supplier = (supplier or "").strip()
	if supplier:
		filters = {"ocr_text": ocr_text, "supplier": supplier}
	else:
		filters = {"ocr_text": ocr_text, "supplier": ["is", "not set"]}

	# order_by is load-bearing (R8): duplicates are possible now that the
	# ocr_text unique index is gone. Corrections must target the SAME row
	# match_item's read returns (most recently modified), or a correction
	# could land on a row the matcher never surfaces.
	existing = frappe.get_all(
		"OCR Item Alias",
		filters=filters,
		fields=["name", "item_code"],
		order_by="modified desc, name asc",
		limit_page_length=1,
		ignore_permissions=True,
	)
	if not existing:
		frappe.get_doc(
			{
				"doctype": "OCR Item Alias",
				"ocr_text": ocr_text,
				"supplier": supplier,
				"item_code": item_code,
				"source": "Auto",
			}
		).insert(ignore_permissions=True)
	elif allow_update and existing[0].item_code != item_code:
		frappe.db.set_value("OCR Item Alias", existing[0].name, {"item_code": item_code, "source": "Auto"})


def _upsert_service_mapping(
	description: str,
	supplier: str,
	item_code: str,
	item_name: str,
	expense_account: str,
	cost_center: str,
	company: str,
) -> None:
	"""Save (or correct) a description-pattern -> item + GL account + cost
	center service mapping so a future invoice line auto-codes (and can
	auto-draft).

	Module-level (v1.11.0, Fix A / Q18), explicit-parameter contract (mirrors
	Q9's `_build_taxes_from_template`) rather than taking an OCR Import Item
	row directly — lets a submitted PI/PR *line* (submit-time learning) feed
	this the same way a confirmed OCR Import row does.
	"""
	description = (description or "").strip()
	if not description or not item_code or not expense_account:
		return

	# Extract a reusable pattern (strips dates, months, years)
	pattern = _fit_service_pattern(_extract_service_pattern(description))

	# Check if a mapping already exists for this pattern + company + supplier
	existing = frappe.db.get_value(
		"OCR Service Mapping",
		{
			"description_pattern": pattern,
			"company": company,
			"supplier": supplier or "",  # Empty string for NULL check
		},
		"name",
	)

	if existing:
		doc = frappe.get_doc("OCR Service Mapping", existing)
		doc.item_code = item_code
		doc.item_name = item_name
		doc.expense_account = expense_account
		doc.cost_center = cost_center
		doc.supplier = supplier
		doc.source = "Auto"
		doc.save(ignore_permissions=True)
	else:
		frappe.get_doc(
			{
				"doctype": "OCR Service Mapping",
				"description_pattern": pattern,
				"item_code": item_code,
				"item_name": item_name,
				"expense_account": expense_account,
				"cost_center": cost_center,
				"company": company,
				"supplier": supplier,
				"source": "Auto",
			}
		).insert(ignore_permissions=True)


class OCRImport(Document):
	def validate(self):
		refuse_client_changes(self)

	def before_save(self):
		self._update_status()

	def _update_status(self):
		"""Auto-update status based on match states."""
		# Don't change status if already completed, draft created, no action, or in error
		if self.status in ("Completed", "Draft Created", "No Action", "Error"):
			return

		# If PI, PR, or JE already created, mark as Draft Created
		if self.purchase_invoice or self.purchase_receipt or self.journal_entry:
			self.status = "Draft Created"
			return

		# Check supplier match — if user has set the Supplier link, treat as matched
		# regardless of match_status (user may have selected supplier manually)
		supplier_matched = bool(self.supplier)

		# Check item matches
		all_items_matched = True
		all_items_ready = True  # Ready includes having expense_account for service items

		# v1.11.0 (Fix B / Q18): a trailing zero-value line (no PO/PR ref,
		# item_code blank or non-stock — see _is_ignorable_zero_line) doesn't
		# count against readiness — UNLESS it's the only line on the record, in
		# which case fall back to evaluating every row exactly as before (an
		# all-zero record reaches the same outcome it always did).
		non_ignorable_items = [item for item in self.items if not _is_ignorable_zero_line(item)]
		items_to_check = non_ignorable_items if non_ignorable_items else self.items

		for item in items_to_check:
			# Check if item is matched
			if item.match_status == "Unmatched" and not item.item_code:
				all_items_matched = False
				all_items_ready = False
				break

			# For matched items, check if service items have expense_account
			# (Items without expense_account are assumed to be stock items that get GL from item master)
			if item.item_code and not item.expense_account:
				# Check if this is a non-stock item that requires expense_account
				is_stock = frappe.db.get_value("Item", item.item_code, "is_stock_item")
				if not is_stock:
					# Non-stock item without expense_account → needs review
					all_items_ready = False

		if supplier_matched and all_items_matched and all_items_ready and self.items:
			self.status = "Matched"
		elif self.supplier_name_ocr or self.items:
			# Data was extracted but not fully matched/ready — needs user review
			self.status = "Needs Review"

	def on_update(self):
		"""Save aliases only when user explicitly confirms matches (status = Confirmed)."""
		if self.has_value_changed("supplier") and self.supplier and self.supplier_name_ocr:
			if self.supplier_match_status == "Confirmed":
				self._save_supplier_alias()

		default_item = (frappe.get_cached_doc("OCR Settings").get("default_item") or "").strip()

		# Which item rows actually changed in THIS save? Confirmed persists on a
		# row forever, so without this an unrelated later re-save (link a PO,
		# edit a cost center) would re-fire alias learning from stale rows and
		# silently revert a newer curated alias. Defensive: if the previous
		# state isn't available (fresh insert, mocked tests), treat as changed.
		prev_rows = {}
		try:
			doc_before = self.get_doc_before_save()
			if doc_before:
				prev_rows = {
					row.name: (row.item_code or "", row.match_status or "") for row in doc_before.items
				}
		except Exception:
			prev_rows = {}

		for item in self.items:
			if item.item_code and item.description_ocr and item.match_status == "Confirmed":
				row_changed = not prev_rows or prev_rows.get(item.name) != (
					item.item_code or "",
					item.match_status or "",
				)
				if item.item_code == default_item:
					# Catch-all item: a description→item alias is useless (the item is
					# always the default) and Item-Supplier learning would point a product
					# code at the catch-all. But the GL coding IS worth learning — save the
					# (supplier, pattern) → expense-account service mapping so the line
					# auto-codes (and so auto-draft can fire) next time. Skip only the
					# alias + Item-Supplier learning.
					if item.expense_account:
						self._save_service_mapping(item)
					continue

				self._save_item_alias(item, allow_update=row_changed)

				# Only save service mapping alongside explicit item confirmation
				if item.expense_account:
					self._save_service_mapping(item)

				# Enqueue Item Supplier learning (tier 2 input for future invoices)
				if self.supplier and item.product_code:
					self._enqueue_item_supplier_learning(item)

	def _enqueue_item_supplier_learning(self, item):
		"""Enqueue a background job to write the (supplier, product_code) → item_code
		mapping into ERPNext's standard `Item Supplier` child table.

		Done out-of-band because:
		  - `Item.save()` is heavy (full validate + on_update chain on Item).
		  - For an N-line invoice we'd otherwise pay N x Item.save in user's save path.
		  - Avoids potential re-entry into OCRImport.on_update via Item hooks.

		Permission posture: the worker uses the originating user's identity and
		checks `has_permission("Item", "write")` before saving. Sites that don't
		want OCR Manager mutating Item master simply don't grant Item write to
		that role — learning is silently skipped, matching still works.

		Dedup key: item_code:supplier:product_code (normalized). Collapses the
		queue when the same line is confirmed multiple times in quick succession;
		does NOT replace the in-job DB existence re-check.
		"""
		product_code = (item.product_code or "").strip()
		if not product_code:
			return

		dedup_key = f"learn_item_supplier:{item.item_code}:{self.supplier}:{product_code.lower()}"

		try:
			# enqueue_after_commit=True: if the OCR Import transaction rolls back,
			# the worker is never fired — prevents learning a mapping from a
			# confirmation that never committed.
			frappe.enqueue(
				"erpocr_integration.tasks.learn_item_supplier.learn_item_supplier",
				queue="short",
				job_id=dedup_key,
				deduplicate=True,
				enqueue_after_commit=True,
				item_code=item.item_code,
				supplier=self.supplier,
				product_code=product_code,
				originating_user=frappe.session.user,
			)
		except Exception:
			# Non-critical — never break OCR confirm flow on a queue glitch.
			frappe.log_error(title="OCR: failed to enqueue Item Supplier learning")

	def _save_supplier_alias(self):
		"""Save (or correct) the supplier alias for future auto-matching.

		Thin wrapper over module-level `_upsert_supplier_alias` (v1.11.0 — the
		submit-time learning path in api.py shares the same upsert logic).
		Guarded by on_update's has_value_changed("supplier") check, so only a
		deliberate change in THIS save can rewrite an existing alias.
		"""
		_upsert_supplier_alias(self.supplier_name_ocr, self.supplier)

	def _save_item_alias(self, item, allow_update=True):
		"""Save (or correct) the item alias for future auto-matching.

		Thin wrapper over module-level `_upsert_item_alias` (v1.11.0 — shared
		with the submit-time learning path in api.py). `allow_update=False` (a
		re-save where this row did NOT change) still inserts a missing alias
		but never rewrites an existing one — otherwise any later save of a
		stale still-Confirmed record would silently revert a newer curated
		alias.
		"""
		_upsert_item_alias(item.description_ocr, self.supplier, item.item_code, allow_update=allow_update)

	def _save_service_mapping(self, item):
		"""Save service mapping for future auto-matching.

		Thin wrapper over module-level `_upsert_service_mapping` (v1.11.0 —
		shared with the submit-time learning path in api.py).
		"""
		company = self.get("company") or frappe.defaults.get_user_default("Company")
		_upsert_service_mapping(
			item.description_ocr,
			self.supplier,
			item.item_code,
			item.item_name,
			item.expense_account,
			item.cost_center,
			company,
		)

	@frappe.whitelist(methods=["POST"])
	def create_purchase_invoice(self):
		"""Create a Purchase Invoice draft from this OCR Import record."""
		# Explicit source-doc write guard: frappe.client.run_doc_method only checks
		# read permission by default, so a user with "read" on OCR Import + "create"
		# on Purchase Invoice could otherwise trigger this without being able to edit
		# the source record. Block that.
		if not frappe.has_permission("OCR Import", "write", self.name):
			frappe.throw(_("You don't have permission to modify this OCR Import."))
		if not frappe.has_permission("Purchase Invoice", "create"):
			frappe.throw(_("You don't have permission to create Purchase Invoices."))

		# Status guard — PI requires Matched or Needs Review
		if self.status not in ("Matched", "Needs Review"):
			frappe.throw(
				_("Cannot create Purchase Invoice from a record with status '{0}'.").format(self.status)
			)

		# Document type enforcement
		if self.document_type != "Purchase Invoice":
			frappe.throw(_("Document Type must be 'Purchase Invoice' to create a Purchase Invoice."))

		# Row-lock to prevent duplicate creation from concurrent calls
		current = frappe.db.get_value(
			"OCR Import",
			self.name,
			["purchase_invoice", "purchase_receipt", "journal_entry"],
			as_dict=True,
			for_update=True,
		)
		if current.purchase_invoice or current.purchase_receipt or current.journal_entry:
			frappe.throw(_("A document has already been created for this import."))

		if not self.supplier:
			frappe.throw(_("Please select a Supplier before creating a Purchase Invoice."))

		settings = frappe.get_cached_doc("OCR Settings")

		# Validate PO/PR linkage integrity before building items
		if self.purchase_receipt_link and not self.purchase_order:
			frappe.throw(_("Cannot link Purchase Receipt without a Purchase Order. Select a PO first."))
		if self.purchase_receipt_link and self.purchase_order:
			pr_has_po_link = frappe.db.exists(
				"Purchase Receipt Item",
				{"parent": self.purchase_receipt_link, "purchase_order": self.purchase_order},
			)
			if not pr_has_po_link:
				frappe.throw(
					_("Purchase Receipt '{0}' is not linked to Purchase Order '{1}'.").format(
						self.purchase_receipt_link, self.purchase_order
					)
				)

		# Build PO/PR item lookup maps for auto-matching when item-level refs are missing
		# (user selected PO/PR at header but didn't run "Match PO Items" dialog)
		po_items_by_code = {}
		if self.purchase_order:
			for po_item in frappe.get_all(
				"Purchase Order Item",
				filters={"parent": self.purchase_order},
				fields=["name", "item_code", "uom", "conversion_factor", "project"],
				order_by="idx",
			):
				po_items_by_code.setdefault(po_item.item_code, []).append(po_item)

		pr_items_by_code = {}
		if self.purchase_receipt_link and self.purchase_order:
			for pr_item in frappe.get_all(
				"Purchase Receipt Item",
				filters={
					"parent": self.purchase_receipt_link,
					"purchase_order": self.purchase_order,
				},
				fields=["name", "item_code", "uom", "conversion_factor", "project"],
				order_by="idx",
			):
				pr_items_by_code.setdefault(pr_item.item_code, []).append(pr_item)

		# v1.11.0 (Fix B / Q18): drop ignorable zero-value rows (see
		# _is_ignorable_zero_line) from the built PI — mirrors what an operator
		# does by hand today (deletes the row before creating). Only when the
		# record has at least one REAL row — an all-zero record behaves exactly
		# as before (still throws "No line items" below, unchanged).
		non_ignorable_items = [item for item in self.items if not _is_ignorable_zero_line(item)]
		items_to_build = non_ignorable_items if non_ignorable_items else self.items

		# Not VAT-registered: the invoice's VAT is carried in the lines (no tax rows).
		gross_totals = _vat_inclusive_line_totals(self, settings)

		pi_items = []
		for item in items_to_build:
			pi_item = {
				"qty": item.qty or 1,
				# v1.10.2: derive rate from the extracted (possibly discounted) amount,
				# not the raw unit price — see _effective_line_rate. VAT-inclusive
				# when the company is not VAT-registered (_vat_inclusive_line_totals).
				"rate": _line_rate(item, gross_totals),
				"description": item.description_ocr or item.item_name or "OCR Imported Item",
			}

			if item.item_code:
				pi_item["item_code"] = item.item_code
			elif settings.default_item:
				# Use configured default item, keep OCR description
				pi_item["item_code"] = settings.default_item
			else:
				# No matched item and no default — use description only
				fallback_name = item.item_name or item.description_ocr or "OCR Imported Item"
				pi_item["item_name"] = fallback_name[:140]

			# Row-level accounting fields (from service mapping) take precedence over defaults
			if item.expense_account:
				pi_item["expense_account"] = item.expense_account
			elif settings.default_expense_account and not item.item_code:
				# Only use default expense account if no item_code (items have their own defaults)
				pi_item["expense_account"] = settings.default_expense_account

			# Cost Center precedence: line override → doc-level parent → OCR Settings default
			if item.cost_center:
				pi_item["cost_center"] = item.cost_center
			elif self.cost_center:
				pi_item["cost_center"] = self.cost_center
			elif settings.default_cost_center:
				pi_item["cost_center"] = settings.default_cost_center

			if settings.default_warehouse:
				pi_item["warehouse"] = settings.default_warehouse

			# PO refs (links PI item back to PO item — marks PO as billed).
			# Use saved item-level ref, or auto-match by item_code (FIFO) as fallback.
			# Safety: if the saved ref points at a PO item with a different item_code
			# than the OCR row's current item_code, drop it — ERPNext's PI-from-PO
			# sync would otherwise overwrite the user's item_code at insert time.
			# po_ref carries the full reference row (uom/conversion_factor/project)
			# so it can be inherited below (v1.10.1) — fetched in the SAME query
			# that already answers the stale-ref check, no extra round-trip.
			po_detail = item.purchase_order_item
			po_ref = None
			if po_detail and item.item_code:
				ref = frappe.db.get_value(
					"Purchase Order Item", po_detail, REF_ITEM_FETCH_FIELDS, as_dict=True
				)
				if ref and ref.item_code != item.item_code:
					po_detail = None
				elif ref:
					po_ref = ref
			if not po_detail and self.purchase_order and item.item_code:
				candidates = po_items_by_code.get(item.item_code, [])
				if candidates:
					candidate = candidates.pop(0)
					po_detail = candidate.name
					po_ref = candidate

			if self.purchase_order and po_detail:
				pi_item["purchase_order"] = self.purchase_order
				pi_item["po_detail"] = po_detail

			# PR refs — only valid when a PO is also set (PR must be against the PO).
			# Use saved item-level ref, or auto-match by item_code (FIFO) as fallback.
			# Safety: same stale-ref check as for PO — drop pr_detail if it points at a
			# PR row whose item_code disagrees with the OCR row's current item_code.
			# Without this, changing item_code after running Match PR Items causes ERPNext
			# to sync the stale PR's item_code back onto the PI at insert time.
			pr_detail = item.pr_detail
			pr_ref = None
			if pr_detail and item.item_code:
				ref = frappe.db.get_value(
					"Purchase Receipt Item", pr_detail, REF_ITEM_FETCH_FIELDS, as_dict=True
				)
				if ref and ref.item_code != item.item_code:
					pr_detail = None
				elif ref:
					pr_ref = ref
			if not pr_detail and self.purchase_receipt_link and self.purchase_order and item.item_code:
				candidates = pr_items_by_code.get(item.item_code, [])
				if candidates:
					candidate = candidates.pop(0)
					pr_detail = candidate.name
					pr_ref = candidate

			if self.purchase_receipt_link and self.purchase_order and pr_detail:
				pi_item["purchase_receipt"] = self.purchase_receipt_link
				pi_item["pr_detail"] = pr_detail

			# Inherit uom/conversion_factor/project from whichever ref actually
			# survived the guards above (never a dropped stale ref). PO wins over
			# PR when a row carries both (ruling: the PR derives from the PO, so
			# if their compare-fields ever disagreed the record is broken either way).
			inherit_ref = po_ref if (self.purchase_order and po_detail) else None
			if inherit_ref is None and self.purchase_receipt_link and self.purchase_order and pr_detail:
				inherit_ref = pr_ref
			_inherit_ref_fields(pi_item, inherit_ref)

			pi_items.append(pi_item)

		if not pi_items:
			frappe.throw(_("No line items to create Purchase Invoice."))

		# (D) Divergence warnings (v1.10.2, ADR-0002: warn, never block) — computed
		# from the source OCR data, independent of the pi_items already built above.
		divergence_warnings = [msg for msg in (_check_line_divergence(item) for item in self.items) if msg]
		doc_divergence = _check_document_total_divergence(self)
		if doc_divergence:
			divergence_warnings.append(doc_divergence)

		pi_dict = {
			"doctype": "Purchase Invoice",
			"supplier": self.supplier,
			"company": self.company,
			"currency": self.currency or frappe.get_cached_value("Company", self.company, "default_currency"),
			"set_posting_time": 1,
			"posting_date": self.invoice_date or frappe.utils.today(),
			"bill_no": self.invoice_number,
			"bill_date": self.invoice_date,
			"items": pi_items,
		}

		# Optional fleet_management integration: when that app is installed it
		# plants `custom_fleet_vehicle` on Purchase Invoice for vehicle-level cost
		# reports. Carry the operator's review-time tag through so vehicle-specific
		# expenses (repairs, tyres, service) land in those reports. Runtime
		# feature-detect only — no import/dependency on fleet_management. Left unset
		# (NULL) when no vehicle was tagged. .strip() guards against a whitespace-only
		# value arriving via API (the field is operator/API-set, unlike the fleet-slip
		# path where it comes from vehicle matching).
		# As of v1.1.6 the OCR Import-side `fleet_vehicle` field is a conditionally
		# installed Custom Field (only present when the Fleet Vehicle doctype exists).
		# Use .get() rather than attribute access so this is safe on sites where the
		# field isn't installed.
		fleet_vehicle = (self.get("fleet_vehicle") or "").strip()
		if fleet_vehicle and frappe.get_meta("Purchase Invoice").has_field("custom_fleet_vehicle"):
			pi_dict["custom_fleet_vehicle"] = fleet_vehicle

		# Back-link to this OCR Import (custom field installed by setup_custom_fields;
		# has_field guard covers a site that hasn't migrated yet).
		if frappe.get_meta("Purchase Invoice").has_field("custom_ocr_import"):
			pi_dict["custom_ocr_import"] = self.name

		# Only set due_date if it's on or after the posting_date
		posting_date = pi_dict["posting_date"]
		if self.due_date and str(self.due_date) >= str(posting_date):
			pi_dict["due_date"] = self.due_date

		# Apply tax template from OCR Import (user-editable, auto-set during extraction).
		# Q9: the inclusive-rate detector reads the full doc (items/subtotal/total) and
		# is computed here, at the invoice call site, then passed in explicitly.
		# A company that is not VAT-registered never gets tax rows: its VAT is in the lines.
		tax_template, taxes = (
			(None, None)
			if settings.get("company_not_vat_registered")
			else _build_taxes_from_template(
				self.tax_template, self.company, self.tax_amount, _detect_tax_inclusive_rates(self)
			)
		)
		if tax_template:
			pi_dict["taxes_and_charges"] = tax_template
			pi_dict["taxes"] = taxes

		pi = frappe.get_doc(pi_dict)
		# ignore_mandatory needed because OCR data may be incomplete (creating a draft for review)
		pi.flags.ignore_mandatory = True
		pi.insert()

		# Restore OCR descriptions — ERPNext's set_missing_item_details() overwrites
		# item_name/description from the Item master during insert(). We use db_set()
		# to write directly to DB, bypassing save() which would re-trigger the overwrite.
		# When description_ocr is empty we still honour a user-edited item_name; only
		# a raw product code (item_name == item_code) is skipped so the Item master
		# description wins in that case. Zip against items_to_build (not
		# self.items) — a v1.11.0 zero-value row dropped from pi_items would
		# otherwise misalign this restore against the wrong ERPNext row.
		for pi_item, ocr_item in zip(pi.items, items_to_build, strict=False):
			ocr_desc = _resolve_ocr_description(ocr_item)
			if ocr_desc and ocr_desc != pi_item.item_name:
				pi_item.db_set({"item_name": ocr_desc[:140], "description": ocr_desc})

		# Add comment with original invoice link (if available from Drive)
		if self.drive_link and self.drive_link.startswith("https://"):
			from frappe.utils import escape_html

			safe_link = escape_html(self.drive_link)
			safe_path = escape_html(self.drive_folder_path or "N/A")
			pi.add_comment(
				"Comment",
				f"<b>Original Invoice PDF:</b> <a href='{safe_link}' target='_blank' rel='noopener noreferrer'>View in Google Drive</a><br>"
				f"<small>Archive path: {safe_path}</small>",
			)

		# Link PI back to this import
		self.purchase_invoice = pi.name
		self.status = "Draft Created"
		self.save()

		msg = _("Purchase Invoice {0} created as draft.").format(
			frappe.utils.get_link_to_form("Purchase Invoice", pi.name)
		)
		if divergence_warnings:
			# (D) Never blocks — the draft above is already created. Just tell the
			# reviewer loudly (ADR-0002).
			msg += "<br><br>" + "<br>".join(divergence_warnings)
		frappe.msgprint(msg, indicator="green" if not divergence_warnings else "orange")

		return pi.name

	@frappe.whitelist(methods=["POST"])
	def create_purchase_receipt(self):
		"""Create a Purchase Receipt draft from this OCR Import record."""
		# Explicit source-doc write guard — see create_purchase_invoice for rationale.
		if not frappe.has_permission("OCR Import", "write", self.name):
			frappe.throw(_("You don't have permission to modify this OCR Import."))
		if not frappe.has_permission("Purchase Receipt", "create"):
			frappe.throw(_("You don't have permission to create Purchase Receipts."))

		# Status guard — PR requires Matched (all items must have item_code for stock receipt)
		if self.status != "Matched":
			frappe.throw(
				_("Cannot create Purchase Receipt from a record with status '{0}'.").format(self.status)
			)

		# Document type enforcement
		if self.document_type != "Purchase Receipt":
			frappe.throw(_("Document Type must be 'Purchase Receipt' to create a Purchase Receipt."))

		# Row-lock to prevent duplicate creation from concurrent calls
		current = frappe.db.get_value(
			"OCR Import",
			self.name,
			["purchase_invoice", "purchase_receipt", "journal_entry"],
			as_dict=True,
			for_update=True,
		)
		if current.purchase_invoice or current.purchase_receipt or current.journal_entry:
			frappe.throw(_("A document has already been created for this import."))

		if not self.supplier:
			frappe.throw(_("Please select a Supplier before creating a Purchase Receipt."))

		settings = frappe.get_cached_doc("OCR Settings")

		# Build PO item lookup for auto-matching when item-level refs are missing
		po_items_by_code = {}
		if self.purchase_order:
			for po_item in frappe.get_all(
				"Purchase Order Item",
				filters={"parent": self.purchase_order},
				fields=["name", "item_code", "uom", "conversion_factor", "project"],
				order_by="idx",
			):
				po_items_by_code.setdefault(po_item.item_code, []).append(po_item)

		gross_totals = _vat_inclusive_line_totals(self, settings)

		pr_items = []
		non_stock_warnings = []
		skipped_unmatched = 0
		for item in self.items:
			if not item.item_code:
				# Skip unmatched rows — PRs require actual items
				skipped_unmatched += 1
				continue

			pr_item = {
				"item_code": item.item_code,
				"qty": item.qty or 1,
				# v1.10.2: same amount-aware derivation as create_purchase_invoice.
				"rate": _line_rate(item, gross_totals),
				"description": item.description_ocr or item.item_name or "OCR Imported Item",
			}

			# Warn if non-stock item is on a PR
			is_stock = frappe.db.get_value("Item", item.item_code, "is_stock_item")
			if not is_stock:
				non_stock_warnings.append(item.item_code)

			# Cost Center precedence: line override → doc-level parent → OCR Settings default
			if item.cost_center:
				pr_item["cost_center"] = item.cost_center
			elif self.cost_center:
				pr_item["cost_center"] = self.cost_center
			elif settings.default_cost_center:
				pr_item["cost_center"] = settings.default_cost_center

			if settings.default_warehouse:
				pr_item["warehouse"] = settings.default_warehouse

			# PO refs (links PR item back to PO item — marks PO as received).
			# Note: PR uses field name `purchase_order_item`, not `po_detail` (ERPNext v15 schema).
			# Use saved item-level ref, or auto-match by item_code (FIFO) as fallback.
			# Safety: drop the saved ref if it points at a PO row with a different
			# item_code than the OCR row's current item_code (same rationale as PI).
			# po_ref carries the full reference row so uom/conversion_factor/project
			# can be inherited below (v1.10.1) — same query as the stale-ref check.
			po_detail = item.purchase_order_item
			po_ref = None
			if po_detail and item.item_code:
				ref = frappe.db.get_value(
					"Purchase Order Item", po_detail, REF_ITEM_FETCH_FIELDS, as_dict=True
				)
				if ref and ref.item_code != item.item_code:
					po_detail = None
				elif ref:
					po_ref = ref
			if not po_detail and self.purchase_order and item.item_code:
				candidates = po_items_by_code.get(item.item_code, [])
				if candidates:
					candidate = candidates.pop(0)
					po_detail = candidate.name
					po_ref = candidate

			if self.purchase_order and po_detail:
				pr_item["purchase_order"] = self.purchase_order
				pr_item["purchase_order_item"] = po_detail
				_inherit_ref_fields(pr_item, po_ref)

			pr_items.append(pr_item)

		if not pr_items:
			frappe.throw(
				_(
					"No matched items to create Purchase Receipt. "
					"Match items first, or change Document Type to Purchase Invoice."
				)
			)

		# (D) Divergence warnings (v1.10.2, ADR-0002: warn, never block) — see
		# create_purchase_invoice for rationale.
		divergence_warnings = [msg for msg in (_check_line_divergence(item) for item in self.items) if msg]
		doc_divergence = _check_document_total_divergence(self)
		if doc_divergence:
			divergence_warnings.append(doc_divergence)

		pr_dict = {
			"doctype": "Purchase Receipt",
			"supplier": self.supplier,
			"company": self.company,
			"currency": self.currency or frappe.get_cached_value("Company", self.company, "default_currency"),
			"set_posting_time": 1,
			"posting_date": self.invoice_date or frappe.utils.today(),
			"items": pr_items,
		}

		# Back-link to this OCR Import (see create_purchase_invoice)
		if frappe.get_meta("Purchase Receipt").has_field("custom_ocr_import"):
			pr_dict["custom_ocr_import"] = self.name

		# Apply tax template from OCR Import (Q9: explicit args; detector at call site)
		tax_template, taxes = (
			(None, None)
			if settings.get("company_not_vat_registered")
			else _build_taxes_from_template(
				self.tax_template, self.company, self.tax_amount, _detect_tax_inclusive_rates(self)
			)
		)
		if tax_template:
			pr_dict["taxes_and_charges"] = tax_template
			pr_dict["taxes"] = taxes

		pr = frappe.get_doc(pr_dict)
		pr.flags.ignore_mandatory = True
		pr.insert()

		# Restore OCR descriptions (same reason as PI — ERPNext overwrites from Item master).
		# See _resolve_ocr_description() for the item_name vs product_code rule.
		matched_items = [item for item in self.items if item.item_code]
		for pr_item, ocr_item in zip(pr.items, matched_items, strict=False):
			ocr_desc = _resolve_ocr_description(ocr_item)
			if ocr_desc and ocr_desc != pr_item.item_name:
				pr_item.db_set({"item_name": ocr_desc[:140], "description": ocr_desc})

		# Add comment with original invoice link (if available from Drive)
		if self.drive_link and self.drive_link.startswith("https://"):
			from frappe.utils import escape_html

			safe_link = escape_html(self.drive_link)
			safe_path = escape_html(self.drive_folder_path or "N/A")
			pr.add_comment(
				"Comment",
				f"<b>Original Invoice PDF:</b> <a href='{safe_link}' target='_blank' rel='noopener noreferrer'>View in Google Drive</a><br>"
				f"<small>Archive path: {safe_path}</small>",
			)

		# Link PR back to this import
		self.purchase_receipt = pr.name
		self.status = "Draft Created"
		self.save()

		msg = _("Purchase Receipt {0} created as draft.").format(
			frappe.utils.get_link_to_form("Purchase Receipt", pr.name)
		)
		warnings = []
		if skipped_unmatched:
			warnings.append(_("{0} unmatched row(s) skipped").format(skipped_unmatched))
		if non_stock_warnings:
			warnings.append(_("Non-stock items included: {0}").format(", ".join(non_stock_warnings)))
		warnings.extend(divergence_warnings)
		if warnings:
			msg += "<br><br>" + _("Warning: {0}. Review the draft carefully.").format("; ".join(warnings))
		frappe.msgprint(msg, indicator="green" if not warnings else "orange")

		return pr.name

	@frappe.whitelist(methods=["POST"])
	def create_journal_entry(self):
		"""Create a Journal Entry draft from this OCR Import record."""
		# Explicit source-doc write guard — see create_purchase_invoice for rationale.
		if not frappe.has_permission("OCR Import", "write", self.name):
			frappe.throw(_("You don't have permission to modify this OCR Import."))
		if not frappe.has_permission("Journal Entry", "create"):
			frappe.throw(_("You don't have permission to create Journal Entries."))

		# Status guard — JE requires Matched or Needs Review
		if self.status not in ("Matched", "Needs Review"):
			frappe.throw(
				_("Cannot create Journal Entry from a record with status '{0}'.").format(self.status)
			)

		# Document type enforcement
		if self.document_type != "Journal Entry":
			frappe.throw(_("Document Type must be 'Journal Entry' to create a Journal Entry."))

		# Row-lock to prevent duplicate creation from concurrent calls
		current = frappe.db.get_value(
			"OCR Import",
			self.name,
			["purchase_invoice", "purchase_receipt", "journal_entry"],
			as_dict=True,
			for_update=True,
		)
		if current.purchase_invoice or current.purchase_receipt or current.journal_entry:
			frappe.throw(_("A document has already been created for this import."))

		if not self.supplier:
			frappe.throw(_("Please select a Supplier before creating a Journal Entry."))

		settings = frappe.get_cached_doc("OCR Settings")

		# Determine credit account
		credit_account = self.credit_account or settings.get("default_credit_account")
		if not credit_account:
			frappe.throw(
				_(
					"Please set a Credit Account on this import or configure "
					"Default Credit Account in OCR Settings."
				)
			)

		# Validate credit account
		self._validate_account(credit_account, _("Credit Account"))

		# Build debit lines
		accounts = []
		total_debit = 0

		# Detect tax-inclusive rates to avoid double-counting tax in JE lines.
		# If item amounts already include tax and we add a separate tax debit line,
		# the total would be overstated. Subtract tax proportionally from item amounts
		# so the separate tax line balances correctly.
		not_vat_registered = bool(settings.get("company_not_vat_registered"))
		gross_totals = _vat_inclusive_line_totals(self, settings)
		rates_inclusive = (
			_detect_tax_inclusive_rates(self)
			if self.tax_template and flt(self.tax_amount) > 0 and not not_vat_registered
			else False
		)
		inclusive_tax = flt(self.tax_amount, 2) if rates_inclusive else 0
		items_gross_total = (
			sum(flt(item.amount or (item.qty or 1) * (item.rate or 0), 2) for item in self.items)
			if rates_inclusive
			else 0
		)

		for item in self.items:
			expense_account = item.expense_account or settings.get("default_expense_account")
			if not expense_account:
				frappe.throw(
					_(
						"Item '{0}' has no expense account. Set an expense account on each "
						"item or configure Default Expense Account in OCR Settings."
					).format(item.description_ocr or item.item_name or "Unknown")
				)

			self._validate_account(
				expense_account,
				_("Expense Account for '{0}'").format(item.description_ocr or item.item_name),
			)

			amount = flt(item.amount or (item.qty or 1) * (item.rate or 0), 2)
			if gross_totals is not None:
				amount = gross_totals[id(item)]  # not VAT-registered: VAT is part of the cost
			# If rates are tax-inclusive, subtract this item's proportional share of tax
			if rates_inclusive and items_gross_total > 0:
				item_tax_share = flt(inclusive_tax * amount / items_gross_total, 2)
				amount = flt(amount - item_tax_share, 2)
			total_debit += amount

			# Cost Center precedence: line override → doc-level parent → OCR Settings default
			debit_line = {
				"account": expense_account,
				"debit_in_account_currency": amount,
				"credit_in_account_currency": 0,
				"cost_center": item.cost_center or self.cost_center or settings.get("default_cost_center"),
			}

			# Add party info if account is payable/receivable type
			account_type = frappe.db.get_value("Account", expense_account, "account_type")
			if account_type in ("Payable", "Receivable"):
				debit_line["party_type"] = "Supplier"
				debit_line["party"] = self.supplier

			accounts.append(debit_line)

		if not accounts:
			frappe.throw(_("No line items to create Journal Entry."))

		# Tax line(s) (if tax detected). A multi-row template (e.g. VAT input +
		# a separate levy) must NOT collapse everything onto the first account —
		# split the extracted tax_amount proportionally by the rows' rates.
		if self.tax_template and flt(self.tax_amount) > 0 and not not_vat_registered:
			template = frappe.get_cached_doc("Purchase Taxes and Charges Template", self.tax_template)
			tax_rows = [row for row in template.taxes if row.account_head]

			if tax_rows:
				tax_amt = flt(self.tax_amount, 2)
				if len(tax_rows) == 1:
					allocations = [(tax_rows[0], tax_amt)]
				elif all(flt(row.rate) > 0 for row in tax_rows):
					# Proportional by rate; last row takes the rounding remainder
					# so the allocations sum exactly to tax_amt.
					total_rate = sum(flt(row.rate) for row in tax_rows)
					allocations = []
					allocated = 0.0
					for row in tax_rows[:-1]:
						share = flt(tax_amt * flt(row.rate) / total_rate, 2)
						allocations.append((row, share))
						allocated = flt(allocated + share, 2)
					remainder = flt(tax_amt - allocated, 2)
					if remainder < 0:
						# Rounding overshoot (possible with 3+ rows): a negative
						# remainder would be dropped by the amount<=0 skip below
						# and booked tax would exceed tax_amt. Absorb it into the
						# largest earlier share so the sum stays exact.
						biggest = max(range(len(allocations)), key=lambda i: allocations[i][1])
						row_i, amt_i = allocations[biggest]
						allocations[biggest] = (row_i, flt(amt_i + remainder, 2))
						remainder = 0.0
					allocations.append((tax_rows[-1], remainder))
				else:
					# Multi-row template with zero-rate (Actual) rows — allocation
					# can't be inferred from rates. Book to the first account and
					# warn loudly so the user reviews the draft's tax split.
					allocations = [(tax_rows[0], tax_amt)]
					frappe.msgprint(
						_(
							"Tax template '{0}' has multiple tax accounts but the split "
							"cannot be inferred — the full tax amount was booked to '{1}'. "
							"Review the tax lines on the draft."
						).format(self.tax_template, tax_rows[0].account_head),
						indicator="orange",
					)

				for tax_row, amount in allocations:
					if amount <= 0:
						continue
					self._validate_account(tax_row.account_head, _("Tax Account"))
					total_debit += amount
					accounts.append(
						{
							"account": tax_row.account_head,
							"debit_in_account_currency": amount,
							"credit_in_account_currency": 0,
							"cost_center": self.cost_center or settings.get("default_cost_center"),
						}
					)

		# Credit line (balances total debits)
		credit_line = {
			"account": credit_account,
			"debit_in_account_currency": 0,
			"credit_in_account_currency": flt(total_debit, 2),
		}

		# Add party info if credit account is payable/receivable type
		credit_account_type = frappe.db.get_value("Account", credit_account, "account_type")
		if credit_account_type in ("Payable", "Receivable"):
			credit_line["party_type"] = "Supplier"
			credit_line["party"] = self.supplier

		if self.cost_center:
			credit_line["cost_center"] = self.cost_center
		elif settings.get("default_cost_center"):
			credit_line["cost_center"] = settings.default_cost_center

		accounts.append(credit_line)

		je = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"voucher_type": "Journal Entry",
				"company": self.company,
				"set_posting_time": 1,
				"posting_date": self.invoice_date or frappe.utils.today(),
				"cheque_no": self.invoice_number,
				"cheque_date": self.invoice_date,
				"user_remark": "OCR Import: {} — {}".format(
					self.name,
					frappe.utils.escape_html(self.supplier_name_ocr or self.supplier or ""),
				),
				"accounts": accounts,
			}
		)
		# Back-link to this OCR Import (see create_purchase_invoice)
		if frappe.get_meta("Journal Entry").has_field("custom_ocr_import"):
			je.custom_ocr_import = self.name
		je.flags.ignore_mandatory = True
		je.insert()

		# Add comment with original invoice link (if available from Drive)
		if self.drive_link and self.drive_link.startswith("https://"):
			from frappe.utils import escape_html

			safe_link = escape_html(self.drive_link)
			safe_path = escape_html(self.drive_folder_path or "N/A")
			je.add_comment(
				"Comment",
				f"<b>Original Invoice PDF:</b> <a href='{safe_link}' target='_blank' rel='noopener noreferrer'>View in Google Drive</a><br>"
				f"<small>Archive path: {safe_path}</small>",
			)

		# Link JE back to this import
		self.journal_entry = je.name
		self.status = "Draft Created"
		self.save()

		frappe.msgprint(
			_("Journal Entry {0} created as draft.").format(
				frappe.utils.get_link_to_form("Journal Entry", je.name)
			),
			indicator="green",
		)

		return je.name

	def _linked_doc_is_own(self, linked_doctype: str, linked_name: str) -> bool:
		"""True when the linked document names this record AND was created by the current user."""
		if not frappe.get_meta(linked_doctype).has_field("custom_ocr_import"):
			return False
		row = frappe.db.get_value(linked_doctype, linked_name, ["custom_ocr_import", "owner"], as_dict=True)
		return (
			bool(row)
			and row.get("custom_ocr_import") == self.name
			and row.get("owner") == frappe.session.user
		)

	@frappe.whitelist(methods=["POST"])
	def unlink_document(self):
		"""Unlink and delete the draft PI/PR/JE, resetting this OCR Import for re-use.

		Only works when status is 'Draft Created' and the linked document is still a draft
		(or cancelled — e.g. after the user cancelled the submitted document).
		"""
		# Explicit source-doc write guard — this method mutates the OCR Import via
		# db_set (which bypasses permission checks). Same guard as its siblings.
		if not frappe.has_permission("OCR Import", "write", self.name):
			frappe.throw(_("You don't have permission to modify this OCR Import."))

		if self.status != "Draft Created":
			frappe.throw(_("Can only unlink documents when status is 'Draft Created'."))

		# Find which document is linked
		linked_doctype = None
		linked_name = None
		link_field = None

		if self.purchase_invoice:
			linked_doctype = "Purchase Invoice"
			linked_name = self.purchase_invoice
			link_field = "purchase_invoice"
		elif self.purchase_receipt:
			linked_doctype = "Purchase Receipt"
			linked_name = self.purchase_receipt
			link_field = "purchase_receipt"
		elif self.journal_entry:
			linked_doctype = "Journal Entry"
			linked_name = self.journal_entry
			link_field = "journal_entry"

		if not linked_name:
			frappe.throw(_("No linked document found to unlink."))

		# Check linked document state
		docstatus = frappe.db.get_value(linked_doctype, linked_name, "docstatus")
		is_submitted = docstatus == 1
		if is_submitted:
			frappe.throw(
				_("{0} {1} is submitted. Amend or cancel it first.").format(linked_doctype, linked_name)
			)

		# A DRAFT that this very OCR record created, and that the CURRENT USER created
		# themselves (owner), only needs WRITE permission: clerks who can edit the
		# invoice they just made should not need Delete, which would also let them
		# delete cancelled invoices. The owner check matters because both back-links
		# can be set by anyone with write on the two records (read-only is a UI-only
		# rule), so the back-link alone proves nothing. Anything else (cancelled,
		# someone else's draft, no back-link) still needs real Delete permission.
		own_draft = docstatus == 0 and self._linked_doc_is_own(linked_doctype, linked_name)
		if docstatus is not None:
			frappe.has_permission(linked_doctype, "write" if own_draft else "delete", linked_name, throw=True)
		if own_draft:
			# Lock the row and re-read: if it was cancelled since the check above, the
			# shortcut must not apply (a cancelled doc needs real Delete permission).
			if frappe.db.get_value(linked_doctype, linked_name, "docstatus", for_update=True) != 0:
				own_draft = False
				frappe.has_permission(linked_doctype, "delete", linked_name, throw=True)

		# Clear the link on this OCR Import FIRST via db_set — this removes
		# the incoming Link reference so frappe.delete_doc won't be blocked.
		# Set status to Pending (neutral) so _update_status() will recompute
		# the correct status based on actual match state on save().
		self.db_set(link_field, "")
		self.db_set("document_type", "")
		self.db_set("status", "Pending")

		# Now delete the linked document (draft or cancelled)
		deleted = False
		if docstatus is not None:
			# docstatus 0 (draft) or 2 (cancelled) — safe to delete
			if own_draft:
				# Narrow, deliberate bypass: write permission was checked above and the
				# draft is provably this record's own. Nothing else skips permissions.
				frappe.delete_doc(linked_doctype, linked_name, force=True, ignore_permissions=True)
			else:
				frappe.delete_doc(linked_doctype, linked_name, force=True)
			deleted = True

		# Reload and save — save triggers before_save → _update_status()
		# which recomputes the correct status (Matched or Needs Review)
		# based on actual supplier/item match state.
		self.reload()
		self.save()

		if deleted:
			frappe.msgprint(
				_("{0} {1} deleted. You can now create a different document.").format(
					linked_doctype, linked_name
				),
				indicator="blue",
			)
		else:
			frappe.msgprint(
				_("Link cleared. {0} {1} was already deleted.").format(linked_doctype, linked_name),
				indicator="blue",
			)

	@frappe.whitelist(methods=["POST"])
	def mark_no_action(self, reason):
		"""Mark this OCR Import as No Action Required with a reason."""
		if not frappe.has_permission("OCR Import", "write", self.name):
			frappe.throw(_("You don't have permission to modify this record."))

		if self.status in ("Completed", "Draft Created"):
			frappe.throw(_("Cannot mark as No Action when status is '{0}'.").format(self.status))

		reason = (reason or "").strip()
		if not reason:
			frappe.throw(_("Please provide a reason for marking as No Action."))

		self.status = "No Action"
		self.no_action_reason = reason
		self.save()

		frappe.msgprint(
			_("Marked as No Action: {0}").format(reason),
			indicator="blue",
		)

	def _validate_account(self, account, label):
		"""Validate that an account belongs to this company, is not a group, and is not disabled."""
		account_details = frappe.db.get_value(
			"Account", account, ["company", "is_group", "disabled"], as_dict=True
		)
		if not account_details:
			frappe.throw(_("{0}: Account '{1}' does not exist.").format(label, account))
		if account_details.company != self.company:
			frappe.throw(
				_("{0}: Account '{1}' belongs to company '{2}', not '{3}'.").format(
					label, account, account_details.company, self.company
				)
			)
		if account_details.is_group:
			frappe.throw(
				_("{0}: Account '{1}' is a group account. Please select a ledger account.").format(
					label, account
				)
			)
		if account_details.disabled:
			frappe.throw(_("{0}: Account '{1}' is disabled.").format(label, account))
