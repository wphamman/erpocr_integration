# CROSS_APP_SURFACE.md — erpocr_integration

Canonical record of this app's external surface (portfolio rule **R3**: one documented
whitelisted API layer per app). Authored against **v1.2.0**; the §2c driver-shell upload
contract (and the `OCR Fleet Driver` role) added for **P4** on the v1.3.0/v1.4.0 line.

**v1.14.0 delta (Q23 + Q22 + wording + Unlink): ONE new whitelisted method (34 -> 35):** `erpocr_integration.tasks.billing_alert.get_billing_status` (GET; needs read on OCR Import OR OCR Fleet Slip; returns only `{down: bool, since: str|None}`, used by the OCR list banners). New OCR Settings fields `billing_alert_recipients` (Small Text) plus hidden state `billing_failure_since` / `billing_alert_last_sent` (Datetime; **an empty Datetime single reads back as `0001-01-01`, so read them only via `billing_alert._read_dt`**). New PI Custom Field `custom_duplicate_bill_approved_by_name` (read-only Data, labelled "Approved By"); `custom_duplicate_bill_approved_by` is kept but hidden. **v16 only:** a standard `Sidebar` "ERPNext OCR" ships as a file (`erpnext_ocr/sidebar/`), inert on v15; `after_migrate` neutralises the converted "ERPNext OCR (Custom)" sidebar and deletes its empty ghost Module Def. `hooks.app_title` is now "OCR Accounts". Behaviour change any consumer may see: Gemini 429/5xx are now actually retried with backoff, which was broken before (`if e.response` was always False). `OCRImport.unlink_document` lets the creator of a draft discard it with write permission (cancelled still needs Delete).

**v1.13.0 delta (Q20 + Q19): ONE new whitelisted method (33 -> 34), ONE new `validate` doc_event on
Purchase Invoice, FOUR new Custom Fields on Purchase Invoice, one Fleet Vehicle anchor change.**
`duplicate_bill.validate_purchase_invoice` now runs on EVERY Purchase Invoice save, for every creator (no
sibling app creates PIs in code today, architect-verified 2026-10-06), and throws on a re-used supplier
invoice number unless a named approver approved it; it is a no-op while
`OCR Settings.enable_duplicate_bill_check` is off. New PI Custom Fields (plain, `no_copy`, after
`bill_date`): `custom_duplicate_bill_override`, `_reason`, `_approved_by`, `_approved_at`. New GET
`erpocr_integration.duplicate_bill.get_status` (System Manager only). Fleet Vehicle `custom_ocr_section`
is re-anchored from `wesbank_cost_code` (a field fleet_management removed) to `driver_name`; no field
added or removed there.

**Current through v1.14.7** (2026-12-15: a new role "OCR Auditor", read at level 0 on OCR Import / Delivery Note / Fleet Slip / Statement only, no Desk, for read-only monitoring logins; no new method or field; assigned by an administrator, never by the app). v1.14.6 (2026-12-09, no surface change: audit fixes; a cross-drive archive move trashes the original; the /accounts sign-in title is now "OCR Accounts"). v1.14.5 (2026-12-09, no change for sibling apps: a Desk or REST save of OCR Import / Delivery Note / Fleet Slip / Statement may no longer change the file-origin fields, nor a client insert set the file pointers; `upload_fleet_slip` is unaffected and fleet_management only reads). v1.14.4 (2026-11-30, no surface change: 1.14.3's not-VAT-registered switch now refuses a VAT invoice whose lines carry no amount). v1.14.3 (2026-11-30, no surface change: an OCR Settings switch for companies that are not VAT-registered, ADR-0026; item-supplier learning skip logs as info). v1.14.2 (2026-11-06, no surface change: Gemini model default moves to `gemini-3.5-flash-lite` (ADR-0025) and a migrate patch moves sites off retired models; Jev trial default `jev-1.14.0`). v1.14.1 (2026-10-27, no surface change: email poll reads every message in the label; auto-draft skips a number held under the 2023 Unique setting). v1.14.0 (tagged 2026-10-26; LIVE on Star Pops + Cactus 2026-10-27 01:01, Empire Vending and erp-test still 1.13.1; see the delta at the top). v1.13.1 = `1deeb10` → `6a33044`, no surface change: a v16 query fix + an upload-screen fix; LIVE on Star Pops + Cactus since 2026-10-09 ~21:32 and on Empire Vending since 2026-10-09 14:27. v1.13.0 = `933895f` → `34b71e3`; duplicate check OFF on all three; its delta is at
the top of this file). Product baseline = tag `v1.12.0`, LIVE on both sites since the 2026-09-21 train, architect
probe-verified 2026-09-22; it carries v1.11.0, which never deployed on its own list. Historical context from the
v1.10.0 baseline (`39b9562`) follows.

