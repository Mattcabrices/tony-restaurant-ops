# Release notes

## December 26, 2026 — reports and reliability

- New reports over any dates: one item's sales, tips and what sells with it; sales and tips
  by table, server, channel, time of day or date; and who was clocked in. Percentages say
  what they are a share of.
- Added the bounded read-only Toast query language, its local history and
  `scripts/collect_toast_history.py`. An empty vendor response never erases a saved day.
- Whole pizzas now count on the day they are due, not the day ordered, and can be split into
  morning and night. **This changes pizza counts for days with preorders.** Sales still count
  on the day ordered.
- Once a business day has closed, a preorder placed that day counts in its sales.
- An expired ChatGPT token is always refreshed instead of waiting for a later hint.
- A Telegram reply that fails to send is retried, and one bad message no longer blocks later ones.
- `/writeup new` keeps earlier coaching drafts; only `/writeup clear` deletes them.
- Item searches match whole words, sizes and plurals, and offer similar names.
- New optional setting `closed_holidays`. No holiday is assumed closed by default.
- ezCater order reports are not included: this edition validates receipts only.

## November 24, 2026 — AI-first answering

- Ordinary chat now uses one AI tool loop; the keyword router, masked planner, dialogue
  metadata and guest-reply modules are removed. `/guest` and `/writeup` remain local.
- Cross-POS order search with similar names, tabs, contacts, items, amounts, rankings,
  explicit gaps and a local settled-day cache bound to the pizza-mapping version.
- Usage limits are reported as limits and retried by an owner question at most every
  30 minutes; facts already retrieved survive an AI failure.
- Guest contacts stay out of AI context by default. Outside-text tool limits are kept.
- Local answer traces, chat readable in the local database, and recent chat as context.

## November 4, 2026 — staged operator workspace

Added typed sales, receipt, amount-search, channel and forecast requests shared
by the dashboard and AI read tools. Forecasts expose rolling error and empirical
uncertainty; insufficient/stale data and unavailable isolation remain explicit.
Query metadata has its own additive schema. No package or schedule changes.
See OPERATOR-PLATFORM.md and OPERATOR-SCHEMA.sql.

## November 4, 2026 — staged order amount search

Read-only Toast searches can find receipts by order total, individual check total
or explicitly requested net sales. Projections exclude guest/contact/tab/payment
identities; split-check totals and combined order totals remain distinct. Coverage
and bounded-scan gaps are explicit. No new permissions, packages or schedules.

## November 2, 2026 — 0.2.0 alpha open-source runtime

Added bounded Toast time-window sales by dining option/order source and AI-callable ordinary conversation recall. Unknown channels remain explicit; private guest/coaching archives stay out of model context.

The reusable Windows operational source is now distributed in app/, alongside
the original portable example. Includes Toast/Clover/Telegram/monday/Sheets and
Outlook read adapters, R365 provider interfaces, research, approvals, memory and
coaching workflows. Account access, private catalogs and employer forms are not
included. See README and SELF-HOSTING.md for supported scope and setup.

## November 2, 2026 — private lookup reliability release

This public update documents the latest private application deployment. It does
not add live connectors or the private lookup implementation to the demo.

### Private application changes

- Unified read-only actuals retrieval across imported Clover aggregates, stored
  Toast observations and bounded live Toast recovery. Source-specific coverage,
  missing dates and freshness accompany the answer. Clover gross line sales and
  Toast net sales remain separate metrics.
- Persistent booking references retain only order identifiers, fulfillment dates
  and observation timestamps. Fresh reads detect changed dates and cancellations.
  Queries can target up to 366 business dates ahead. This index remembers observed
  bookings; it cannot guarantee discovery of old unchanged orders never returned
  by a source read.
- Repeated identical tool requests execute once per answer. Distinct reads,
  model rounds, HTTP pagination and time remain bounded. An unavailable narrative
  preserves retrieved facts rather than substituting an unrelated overview.
- Synthetic conversation and data-quality tests cover historical questions,
  follow-ups, missing dates, mixed metrics, unknown piece sizes, booking moves and
  cancellations, and source failures.

### Validation and scope

Private deployment validation passed 489 regression tests, 488 sandbox-compatible
tests and six Windows AppContainer denial probes. One real historical-sales
question returned an AI-written answer matching its imported source aggregate.
These private results are not the public demo's test count, proof of every natural
language phrasing, or proof of vendor completeness. They do not establish a clean
VM or remote CI run for the private deployment.

Existing communication channels and schedules were preserved. No new AI
subscription or scheduled model work was added. Outlook and Restaurant365 remain
dependent on account authorization; this release does not activate them.

This public commit contains documentation only. It includes no production code
bundle, credentials, account identifiers, operational records, recipes or private
communications. See [public-demo validation](VALIDATION.md) for checks performed
on this repository.
