# ERPNext OCR Integration (erpocr_integration)

Frappe v15 custom app. Gemini reads PDFs and images; the app creates ERPNext **draft** documents from them.
Installs with `bench get-app`; all configuration is in the OCR Settings single DocType. Currently v1.14.7.

| Pipeline | Record | Creates |
|---|---|---|
| Invoices | OCR Import | Purchase Invoice, Purchase Receipt or Journal Entry |
| Delivery notes | OCR Delivery Note | Purchase Order or Purchase Receipt |
| Fleet slips | OCR Fleet Slip | Purchase Invoice, or nothing (Fleet Card control record) |
| Statements | OCR Statement | nothing; reconciles against submitted Purchase Invoices |

@.internal/CLAUDE.internal.md

## Read before you change something
Nothing below loads by itself. Open the file for the part you are about to touch, before editing.

| Touching | Read first |
|---|---|
| Any code in this app | the matching section of [docs/gotchas.md](docs/gotchas.md): the full reason behind each rule below |
| A pipeline, status workflow, DocType or setting | [docs/architecture.md](docs/architecture.md) |
| Document builders, matching, auto-draft, the Gemini schema, uploads, pollers, background jobs, endpoints, dialogs | [docs/implementation-patterns.md](docs/implementation-patterns.md) |
| Anything another app reads or calls | [CROSS_APP_SURFACE.md](CROSS_APP_SURFACE.md) |
| What changed and when | [CHANGELOG.md](CHANGELOG.md) |
| How staff use it | the `OCR_*_Guide.md` files |

New job: start at [docs/HANDOVER.md](docs/HANDOVER.md). Tests: `python -m pytest erpocr_integration/tests/` (frappe is fully mocked).

## Rules that break money or data if missed

**Building documents**
- Build PI/PR lines from the extracted line `amount`, never `qty × rate`; discounts live only in `amount`.
- Compare a line sum to an invoice total only through `_detect_tax_inclusive_rates` (inclusive: `total_amount`; exclusive: `subtotal`).
- Lines linked to a PO/PR inherit `uom` + `conversion_factor` (as a pair) and `project`. Never inherit currency or rate.
- Builders insert as the logged-in user. Never add `ignore_permissions` to a PI, PR or JE insert; fix the permission or the setting.
- Nothing is created without a user's click, except through the opt-in settings, which are off by default.
- Zero-value lines are ignored in three places only; never extend that to PR or JE, or to a free stock item.
- A company that is not VAT-registered books VAT inside the lines: no tax template, no tax rows.
- The duplicate-invoice check runs on every Purchase Invoice. ERPNext's own uniqueness check stays on; the app never changes the
  database 'Unique' setting.

**Matching and learning**
- Items match supplier-scoped first. A fuzzy supplier match caps supplier-keyed item matches to `Suggested`; callers pass `supplier_status`.
- `OCR Item Alias` is hash-named: look up by `ocr_text` + `supplier`, never by name.
- Learning goes through the module-level `_upsert_*` functions. Submit-time learning uses `doc.supplier`, never blocks the submit,
  and its savepoint name is a plain identifier, never a document name.
- The Jev trial is blind: it writes only its own `jev_*` fields, never raises, and never lets its key reach a log or traceback.

**Fleet slips**
- `Completed` does not mean there is a Purchase Invoice. Check `posting_mode` too.
- `upload_fleet_slip` is open to the plain `Driver` role by an in-code check. Don't fix a 403 by granting roles.
- Phone datetimes carry a timezone: convert to site time and strip `tzinfo` before insert. Test with a real aware value.

**Getting files in**
- In a background job, call `frappe.set_user()` inside the job and commit. Stagger Gemini calls in the pollers, not the processors.
- Billing failure (402, or 429 with prepay/credit wording) is its own path with no in-job retry. Bare "billing" in a 429 is a normal rate limit.
- Test `e.response is not None`; a `requests` 4xx/5xx response is falsy.
- The email queue is the Gmail label. Never filter on unread. `TERMINAL_SUCCESS_STATUSES` lists every status after extraction.
- An archive move across drives trashes the original; `files.delete` must never come back.
- File-origin fields are server-only: server code that sets them inserts or saves with `ignore_permissions=True`, or uses `db_set`.
- OCR text goes through `field_guard.fit()` before a Data field. Never store `str(e)` in a field Desk shows.
- A retry clears stale links and child tables first.

**Install, roles and versions**
- Fixtures are deleted and re-inserted on every app's migrate. Seed operator-facing records create-only in `install.py`.
- A role named in a DocType JSON is created by Frappe with Desk access. For a no-Desk role use `_NO_DESK_ROLES` and a
  `post_model_sync` patch, never `after_migrate`.
- A Link to an optional app's DocType is a conditional Custom Field, never a DocType JSON field.
- `version-16` differs from `master` by the version pin only. Fixes go on `master`; never flip master's pin.
- The v16 Sidebar is a file. Bump its `modified` when you edit it, or the change is not imported.

**Testing**
- A mocked frappe never fails on a function that does not exist. Check unfamiliar framework calls on a real bench.