**v1.12.0 delta (Q17 — Jev shadow trial): no new or changed WHITELISTED method (still 33); ONE new outbound
HTTP dependency, no inbound surface change.** `tasks/jev_shadow.py` (enqueued from `api.gemini_process`, never
called directly) makes an outbound `POST https://api.typesafe.ai/v1/systemone` when
`OCR Settings.enable_jev_shadow` is on — a NEW third-party processor this app sends data to (supplier name as
printed, VAT number if present, candidate supplier names/aliases), gated off by default and by Willie's
2026-09-19 POPIA/vendor clearance recorded in Q17. No new field is READABLE by any existing consumer at
permlevel 0 — the new `jev_*` fields on OCR Import are permlevel-1, System Manager read only (OCR Manager,
the role any cross-app integration would realistically read through, has no permlevel-1 grant). Nothing is
ever written to `supplier`/`supplier_match_status`/`status`/`items`/any auto-draft field, so this delta is
invisible to `fleet_management` and the `starpops_accounts` dashboard.

**v1.10.0 provider delta:** the existing
`upload_fleet_slip` write now has the explicit cookie-CSRF invariant below; no method, signature,
payload, response, permission, or token-auth change): §2c/§2a/§5/§6 reflect the D0
driver-perm widening (`upload_fleet_slip` accepts the plain `Driver` role, endpoint-scoped) and
the owner-scoped idempotent replay (ADR-0006/ADR-0007). §3a records the v1.7.0
`starpops_accounts` SPA fold-in — a read-only `/accounts` dashboard consuming OCR doctypes via
generic `frappe.client` only, **no new whitelisted surface** (ADR-0010/ADR-0011). **v1.8.0
delta: ONE new §2a method, `fleet_api.bulk_mark_recorded`** (32 → 33) — an own-Desk list-action
helper, not a cross-app contract; no §3/§4 field changes, but note the **§3 semantics change**:
`OCR Fleet Slip.expense_account` is **blank on new Fleet Card slips** since v1.8.0 (Q6 — flag
emitted to the fleet architect). See [docs/architecture/DECISIONS.md](docs/architecture/DECISIONS.md).

**v1.10.1 delta: NONE.** The PO/PR UOM-inheritance fix (ADR-0020) changed only how PI/PR lines are
built internally — no method, signature, payload, response, permission, or field change.

