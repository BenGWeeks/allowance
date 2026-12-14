# Allowance - An [LNbits](https://github.com/lnbits/lnbits) Extension

[![CodeRabbit Pull Request Reviews](https://img.shields.io/coderabbit/prs/github/BenGWeeks/allowance?utm_source=oss&utm_medium=github&utm_campaign=BenGWeeks%2Fallowance&labelColor=171717&color=FF570A&label=CodeRabbit+Reviews)](https://coderabbit.ai)

![Allowance Extension Banner](static/image/banner_cropped.png)

Allowance schedules recurring Lightning payments from an LNbits wallet to a Lightning address or LNURL-pay endpoint. It supports amounts in sats or fiat, anchored schedules and payment diagnostics.

### Screenshots

| Allowance Management | Transaction History | Edit Allowance |
|:---:|:---:|:---:|
| ![Allowance Management](static/image/1.jpeg) | ![Transaction History](static/image/2.jpeg) | ![Edit Allowance](static/image/3.jpeg) |

### Installation

Requires LNbits 1.7.0 or later (Pydantic 2). Releases up to 1.2.1 support LNbits 1.6.x only. LNbits says funds on versions before 1.7.0 are at risk of theft ([security update](https://news.lnbits.com/news/lnbits-1-7-0-security-update)), so upgrade LNbits first. An Allowance 1.2.1 or earlier already installed on an LNbits 1.7 server fails to load and stops paying until you install 1.2.2 or later. Allowance is not yet vetted for the official registry. Add this custom source under Server → Extension Sources:

`https://raw.githubusercontent.com/BenGWeeks/allowance/main/extensions.json`

Install the latest stable Allowance release, activate it on the server and enable it for your user. Before upgrading, back up the LNbits databases and extension files, deactivate Allowance, install the release, restart LNbits and check scheduler health. See [installation](docs/installation.adoc) and [release preparation](docs/releasing.md).

### Features

- Minutely, hourly, daily, weekly, monthly and yearly schedules anchored to their original start and timezone.
- Sats or fiat amounts, converted through LNbits' configured rate providers at payment time.
- Per-occurrence payment history and bounded diagnostic logs.
- Bounded retries, pending-payment reconciliation and explicit payment of eligible failed or skipped occurrences.
- Wallet ownership checks and a public HTTPS policy for recipient endpoints.
- Sweeps: on a schedule, move what is left in a wallet into another wallet of the same account (see [Sweep remaining balance](#sweep-remaining-balance)).

### Sweep remaining balance

A sweep is a schedule of type **Sweep remaining balance**. At each scheduled time it
moves the sats left in one wallet ("Wallet to sweep from") into another wallet of the
**same LNbits account** ("Sweep into"). For example, an unspent weekly allowance can
return to the wallet that funds it, just before the next top-up.

- **Same account only.** The destination must be another plain (not shared) wallet
  owned by the same user as the source. This is checked when the sweep is created,
  when its destination changes or it is reactivated, and again at every run. A sweep
  cannot pay a Lightning address or a wallet
  of anyone else. Creating a sweep needs the source wallet's admin key, as for any
  allowance.
- **No network, no fee.** The extension creates an internal invoice on the destination
  and pays it from the source. No HTTP request or Lightning routing is involved, so
  the amount is exact. If the server charges a service fee on internal payments, the
  amount is reduced so that amount plus fee fits.
- **Only old sats move.** Sats received at or after the scheduled time are never
  swept, even when the sweep runs late (after downtime, or as an automatic retry). So a
  sweep at 08:55 cannot take a top-up that arrives at 09:00, whichever runs first.
  "Leave sats received in the last N minutes" widens this: anything received in the N
  minutes before the scheduled time stays too. Use it as a safety margin when the
  sweep and the top-up are on different schedules or time zones. If 1000 or more
  payments were received in the window that is checked, the sweep is refused rather
  than risk counting new sats as old.
- **Capped.** "Sweep at most (sats)" is the most one sweep may move. Anything above
  it stays in the wallet and the occurrence log says so (`sweep_capped`).
- **Nothing to sweep.** When nothing old is left (or less than 1 sat), the occurrence
  is recorded as **Nothing to sweep**. No invoice or payment is made and nothing is
  retried.
- **Retries.** A sweep that was not sent (for example the person spent sats between
  the balance check and the payment, or the destination was deleted) is retried like
  any unsent payment, with a fresh balance and a fresh invoice. An internal payment is
  recorded in one step, so "no outgoing payment on the source wallet" reliably means
  "not sent".
- **History.** Each sweep is one outgoing payment on the source and one incoming
  payment on the destination, tagged `allowance`, with the allowance's message as
  the memo. The extension's history shows the result per occurrence.

The type cannot change after creation. Choose the schedule's **time zone** explicitly
in the dialog: a sweep that must run before another schedule's payment should use the
same zone, or the two can drift apart by an hour when summer time starts.

**Downgrading.** Before 1.3.0 a sweep row reads as a payment to an empty Lightning
address: its attempts fail at the address lookup and nothing is paid. Pause or delete
sweeps before downgrading.

**Do not sweep a wallet that pays scheduled payments.** A sweep empties its source
wallet; a payment allowance on the same wallet then fails for lack of funds, and one
that was already claimed can be left as an unresolved payment to check by hand. Sweep
the wallets that receive allowances, not the wallet that funds them.

**Names.** If another tool manages its schedules by a name prefix, give sweep rows a
different prefix (for example `sweep:<id>`) so that tool never treats a sweep as one
of its own schedules.

### Development and testing

The repository Compose file provides FakeWallet instances on ports 5002 and 5003. Its image uses the moving `latest` tag; select a tested stable LNbits image before starting it. Use separate development data and wallets.

```bash
docker compose up -d lnbits-dev
```

The development service mounts this repository as the extension source. Restart LNbits after Python changes; a file update alone does not reload running modules. The native installer cannot replace the root of this bind mount, so test archive installation in the disposable installation checks.

Use the [testing guide](docs/testing.adoc) for offline regressions, PostgreSQL, native installation and Playwright tests. The older API and Node scripts are manual tools, not the CI regression suite; some can create active allowances or send payments.

### Documentation

- [Installation](docs/installation.adoc)
- [FAQs](docs/faqs.adoc), also available in the extension beneath Usage Guide
- [Testing](docs/testing.adoc)
- [Troubleshooting](docs/troubleshooting.adoc)
- [Release preparation](docs/releasing.md)

### Recurrence timing

New schedules use the IANA time zone chosen in the dialog (the browser's zone by
default) and keep it; it cannot be changed later. Daily, weekly, monthly and yearly
payments follow that local calendar; hourly and minutely intervals use elapsed time.
Monthly dates clamp in shorter months (January 31 → February 28/29 → March 31).
At a spring DST gap the payment moves forward by the gap; an autumn repeated time
occurs once, at its first occurrence. Existing schedules retain UTC on upgrade.
The worker polls every 60 seconds; polling delay does not shift the schedule.

After downtime or reactivation, an overdue allowance gets one attempt; older missed
periods are skipped. Confirmed unsent attempts retry after 1, 2, 4, 8, 16, 32 and
then 60 minutes, until the next occurrence or 24 hours after the first failure,
whichever comes first. Confirmed terminal outgoing failures advance the schedule.
Unknown outcomes retain their invoice identity and never request another invoice.
When a retry window expires, the following occurrence keeps its own payment attempt.
Editing an allowance resets its unsent retry backoff without releasing a pending claim.
Paused or expired claims are still checked for settlement without sending payments.

Only the invocation that called LNbits may release a claim after an exception,
and only after a global payment lookup confirms there is no outgoing record.
Claims left by cancellation, a crash or a database lookup failure require operator
investigation. Age alone cannot prove that a suspended sender will not resume.
Stop the extension and verify the invoice hash against LNbits and the funding
source before repairing such a claim; never clear it merely to retry a payment.

The scheduler polls independently of payment completion, with one in-flight
worker per wallet and up to eight overall. Each worker takes at most five rows;
wallets and rows rotate between turns so a backlog cannot monopolize scheduling.
Free slots are refilled immediately; unchanged pending rows are checked at most
once a minute. New due work is fetched at least once per minute.
Claimed payments have no extension-imposed cancelling timeout. New creation is limited to 100 allowances per wallet;
existing records are retained. Invalid stored rows are logged and skipped so they
cannot stop other users' payments. Operators must repair those rows separately.
The manual `/trigger` endpoint and unused public template routes have been removed.

### LNbits compatibility

The Python extension targets LNbits 1.7.x (tested by CI on 1.7.0 and the latest stable release), with Python 3.10–3.12. It uses LNbits' task manager, wallet
authentication wrapper, and configured fiat-rate providers. LNbits 1.7 moved to
Pydantic 2, so the declared minimum is 1.7.0; every earlier release in
`extensions.json` is capped with `max_lnbits_version` 1.7.0.

This remains a native Python extension, not a sandboxed WASM component. Porting
to WASM requires replacing direct database, HTTP and payment-service access with
permission-scoped host APIs and a migration strategy for existing allowances.

### Automated pull-request checks

`Allowance checks` runs on every PR, main/develop push, manual invocation, and
weekly. It discovers real unit tests and fails if none are found. Tests run in
the official LNbits 1.7.0 and latest stable release images (deduplicated),
with networking disabled, a read-only checkout, and disposable SQLite data.
Payment/HTTP interactions are mocked; these checks cannot send real payments.
The suite covers calendar recurrence, worker timing, authorization, wallet/task
integration, and database persistence. Formatting and lint errors fail CI.

Run the same suite locally:

```bash
docker run --rm --network none \
  -e LNBITS_DATA_FOLDER=/tmp/allowance-tests \
  -e LOGURU_LEVEL=ERROR \
  -v "$PWD:/app/lnbits/extensions/allowance:ro" \
  lnbits/lnbits:v1.7.1 /app/.venv/bin/python \
  /app/lnbits/extensions/allowance/tests/run_unit_tests.py
```

The historical network/API/browser scripts remain available for manual dev
testing. CI covers SQLite and PostgreSQL; browser tests run explicitly on dev. Configure the
`Allowance checks passed` as the required branch-protection check. It aggregates
all matrix, PostgreSQL and quality jobs under a stable name.

The obsolete automatic Claude-review workflow was removed because its configured
model is unavailable. CodeRabbit reviews require enabling the GitHub App for this
repository; comments requesting a review alone do not install the app.

`.coderabbit.yaml` enables review of stacked PRs targeting `fix/*` or `ci/*`,
as well as the default branch and `develop`, once the app has repository access.

### Dev browser verification

The Playwright lifecycle test creates an **inactive** monthly allowance, edits its
name, amount and memo, reloads to verify persistence and unchanged schedule dates,
then deletes it through the UI. API assertions confirm each result; cleanup only
removes the record created by that run. It does not test Lightning settlement.

Set `TEST_LNBITS_URL`, `LNBITS_ADMIN_USERNAME`, `LNBITS_ADMIN_PASSWORD` and
`RECEIVING_WALLET_NAME`, `PAYLINK_EMAIL`, `ALLOWANCE_TEST_CREATE_AMOUNT` and `ALLOWANCE_TEST_EDIT_AMOUNT`
(positive integer sats) in the ignored root `.env.local` or environment. Use an initialized
dev instance with Allowance enabled and a wallet. Use a test recipient ending in
`.invalid` for this inactive CRUD test.

```bash
cd tests
npm ci
npx playwright install chromium
# Set this explicitly to the same dev URL as TEST_LNBITS_URL:
export ALLOWANCE_UI_TEST_CONFIRM="$(node -p 'require("./ui/auth-helper").getConfig().baseUrl')"
npx playwright test --project=chromium
```

Screenshots and the HTML report are stored locally in ignored test output folders.
Do not publish artifacts containing account information. Browser tests are run
explicitly against dev; CI runs offline unit/SQLite regressions plus PostgreSQL
regressions in disposable containers (`bash tests/run_postgres_tests.sh`).

### Unresolved payments

A **Pending** badge means an invoice has been claimed but its final outcome is
not yet known. Use **Check payment status** to query LNbits without sending a new
payment. This also works while the allowance is paused. Once a terminal status is
confirmed, the schedule advances from its original anchor, skipping missed periods.
An explicit LNbits payment rejection is terminal; timeouts and unknown errors are not.

If LNbits has no payment record (for example after a crash during submission), the
claim stays protected. The server operator must verify the funding-source payment
before changing that claim. Clearing the error message does not release it. Pausing
prevents new claims but cannot cancel a payment already submitted to Lightning.

### LNURL network policy

Lightning-address discovery and invoice callbacks use public HTTPS endpoints on
port 443 with IPv4 connectivity. IPv6-only endpoints are unsupported; IPv4-only
egress prevents host-specific NAT64 translation from bypassing address checks. Private, loopback, link-local, multicast and translated IP destinations,
credentials in URLs, and redirects are rejected. DNS results are validated at
connection time and the connection is pinned to the validated IP while preserving
TLS hostname verification. Requests have a ten-second total deadline and a 256 KiB
response limit. Onion LNURL services are unsupported.
Returned invoices must contain exactly the requested millisatoshi amount.

For split DNS, the server operator can explicitly trust exact hostname/private IPv4
pairs using the container environment variable `ALLOWANCE_TRUSTED_LNURL_DESTINATIONS`:

```yaml
environment:
  ALLOWANCE_TRUSTED_LNURL_DESTINATIONS: '{"payments.example.com":["192.168.1.89"]}'
```

Recreate the container after changing its environment. This setting is unavailable
through the allowance API. Only list services you control and trust: allowances can
request HTTPS paths on those services. Wildcards, CIDR ranges, loopback, link-local,
IPv6, HTTP, other ports and redirects remain unsupported. Only RFC1918 IPv4 addresses
are accepted in this policy; malformed configuration rejects requests. Each DNS
answer must be public or explicitly approved for that exact hostname. Connections
remain pinned to checked addresses, with normal certificate and hostname validation.
Invoice callbacks are checked independently; a different private callback hostname
needs its own explicit entry. Never add a broad internal network exception.

Before release, resolve every existing recipient from inside the target container
and perform read-only LNURL metadata discovery using the candidate policy. Do not
request invoices or send payments as part of this preflight. On isolated dev, test
an actual scheduled FakeWallet payment and a realistic split-DNS HTTPS endpoint,
then verify history and the next scheduled date. Passing UI and heartbeat checks
alone does not demonstrate payment delivery.


### Operational monitoring

The allowance screen shows **Last Success**, the latest 50 completed attempts in
**Payment history**, and warnings for overdue payments, unresolved claims or a
stale scheduler. History starts when this update is installed; earlier payments
remain in LNbits wallet history. Deleting an allowance also deletes its extension
history. The history API supports `limit` (1–100) and `offset` for older entries.

Payment history also shows the current error, automatic retry time and a diagnostic
log of failures, retry scheduling and completion. It displays the latest 50 log
entries and retains up to 200 per allowance. Older errors cannot be reconstructed.
`GET /allowance/api/v1/allowance/{id}/logs` uses the owning wallet's invoice key
and supports `limit` (1–100) and `offset`. Logs contain fixed diagnostic messages,
not raw exception text, invoices or wallet credentials. Deleting the allowance
removes its logs. **Check payment status** is enabled only when an invoice is
pending; it does not retry a payment. Use **Refresh history** for updated diagnostics
or **Edit allowance** to correct the destination.

`GET /allowance/api/v1/health` accepts a wallet invoice key and reports only that
wallet's overdue/pending counts, plus scheduler health. A heartbeat older than
three minutes is unhealthy. Poll externally to detect an extension that is disabled
or fails to load, because a disabled extension cannot report its own health.

Run `python3 scripts/check_allowance_health.py` from your uptime monitor or cron
with `ALLOWANCE_URL` (the LNbits base URL) and `ALLOWANCE_INVOICE_KEY` supplied through
a protected environment file. Use one check per wallet that has allowances.
Exit code 0 means healthy; 2 means attention is required, including 404, authentication
failure, stale heartbeat or an unreachable server. Configure your monitor to alert
on nonzero exits. The script performs no writes or payments and never prints the key.
HTTPS is required except for loopback development URLs; redirects are rejected.

### Retrying a specific payment

Open **Payment history** for a compact list of scheduled payments. Choose
**Details** to see one payment’s retained attempts, failure reason and next action. Status distinguishes **Next payment**,
**Retry scheduled**, **Retry queued**, **Awaiting payment confirmation**, **Paid**, and ended retries.
The upcoming payment is labelled **Next payment** with the time remaining, and times
are shown in the browser's local time zone, which is named beside them. It offers no
retry until it is due.
**Check payment status** only reconciles an existing claim; it never resends.

**Retry this payment** requires an explicit confirmation showing the amount,
currency, recipient and original scheduled time. Fiat conversions use the rate at
retry time. The request queues one eligible occurrence for the worker; it does not
send synchronously. Duplicate requests and stale confirmations are rejected.

A current confirmed-unsent failure can be brought forward within its existing retry
window. An older failed occurrence can be retried only when it was never submitted,
the allowance is active, and no current payment is due or unresolved. Older records
without saved details cannot be retried through this action. Paid and uncertain
submitted payments are never eligible.

A retry is always sent with the allowance's current amount, currency, recipient and
message. If those were edited after the payment was scheduled, for example to correct
a wrong address, the details panel and the confirmation show both the recorded and
the current details, including the message, and the retry goes ahead only when the
current ones are confirmed. When the retry is paid, history records the details that
were paid; a retry that fails keeps the recorded ones.

An older retry temporarily occupies the worker's current occurrence while retaining
the regular next-payment date. Completion always restores that date. If the retry ran
up to or past it, that regular payment still gets its own attempt, like any overdue
payment; periods after it that were also missed are skipped. An allowance whose end
date has passed by then is finished instead, without that attempt. Its retry
window ends at the earlier of 24 hours or the regular next-payment date. Pause/resume
remains available, but payment details cannot change while an older retry is active.
A payment already submitted cannot be cancelled by pausing.

**Cancel retry**, shown on the payment being retried, ends an older retry before its
window closes, for example when the recipient address is wrong and must be edited.
Nothing is sent, the payment stays recorded as failed or skipped, the regular
next-payment date is restored (even if it has just passed) and payment details
become editable again. If that regular date has already passed, its payment is
attempted straight away with the current details, and the confirmation says so;
pause the allowance first if they need changing. It is refused while a submitted
payment awaits confirmation. A cancelled payment can be retried again later,
including after its details are edited.

The owning wallet's admin key is required for
`POST /allowance/api/v1/allowance/{id}/retry` with `scheduled_at` (epoch seconds),
`revision`, and `confirmed: true`. When the payment's recorded details differ from
the allowance's current ones, `use_current_details: true` is also required; the
`/occurrences` entry reports this as `details_changed`. Success returns 202; changed
or ineligible state returns 409. `POST /allowance/api/v1/allowance/{id}/retry/cancel` with `scheduled_at`
and `revision` (admin key) cancels that older retry; it returns 200, or 409 when there is no such
retry, the state changed or a payment is pending. The wallet-scoped `/occurrences`
endpoint provides eligibility reasons,
saved details and retained diagnostic events. Migration m009 adds saved details for
new outcomes; it does not invent snapshots for legacy history.

### Upgrading to 1.1.1

Version 1.1.1 fixes the migration import error when upgrading from 1.0.6 through
LNbits. Do not choose 1.1.0 for a UI upgrade.

Deactivate Allowance before installing the update, then restart LNbits immediately
after installation and check activation and scheduler health. LNbits can retain
old Python modules in memory even after reporting a successful installation;
the restart loads the candidate runtime and completes any deferred migrations.

If you already attempted 1.1.0 and installation failed, ask the server operator
to restore the previous extension files and restart LNbits before trying 1.1.1.
The failed attempt can leave broken migrations cached and remove the extension
files. Do not delete the extension database, reset its migration version, or clear
pending payment hashes. Back up the databases before recovery or upgrading.

### Preparing releases

See the [release guide](docs/releasing.md) for archive validation, draft releases,
restart-based upgrade checks and submitting to the LNbits extension registry.


### Paying a skipped occurrence

A skipped occurrence was deliberately passed over, such as when an operator resumes
an interrupted schedule without catching up. A blocked or unsuccessful payment is
a failure; it can subsequently be skipped during recovery. Skipping sends no funds.

In Payment history, open Details for a skipped occurrence and choose **Pay this
skipped occurrence**. Confirm the saved recipient and amount. The worker queues
that one payment, records the request and result against the original occurrence,
and preserves the regular schedule. Fiat amounts use the rate at payment time.
Failed entries continue to show **Retry this payment**.

A current confirmed-unsent failure can be retried within its retry window without
a historical snapshot. Older failed or skipped occurrences require unchanged saved
payment details. Both actions require no submitted or uncertain payment, and an
active allowance with no other due payment or older retry in progress. Older entries
without saved details cannot be paid through this action.
Payments made separately through the LNbits wallet are not linked automatically;
check wallet history before confirming if you may already have paid manually.
