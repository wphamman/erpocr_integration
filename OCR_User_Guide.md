# OCR Invoice Import — Accountant Guide

**For: Accounting team members who review imports and create documents**

---

## What This Does

The OCR Import tool reads supplier invoices (PDF or image) using AI and creates records in ERPNext with the extracted data. You review the data, confirm matches, and then create the appropriate document:

- **Purchase Invoice** — for service invoices, subscriptions, stock purchases
- **Purchase Receipt** — for receiving physical stock items into the warehouse
- **Journal Entry** — for expense receipts (restaurant bills, tolls, entertainment)

**Important:** The system only creates *drafts*. Nothing is posted or submitted automatically. You always review before anything hits the books.

---

## Part 1: Installation & Setup

### Installing the App

```bash
bench get-app https://github.com/wphamman/erpocr_integration
bench --site <site> install-app erpocr_integration
bench --site <site> migrate
bench restart
```

### Configuring OCR Settings

1. In the search bar, type **OCR Settings** and open it
2. Fill in the required settings:

**Gemini API**

| Field | What to Enter |
|---|---|
| **Gemini API Key** | Get from https://aistudio.google.com/apikey (starts with `AIza...`) |
| **Gemini Model** | Select **gemini-3.5-flash-lite** (recommended — fast and accurate) |