**v1.10.2 delta (ADR-0021): no new method (still 33); ONE permission-posture change + ONE new field.**
(a) §2 `api.retry_gemini_extraction` keeps its signature but now also accepts `Needs Review`/`Matched`
records — that widening is gated on **System Manager** and refused once a PI/PR/JE is linked, so an
ordinary OCR-Manager consumer sees today's `Error`-only behaviour unchanged. (b) **§3 field addition:**
`OCR Import Item.discount_percentage` (Percent) — additive and nullable; existing consumers reading
that child table are unaffected, but a consumer recomputing a line total should now read `amount` as
authoritative rather than `qty × rate` (the same rule this app's own builders adopted). No §4
Custom-Field or §2c provider-contract change.

**v1.10.3 delta: NONE.** Three internal items — an `/apps` back-link in the `/accounts` SPA header
(kiosk mode; UI only), removal of `db.commit()` from the two Purchase Invoice `doc_events` handlers
for fleet slips (v16 R11 — the hooks still fire and still flip the slip's status; they simply no
longer commit mid-transaction), and `order_by` pinned on five order-dependent queries (v16 R8). No
method, signature, payload, response, permission, or field change; still 33 methods. **Note for the
tablet roster:** the three drivers who held `OCR Fleet Slip Reader`/`OCR Fleet Driver` on prod were
stripped 2026-08-27 — those roles were pre-D0 leftovers; `upload_fleet_slip` keys on plain `Driver`
(§2c) and is unaffected.

**v1.10.4 delta: no method change (still 33); ONE property change consumers may notice.** (a) The three
OCR roles are now **seeded create-only** in `after_install`/`after_migrate` instead of shipped as
`fixtures/role.json` — a Role fixture was delete+reinserted on every sibling app's Press migrate,
reverting operator edits to the role docs. Same three roles, same values; nothing to mirror.
(b) `cost_center` on `OCR Import` / `OCR Import Item` / `OCR Service Mapping` and the planted
`Fleet Vehicle.custom_cost_center` now carry **`ignore_user_permissions: 1`** (as `OCR Fleet Slip.cost_center`
already did) — a Cost Center User Permission no longer filters those lists for its holder. A consumer that
was (unknowingly) relying on that filtering as a scoping mechanism should say so; `company` remains a
deliberate, ungated single-company boundary.

**v1.11.0 delta: none.** Fix A (submit-time learning off the existing PI/PR/JE `on_submit` doc_event)
and Fix B (a zero-value line no longer blocks `_update_status`/auto-draft/the built PI) are both
internal to matching/auto-draft/PI-building — no new or changed whitelisted method, no payload/response
shape change, no new field, no permission-posture change. Still 33 methods.

**v1.10.0 ERP-P2-2 delta (ADR-0017):** the existing §2c provider write now explicitly fails
closed for cookie-authenticated requests unless an initialized session CSRF token matches the
standard Frappe header. No method, signature, payload, response, permission, or token-auth change.

**v1.7.0 fold-in (ADR-0010) — no new whitelisted surface.** The `starpops_accounts` read-only
React dashboard now ships *inside* this app at `/accounts` (§3a). It adds a website route, an
`/apps` tile whose visibility is gated by a `has_permission` callback
(`erpocr_integration.dashboard.permission.has_app_permission` — **NOT** a `@frappe.whitelist`
method), and reads OCR data via generic `frappe.client` `get_count`/`get_list` only. The §2
whitelisted count is unchanged (32).

`erpocr_integration` is an **underlying app, not a shell** — it knows nothing of its
consumers. Its only cross-app coupling is a **soft, runtime feature-detected** integration
with `fleet_management` via ERPNext Custom Fields (§4). There is **no `required_apps`** in
`hooks.py`; install order is irrelevant and either app works standalone.

---

## 1. Dependency posture
- **No hard dependency** on any sibling app (verified: no `required_apps`, no
  `import fleet_management`/`starpops*` in code).
- **Consumers read-only, via REST** — `fleet_management` (`monthly_summary.py` reads OCR Fleet
  Slips) and the Fleet Dashboard (see [FLEET_DASHBOARD_DATA_SPEC.md](FLEET_DASHBOARD_DATA_SPEC.md)).
  (`starpops_accounts` was folded *into* this app at v1.7.0 — it is now an in-app read consumer,
  §3a, not a separate app.) This app imports/references none of them.
- Arrow direction is clean: consumers → erpocr_integration. Never the reverse.

## 2. Whitelisted RPC endpoints (34 total; **0 `allow_guest`**)

### 2a. Module-level endpoints (`frappe.call` method paths)
| Method path | HTTP | Guard | Purpose |
|---|---|---|---|
| `erpocr_integration.stats_api.get_ocr_stats` | GET | **System Manager / Accounts Manager only** | Aggregated processing stats — *the one endpoint intended for an external dashboard consumer* |
| `erpocr_integration.statement_api.rereconcile_statement` | POST-ish | OCR Statement write | Re-run statement reconciliation after manual supplier change |
| `erpocr_integration.duplicate_bill.get_status` | GET | **System Manager only** | v1.13.0: duplicate-invoice protection report for the OCR Settings form |
| `erpocr_integration.api.upload_pdf` | POST | create perm on OCR Import | Manual file upload |
| `erpocr_integration.api.retry_gemini_extraction` | POST | OCR Import write; **+ System Manager** when status ≠ `Error` | Retry a failed extraction (any holder of write perm), or — since v1.10.2 — **re-extract** a `Needs Review`/`Matched` record, which additionally requires **System Manager** and is refused outright once a PI/PR/JE is linked. Signature unchanged. |
| `erpocr_integration.api.check_duplicates` | GET | OCR Import perm | Duplicate detection pre-create |
| `erpocr_integration.api.get_open_purchase_orders` | GET | read | PO picker (UI) |
| `erpocr_integration.api.get_purchase_receipts_for_po` | GET | read | PR picker (UI) |
| `erpocr_integration.api.purchase_receipt_link_query` | GET | read | PR link-field query (UI) |
| `erpocr_integration.api.match_po_items` | GET | per-doc read | PO item match (UI) |
| `erpocr_integration.api.match_pr_items` | GET | per-doc read | PR item match (UI) |
| `erpocr_integration.dn_api.retry_dn_extraction` | POST | OCR DN perm | Retry DN extraction |
| `erpocr_integration.dn_api.get_open_purchase_orders_for_dn` | GET | read | DN PO picker (UI) |
| `erpocr_integration.dn_api.match_dn_po_items` | GET | per-doc read | DN PO item match (UI) |
| `erpocr_integration.fleet_api.retry_fleet_extraction` | POST | OCR Fleet Slip perm | Retry fleet extraction |
| `erpocr_integration.fleet_api.bulk_mark_recorded` | POST | OCR Fleet Slip write (doctype) + per-row `mark_recorded()` guards | v1.8.0: bulk-close Matched Fleet Card slips (list action; server re-validates every row; ≤200/call; UI helper, not a cross-app contract) |
| `erpocr_integration.fleet_api.route_to_invoice_pipeline` | POST | OCR Fleet Slip write (per-doc) + OCR Import create | Re-route mis-foldered slip to invoice pipeline |
| `erpocr_integration.fleet_api.upload_fleet_slip` | **POST** | **Initialized matching CSRF token for cookie auth**, then OCR Fleet Slip create OR plain `Driver` role (driver shell; D0); token auth preserved | Phone-captured fleet-slip upload — idempotent, async, recon-only (§2c) |
| `erpocr_integration.tasks.drive_integration.test_drive_connection` | POST | System Manager | Config self-test |
| `erpocr_integration.tasks.email_monitor.trigger_email_check` | POST | System Manager | Manual email poll |

### 2b. DocType controller methods (Desk-form actions — invoked via `run_doc_method`)
**Intended for this app's own Desk JS only — NOT a cross-app contract.** Each enforces
status + `document_type` + cross-document lock guards (see CLAUDE.md → *Server-Side Guards*).

- **OCR Import**: `create_purchase_invoice`, `create_purchase_receipt`, `create_journal_entry`, `unlink_document`, `mark_no_action`
- **OCR Delivery Note**: `create_purchase_order`, `create_purchase_receipt`, `unlink_document`, `mark_no_action`
- **OCR Fleet Slip**: `create_purchase_invoice`, `mark_recorded`, `unlink_document`, `mark_no_action`
- **OCR Statement**: `mark_reviewed`

### 2c. Driver-shell fleet-slip upload contract (P4 — the one deliberate cross-app *write* surface here)

`erpocr_integration.fleet_api.upload_fleet_slip` — a shell-agnostic POST that lands a
phone-captured fleet slip as an **OCR Fleet Slip recon record** (image attached, Gemini
extraction queued async). Consumed by the `driver_ui_shell` Fleet-Slip screen; this app stays
unaware of the shell.

```
upload_fleet_slip(client_request_id, fleet_vehicle=None, vehicle_registration=None, captured_at=None)
  @frappe.whitelist(methods=["POST"])   # multipart/form-data — binary `file` field (JPEG/PNG/PDF)

Returns (same shape fresh + idempotent replay):
  {"ocr_fleet_slip": <OCR-FS-…>, "status": <str>, "client_request_id": <uuid>, "duplicate": bool}
```

- **Recon-only, never invoice.** Creates an OCR Fleet Slip with `purchase_invoice` NULL (the
  v1.2.0 invariant). The endpoint is structurally incapable of creating/feeding a Purchase
  Invoice or an OCR Import — its permission gate never consults OCR Import.
- **Cookie-authenticated writes fail closed on CSRF (ADR-0017).** Before permission, idempotency,
  file, or database work, the endpoint requires an already-initialized
  `frappe.session.data.csrf_token` to match the `X-Frappe-CSRF-Token` request header using a
  constant-time comparison. A missing server token, missing header, or mismatch raises Frappe's
  normal `CSRFTokenError`; the mutation never mints a token. Validated API-token/OAuth clients keep
  their established no-CSRF-header behavior.
- **Permission posture (v1.6.0; D0 2026-07-06): `OCR Fleet Slip` create OR the plain
  `Driver` role.** Possession-based driver writes accept `Driver` — the same posture as
  `fleet_management.api.submit_vehicle_inspection` — so real drivers need **no site-level
  role provisioning**. The widening is endpoint-scoped (an in-code role check, not a
  doctype-perm row): Desk posture is unchanged, and a Custom-DocPerm shadow on the doctype
  cannot disable it. The `OCR Fleet Driver` role (§5) still passes via the doctype perm and
  remains the belt-and-braces grant in deploy runbooks. Guest denied explicitly.
- **Idempotency = the R-B house write-contract template, verbatim.** A client UUID
  (`client_request_id`) under a DB **nullable-unique** constraint; **insert-and-catch** the
  unique violation (not check-then-insert) + **full** `frappe.db.rollback()` (REPEATABLE-READ
  correctness) → a 3G retry returns the original slip with `duplicate: true`. Identical shape to
  `fleet_management.api.submit_vehicle_inspection` (P3) — see that repo's
  `handback-p3-inspection-contract-2026-06-11.md`. NULL for Drive/Desk slips (multiple NULLs
  coexist), so the Drive pipeline is untouched. **Replay is owner-scoped (v1.6.0):** only the
  user who created the slip receives the duplicate envelope; any other authenticated caller
  presenting the key gets a PermissionError (never the slip's name/status). The shell generates
  the UUID per capture on one device, so a legitimate replay is always same-user.
- **Fail-safe provider fork.** `posting_mode` derives from the vehicle's
  `custom_fleet_card_provider`. If the provider is missing the slip lands in **Needs Review**
  with a blank `posting_mode`/supplier (and the PI guard `posting_mode != "Direct Expense"`
  blocks any invoice) — **never silently routed toward the invoice path**. The recon-vs-invoice
  fork must not depend on a data field being perfectly maintained. (Applies to shell-sourced
  slips throughout, incl. async OCR re-matching; the Drive path keeps its Direct-Expense
  fallback.)
- **Driver-supplied vehicle beats plate-OCR.** A supplied `fleet_vehicle` is set + marked
  `Confirmed`; async extraction does **not** re-match (it would clobber the driver's pick).
- **`captured_at`** = device-truth capture time, stored distinctly from the server creation
  timestamp (offline-queued uploads arrive late).
- **File:** multipart binary (not base64), **≤2MB** server-enforced (the contract's own
  boundary, tighter than the 10MB invoice uploader), magic-byte validated, stored as a
  **private** `File` → office-visible via OCR Manager read perm, never publicly exposed.
- **`source_type` vocabulary (the source discriminator — set as a constant, NEVER from client
  input):** `"Gemini Drive Scan"` (Drive poll) · `"Gemini Shell Upload"` (this contract).
  Consumers must treat `source_type` as the discriminator. **As of P4 T1, no consumer reads it**
  — `fleet_management` (`monthly_summary.py`, Fuel Efficiency Tracker) consumes slips by record
  (`fleet_vehicle` + `transaction_date` + `status`), so an API slip and a Drive slip are
  identical to downstream code except this field. If a consumer ever starts discriminating on
  it, these two values are the whole vocabulary.
- **Forward notes — the shared phone photo/upload contract (designed once, separately; not built
  here).** The shell side names, but this contract does not implement: client-side compression
  to **≤1.5MB** (long edge ~1280–1600px, JPEG q~0.7) before upload; an **offline IndexedDB
  queue** keyed on `client_request_id` (compressed blob + key + `captured_at`) that drains with
  backoff when signal returns — the idempotency key is what makes that drain safe. PODs (P6) and
  the Wesbank-recon consumption of API slips are out of P4 scope.

## 3. Data read surface (REST resource / `frappe.client.*`)
External consumers read these DocTypes; **their field names are the de-facto contract**:
- **OCR Fleet Slip** — read by `fleet_management` `monthly_summary.py` and the Fleet Dashboard. Field contract: [FLEET_DASHBOARD_DATA_SPEC.md](FLEET_DASHBOARD_DATA_SPEC.md).
- **OCR Statement / OCR Statement Item** — reconciliation results (status, `recon_status`, `matched_invoice`, `difference`).
- **OCR Import** — processing records / stats backing.

**3a — In-app `/accounts` dashboard (v1.7.0; Statement queue added v1.10.0, ADR-0010/0018).** The
folded-in React SPA reads **OCR Import / OCR Delivery Note / OCR Fleet Slip / OCR Statement** counts
and lists via generic `frappe.client`
(`get_count`/`get_list`), as the logged-in user — **read-only, no write path, no new whitelisted
method**. The `/apps` **tile** is gated by `erpocr_integration.dashboard.permission.has_app_permission`
(Administrator / System Manager / read on any of the original three); the `/accounts` **route itself is a
public www shell** — data is enforced per-user on every `frappe.client` call. Not an external
surface — a view onto this app's own data. Source: `frontend/`; built dist committed under `public/accounts/`.

## 4. Custom-Field integration contract (the real cross-app coupling)
All bidirectional, **feature-detected**, install-order-independent.

**4a — We PLANT on `Fleet Vehicle`** (gated `install.setup_optional_custom_fields()` — NOT fixtures; a Custom Field fixture parented on an optional-app doctype breaks standalone install. Read when matching a vehicle):
| Field | Type → Options |
|---|---|
| `custom_fleet_card_provider` | Link → Supplier |
| `custom_fleet_control_account` | Link → Account |
| `custom_cost_center` | Link → Cost Center |
| `custom_ocr_section`, `custom_column_break_ocr` | layout |

Guard: `frappe.db.exists("DocType", "Fleet Vehicle")`.

**4b — We PLANT on `OCR Import`** as a **conditional Custom Field, NOT doctype JSON**
(`install.py` `setup_optional_custom_fields()`, gated on Fleet Vehicle existing; wired to
`after_install` + `after_migrate`):
- `fleet_vehicle` (Link → Fleet Vehicle)

> Rationale (load-bearing): a `Link → <optional-app doctype>` declared in doctype JSON breaks
> meta resolution on sites without that app. Always use the conditional Custom Field pattern.

**4c — `fleet_management` PLANTS `custom_fleet_vehicle` on `Purchase Invoice`; we POPULATE it**
on OCR-built fuel/toll PIs:
- Feature-detected via `frappe.get_meta("Purchase Invoice").has_field("custom_fleet_vehicle")`.
- Backfill: `patches/v1_0_5/backfill_fleet_pi_vehicle.py`.
- If `fleet_management` is absent, the field doesn't exist and population is skipped silently.

## 5. Roles (seeded create-only by `install._seed_roles` — NOT a fixture since v1.10.4)
- **OCR Manager** — operations: review imports, create documents.
- **OCR Fleet Slip Reader** — read + write (no create/delete) on fleet slip data (Desk review).
- **OCR Fleet Driver** (P4) — **create on OCR Fleet Slip ONLY**, reads `if_owner`-scoped, no
  Desk access. Was the sole driver-shell upload identity until v1.6.0; **since D0 the §2c
  endpoint also accepts the plain `Driver` role**, so this role is no longer required for
  uploads — it remains the belt-and-braces grant (and the way to give a driver `if_owner`
  Desk read of their own slips). Deliberately NOT granted OCR Import create, so a
  driver can never open the invoice surface. (Note: the existing `OCR Fleet Slip Reader` grants
  broad read+write on *all* slips — if a driver should be strictly own-slips-only, assign
  `OCR Fleet Driver` and NOT Reader; deployment/shell decision.)
- Stats endpoint (§2a) is gated separately to **System Manager / Accounts Manager**.

## 6. Stability / change policy
- **Load-bearing contract**: the Custom-Field names in §4, the read-surface field names in §3,
  the §2c upload contract (signature + return shape + `client_request_id` field +
  `source_type` vocabulary). Changing them requires coordinating with `fleet_management`, the
  Fleet Dashboard, and the `driver_ui_shell`.
- **Internal / unstable for external callers**: the §2b controller actions (this app's Desk
  surface). §2a methods are stable but mostly UI helpers — only `get_ocr_stats` is a
  deliberate consumer endpoint.
- Keep this file in sync when adding/renaming a whitelisted method or a cross-app Custom Field.