> **Free tier warning:** The Gemini free tier allows only 15 requests/minute and 1,500 requests/day. If you plan to process invoices in batch (via Drive scan or email), you will likely hit these limits. To avoid extraction failures, link a billing account to your Google AI project at [Google AI Studio](https://aistudio.google.com/apikey) > Settings. This upgrades to Tier 1 (~1,000 RPM) at minimal cost (~$0.0001 per invoice).

**ERPNext Defaults**

| Field | What to Enter |
|---|---|
| **Default Company** | Your company |
| **Default Warehouse** | Main receiving warehouse (e.g. "Main Warehouse - TC") |
| **Default Expense Account** | General expense account for service items |
| **Default Cost Center** | Main cost center |
| **Default Item** | A non-stock item used as a fallback when matching fails (optional). When set, unmatched lines auto-populate with this item and `match_status = "Suggested"`, so bulk-expense invoices can be reviewed in one pass without per-row clicks. Stock invoices: override the auto-populated rows back to the real stock code — your selection trains the system (see "How matching learns over time" below). |
| **Default Credit Account** | Default credit account for Journal Entries (e.g. Accounts Payable, Petty Cash, Bank) |

**Tax Templates**

| Field | What to Enter |
|---|---|
| **VAT Tax Template** | Your VAT purchase tax template (applied when tax is detected on the invoice) |
| **Non-VAT Tax Template** | Your non-VAT template (applied when no tax is detected) |
| **This Company Is Not VAT-Registered** | Tick only if this company can't claim VAT back: the VAT on each invoice is then included in each line's cost, with no separate VAT line |

**Matching**

| Field | What to Enter |
|---|---|
| **Matching Threshold** | Leave at **80** (minimum similarity score for fuzzy matching) |

3. Click **Save**

### Optional: Email Monitoring

1. Create or select an ERPNext **Email Account** with valid IMAP credentials (server, port, email, password)
2. **Disable "Enable Incoming"** on that Email Account — the OCR monitor makes its own IMAP connection and does not use Frappe's built-in email sync
3. In OCR Settings, check **Enable Email Monitoring** and select the Email Account
4. Save

The system will check this email account every hour for invoice attachments (PDF, JPEG, PNG).

### Optional: Google Drive Integration

1. In OCR Settings, check **Enable Drive Integration**
2. Paste your Google Cloud **Service Account JSON** key
3. Set **Archive Folder ID** — the Drive folder where processed files are archived (organised by Year/Month/Supplier)
4. Set **Scan Inbox Folder ID** — the Drive folder where uploaders drop new files (checked every 15 minutes)
5. Save

Make sure the service account has been granted access to both folders.

---

## Part 2: Reviewing Imports

### Finding Imports to Review

1. In the search bar, type **OCR Import** and press Enter
2. Filter by **Status = Needs Review** to see imports that need attention
3. Alternatively, use the **OCR Dashboard** (search "OCR Dashboard") for an overview with status cards

### Understanding the OCR Import Record

When you open an import, you'll see:

| Section | What's There |
|---|---|
| **Header** | Supplier (OCR name + matched ERPNext supplier), invoice number, dates, amounts |
| **Tax Template** | Auto-set based on whether VAT was detected on the invoice |
| **Confidence** | Colour-coded badge: Green (high) / Orange (medium) / Red (low) |
| **Items table** | Each line item with description, qty, rate, amount, and match status |
| **Document Type** | Set automatically when you use the Create menu (can also be set manually) |
| **Purchase Order section** | Optional PO/PR linking (see Part 4) |
| **Result section** | Links to created documents (PI/PR/JE) after creation |

### Confirming the Supplier

**If the Supplier field is already filled and correct:**
1. Change **Supplier Match Status** to **Confirmed**
2. Click **Save** — the system saves this as an alias for future auto-matching

**If the Supplier field is blank or wrong:**
1. Click the **Supplier** field and search for the correct supplier
2. Change **Supplier Match Status** to **Confirmed**
3. Click **Save** — the alias is saved for next time

**If the supplier doesn't exist in ERPNext yet:**
1. Create the supplier first (Buying > Supplier > New)
2. Come back to the OCR Import and select it

### Confirming Line Items

Look at the **Match Status** column in the Items table:

| Match Status | What It Means | What to Do |
|---|---|---|
| **Auto Matched** | System found the item via alias or exact match | Verify it's correct |
| **Suggested** | System found a close fuzzy match | Check carefully — might be wrong |
| **Service Mapped** | Matched via service mapping pattern | Verify the item, expense account, and cost center |
| **Unmatched** | No match found | Select the item manually |

For unmatched or incorrect items:
1. Click the **Item Code** field in that row
2. Search for and select the correct item
3. For service/expense items (not stock), also set the **Expense Account** and optionally the **Cost Center**
4. Change **Match Status** to **Confirmed**
5. Click **Save**

### How matching learns over time

Each time you save a row with **Match Status = Confirmed**, the system records what you picked so it can match it for you next time:

- **Description-based aliases** — the OCR text "STUD 63.5MM X 2.40" → the ERPNext item you picked. Used for any future supplier sending the same description.
- **Supplier product code mappings** — if the invoice included the supplier's own product code (e.g. "000060"), that code → ERPNext item is appended to the supplier's `Item Supplier` table on the Item master. Higher precision than description matching because it's scoped to that specific supplier.
- **Service mappings** — if you also set an Expense Account and Cost Center, the description pattern → item + GL account + cost center is saved.

You don't have to do anything to train the system — it builds up automatically as you process invoices. After a few weeks of confirmations, repeat suppliers should auto-match correctly with no manual edits.

If a row was filled with the **Default Item** (because nothing matched and you've configured one in OCR Settings), no aliases are saved for that row — it's just the catch-all. Override it to a real item if you want the system to learn the mapping.

---

## Part 3: Creating Documents

### Choose a Document Type

Use the **Create** dropdown at the top right of the form (next to Save). Choose one of:

| Option | When to Use |
|---|---|
| **Purchase Invoice** | Most invoices — services, subscriptions, stock purchases with or without PO |
| **Purchase Receipt** | Receiving physical stock items into the warehouse (all items must be stock items, status must be "Matched") |
| **Journal Entry** | Expense receipts — restaurant bills, toll slips, entertainment, petty cash |

One click handles everything: it sets the Document Type, saves the record, and creates the document draft. The OCR Import status changes to **Draft Created** and a link to the created document appears in the Result section.

### Reviewing and Submitting the Draft

Open the created document (click the link in the Result section) and:
1. Verify all details are correct
2. Make any needed adjustments
3. Submit the document when ready — the OCR Import status will automatically change to **Completed**

### Changing Your Mind (Unlink & Reset)

If you created the wrong document type (e.g. you created a Purchase Invoice but wanted a Purchase Receipt):

1. Go back to the OCR Import record
2. Click **Actions > Unlink & Reset**
3. Confirm — the draft document is deleted and the OCR Import resets to **Matched**
4. Now you can select a different document type and create again

This also works if a submitted document was cancelled — the OCR Import automatically resets to Matched and you can create a new document from it.

### Journal Entry — Additional Steps

When creating a Journal Entry:
1. Set Document Type to **Journal Entry**
2. The **Credit Account** field appears — set it to the appropriate account (e.g. Accounts Payable, Petty Cash, Bank). The system auto-fills this from OCR Settings if configured.
3. Ensure each item row has an **Expense Account** set
4. Click **Create Journal Entry**

The JE will have:
- A **debit line** for each item's expense account
- A separate **debit line** for VAT (if tax was detected)
- A single **credit line** to the credit account for the total

---

## Part 4: Purchase Order Linking (Optional)

If the invoice relates to an existing Purchase Order, you can link them before creating the Purchase Invoice. This closes the PO→PR→PI chain in ERPNext.

### Linking a Purchase Order

1. Make sure the **Supplier** field is set
2. Click **Actions > Find Open POs** — a dialog shows open POs for this supplier
3. Select the relevant PO
4. Click **Actions > Match PO Items** — the system auto-matches OCR items to PO items by item code
5. Review the matches in the dialog (see quantities and rates side by side)
6. Click **Apply Matches** to write the PO references to the items

### Linking a Purchase Receipt

If the PO already has a Purchase Receipt (goods already received):

1. After linking a PO, the **Purchase Receipt** field appears (under Purchase Order)
2. Select the PR — only PRs created against the selected PO are shown
3. The system auto-matches PR items and populates PR references on the items

When you then create a Purchase Invoice, the PI items will include both PO references (marks the PO as billed) and PR references (marks the PR as billed).

### When PO/PR Linking Matters

| Scenario | Link PO? | Link PR? |
|---|---|---|
| Invoice for goods received with PO and delivery note | Yes | Yes |
| Invoice for services with PO (no delivery) | Yes | No |
| Invoice without any PO | No | No |

---

## Part 5: The System Learns

Every time you confirm a supplier or item match, the system remembers it:

- **Supplier aliases** — OCR text → ERPNext supplier (e.g. "ABC Trading ( Pty ) Ltd" → "ABC Trading")
- **Item aliases** — OCR text → ERPNext item
- **Service mappings** — pattern-based rules for recurring services (can be set up in OCR Service Mapping)

The more invoices you process, the less manual work is needed. After a few invoices from the same supplier, most imports will be fully auto-matched.

### Coding generic / catch-all items

If you use a single catch-all item (e.g. a "Non-Stock" item) for many expense lines, the system still learns the **expense account** for each description you confirm — so the next identical line auto-codes itself.

For a supplier whose line descriptions change every time (a transport subcontractor where each line names a different route, driver, or vehicle), per-description learning never settles. For those, set up a **supplier default**:

1. Go to **OCR Service Mapping > New**
2. **Description Pattern**: enter a single `*`
3. **Supplier**: choose the supplier (required for a default)
4. **Item Code** + **Expense Account** (+ Cost Center): the coding to apply
5. Save

Now every line from that supplier that doesn't match a more specific rule is automatically coded to that account — so those imports reach **Matched** (and can auto-draft) instead of always needing review. Only use `*` together with a supplier.

---

## Status Reference

| Status | Meaning | Action Needed |
|---|---|---|
| **Pending** | Just uploaded, waiting to be processed | Wait — processing starts automatically |
| **Needs Review** | Data extracted, supplier or items need checking | Review and confirm matches, then create document |
| **Matched** | All suppliers and items auto-matched | Select document type and create the document |
| **Draft Created** | Document draft created, not yet submitted | Review and submit the draft in ERPNext |
| **Completed** | Draft has been submitted | All done |
| **Error** | Something went wrong during extraction | Check details, click Retry Extraction (works even for email-sourced imports), or re-upload |

---

## Where to Find Things

| What | Where |
|---|---|
| Upload a new invoice | OCR Import > New > Upload File (blue button in the top toolbar) |
| See all imports | OCR Import list (filter by status) |
| Review pending imports | OCR Import list > filter: Status = Needs Review |
| Created Purchase Invoices | Click the **Purchase Invoice** link on any Draft Created or Completed OCR Import |
| Created Purchase Receipts | Click the **Purchase Receipt** link on any Draft Created or Completed OCR Import |
| Created Journal Entries | Click the **Journal Entry** link on any Draft Created or Completed OCR Import |
| Supplier aliases | OCR Supplier Alias list |
| Item aliases | OCR Item Alias list |
| Service mappings | OCR Service Mapping list |
| Error logs | Error Log (filter by "OCR") |
| Settings | Search "OCR Settings" in the search bar |
| Dashboard | Search "OCR Dashboard" in the search bar |

---

## Troubleshooting

| Problem | What to Do |
|---|---|
| Status stuck on "Pending" for more than 5 minutes | The background job may have failed. Check Error Log, or try uploading again. |
| Retry shows "Original file not available" | This shouldn't happen for recent imports. All sources (manual upload, email, Drive) now save a copy of the file. For very old imports created before this fix, re-upload the file. |
| Many files failing with "429 Too Many Requests" | You've hit the Gemini API rate limit. The free tier only allows 15 requests/minute and 1,500/day. Link a billing account in Google AI Studio to upgrade to Tier 1 (1,000 RPM). Failed files will auto-retry on the next Drive scan poll (every 15 min). |
| Supplier not matching | The supplier name on the invoice may differ from ERPNext (e.g. "ABC Pty Ltd" vs "ABC (Pty) Ltd"). Select manually and confirm — next time it will match. |
| Items not matching | Item descriptions on invoices often differ from ERPNext item names. Confirm once and it learns. |
| Wrong amounts extracted | Unusual PDF formatting can confuse the AI. Edit the amounts on the OCR Import before creating the document. |
| Low confidence (red badge) | The file might be blurry, image-based, or have unusual formatting. Review all fields carefully. |
| "Upload File" button not showing | The button only appears on **new** (unsaved) OCR Import records. |
| "Create" menu not showing | The record status must be "Needs Review" or "Matched". For Purchase Receipt, status must be "Matched" (all items resolved). If a draft was already created (status "Draft Created"), use "Unlink & Reset" first. |
| Journal Entry won't create | Check that all items have an Expense Account set and a Credit Account is specified. |
| Can't find PRs for my PO | Only submitted Purchase Receipts with items linked to the selected PO are shown. |
