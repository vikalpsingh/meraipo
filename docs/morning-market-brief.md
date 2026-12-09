# Premium market publication — December 9, 2026

New drafts use morning-premium-v1 and morning_market_premium.txt. All four verified
sections are combined in one long-form post, including observation timestamps,
sector returns and outlook details; there is no 280-character summarisation.
The app imposes a conservative 25,000 weighted-character ceiling only for this
market format. IPO, results, manual posts and legacy formats retain their limits.
The official create-post API permits text beyond 280 characters for Premium:
https://docs.x.com/x-api/posts/create-post

Deploy API, worker and web together. Generate or regenerate an unattempted market
draft and review it. Previously approved/queued posts retain their approved text.
No migration is needed. X account entitlement is ultimately enforced by X; rejected
or uncertain requests use existing failure handling, with no auto-splitting or
blind retry. No live entitlement or publication test was performed locally.

# Single-post market publication — December 8, 2026

New market research uses `morning_market_single.txt` and format `morning-single-v1`.
One root X post contains India, Global, Sectors and Outlook subheadings, report date,
and #Nifty #StockMarket. The server enforces a conservative 280-character budget
and verified observations for every section. Lower-priority levels/sector detail
may be omitted to fit; unsupported content is blocked. No replies are generated.
Hashtags identify the topic; reach is not guaranteed.

API and worker must deploy together, with the updated web preview. No database
migration is required. Generate a fresh draft, or regenerate an unattempted draft
from retained evidence, then review before publication. Existing approved/queued
threads are not silently rewritten; cancel those before switching. Published or
partially published threads retain their original recovery behavior. Analytics
keep the new format separate from old threads. IPO and company-results publishing
are unchanged. Roll back API/worker/web together if necessary.

## Previous format documentation

# MeraIPO Morning Market Brief — morning-v2

## December 7 prompt revision

New research uses `packages/providers/prompts/morning_market_v2.txt`, adapted to
our strict API schema. READY requires four ordered draft tweets; insufficient
evidence returns an empty tweet list. The server validates and rebuilds public
copy independently. The fourth post is Market Outlook, without MeraIPO branding
or a website link. New threads contain no URLs. Legacy drafts retain their format.

RBI repo rate is a separate observation, never GDP. Friday US closes remain
eligible on Monday; Asian live readings retain shorter freshness limits. Analytics
evaluate each format separately. Deploy API and worker images together, then
generate a new eligible test draft. Saved responses are not rerun automatically.
No migration is required for this revision. Roll back both images together.


## Architecture and implementation

The application already has FastAPI admin routes, encrypted X OAuth credentials,
OpenAI Responses with web search and strict structured output, PostgreSQL XPost
records, Redis operation locks, and minute-based Celery generation/outbox tasks.
No programmatic market-intelligence-plugin client or endpoint exists in the app;
this release reuses the Responses integration. It does not read ChatGPT chats.

Implementation stages:
1. Collect source-linked observations using the expanded Brief/Intelligence schema
   and MARKET_PROMPT in packages/providers/market_research.py.
2. Validate observation dates, allowlisted sources, contexts, units/metric identifiers,
   and percentage consistency when a prior value is available. Build deterministic
   public text in packages/shared/morning_brief.py. No arbitrary AI prose, company
   names or stock tickers are copied to the public thread: index, sector and event
   labels come from finite allowlists. Stored research remains available to admins.
3. Persist the report/preview in XPost.evidence; publish via the existing outbox.
4. Collect daily root analytics in XMetricSnapshot; show progress toward evaluation
   after 30 fully published trading-session reports. No automatic format changes.

The latest user request takes precedence over the attachment's holiday suggestion:
weekends and configured NSE/BSE holidays are skipped, without holiday root posts.
The existing verified-year/holiday calendar configuration remains mandatory.

## Timing and publication

Default publishing time is 08:30 Asia/Kolkata. Research starts at 08:20, and validation
at 08:25. MeraAdmin exposes optional research/validation overrides; blank uses -10/-5
minutes. Research < validation < publication must fit within an hour before 09:15.
Changing the saved publication time does not create a second same-date report.

The existing minute tasks drive durable GENERATING → RESEARCHED → DRAFT → QUEUED
transitions. Automatic queueing requires both global and market automation enabled
and the tab unpaused. Manual approval continues to work. A publish-not-before stamp
prevents the outbox from sending prepared daily reports early. A late worker can
catch up within one hour, subject to pre-market/freshness checks. Research/network
latency means 08:30 is a target start, not a guarantee of exact wall-clock delivery.

Each reply is a separate XPost, queued after its predecessor is confirmed, using
reply.in_reply_to_tweet_id. The first post is the only root. Root evidence records
PARTIAL until the final reply succeeds, then PUBLISHED with a completion timestamp.
The unique dedupe key scopes the report to date/type for the single @MeraIPO account.
No generic multi-account publishing is introduced.

For legacy morning-v1 only, four cards are preferred: India, global, sectors, outlook/events. Three are used if
verified extra outlook/event observations are absent. India requires Nifty and
Sensex, plus global and sector evidence for the remaining cards. The first post
labels previous closes and supplies a cautious opening bias from available cues.
All posts include the brand, date and sequence; only the final post contains
https://www.meraipo.com/. Conservative existing X-weighted length checks bound each
post to 280. Longer sections omit lower-priority observations rather than truncate
numbers. Approved event labels cover RBI/Fed policy, inflation, jobs, GDP and OPEC.
Unverified geopolitical narratives and stock recommendations are never filled in.

Supported structured observations include Indian/global indices, GIFT level/premium,
VIX, flows, breadth, currencies, gold, oil and bond yields. Availability is not assumed:
missing optional fields are recorded, not fabricated. Source timestamps are retained.
Monday global observations may be up to 96 hours old, with their observation date
shown publicly. Other freshness bounds are enforced by metric/context. There is no
claim that every requested field is available live.

## Testing and recovery in MeraAdmin

Use Market updates → Generate today's market update/test; preview all cards before
Approve and Publish now. Testing generation makes no X post. It uses one test run
per day separate from the scheduled run. There is at most one additional paid
regeneration for malformed structured output or an overlong generated draft, with
both attempts reserved durably. HTTP 400/429, missing evidence and uncertain OpenAI
requests are not automatically retried. Diagnostics and usage stay on the record.

Copy buttons work per card. Edit verified line order permits rearrangement of whole
validated lines only, preserving branding, numbers and the final link. Saving clears
approval. New claims/numbers require fresh research, not free-form overrides.

Resume failed part once queues only a definitively failed part, with one audited extra
attempt. It never resets the attempt counter or recreates a confirmed root. Uncertain
sends require reconciliation on X. Freshness, parent confirmation, pause and monthly
caps are checked again. Pausing cannot recall a request already submitted to X.

Three/four posts consume three/four attempts. The existing monthly cap is unchanged;
20 trading days can require 60–80 attempts plus IPOs/tests. Choose an appropriate cap
in the existing server configuration and X console; this release does not raise it.

## Analytics and evaluation

Celery meraipo.x_metrics runs at 18:00 IST. It reads up to 30 recent root posts in one
batch and one account follower lookup. If private metrics return HTTP 400/403, a single
public-only fallback is allowed. An audited daily reservation prevents repeated paid
reads after a crash; no unlimited polling. Metrics errors remain stored on snapshots.

Track root impressions, bookmarks and X-reported engagements when available.
Engagement rate = reported engagements / impressions × 100. Private profile clicks
are shown separately; total account profile visits are unavailable through this
implementation. Follower growth is account-wide between recorded snapshots and is
not attributed to individual threads. Missing fields remain null/Unavailable.

Private post metrics have a 30-calendar-day access window. This collector reads roots
up to 28 days old and retains their snapshots, so early observations survive a trial
lasting 30 trading sessions. Snapshot ages differ: comparisons must account for this.
The dashboard reports completed-session count and becomes READY_FOR_REVIEW at 30,
with coverage-aware aggregate metrics. It never changes the format automatically.
Reference: https://docs.x.com/x-api/fundamentals/metrics

## Deployment and rollback

Follow docs/deployment.md and the existing production Compose/env options; do not
replace private environment files. Back up PostgreSQL and record the current image
digests. Pause the market tab while migrating/testing; IPO schedules are separate.

Build updated migrate/API/worker/scheduler/web images. Run the existing migrate
service once (alembic upgrade head) before replacing API/worker/web. The new revision
20261206_market_metrics follows 20261119_email_schedule and creates x_metric_snapshots
with a unique (root_id, observed_date) constraint. Start the updated worker/scheduler
and keep the gateway running while replacing web. No new secrets are required.

Confirm the trading calendar, 08:20/08:25/08:30 schedule, budgets and fresh sources.
Generate/review a draft, then explicitly approve a controlled real thread as an
administrator before enabling live automated publication for the new format.
No live tweets are sent by development tests. Run the normal release CI/staging
checks before production; focused unit tests do not replace them.

Rollback: pause market automation and stop/drain queued market parts before reverting
images. Older workers must not process reply metadata they do not understand. Retain
analytics tables and published IDs; optional migration downgrade deletes analytics
snapshots and requires a backup. The dedicated migration test covers upgrade,
downgrade and re-upgrade. Existing email-index/model migration drift is unrelated to
this new table and must be resolved separately before required release CI passes.

## Changed areas

Backend: market_brief.py, morning_brief.py, market_research.py, x_publishing.py,
x_metrics.py, models.py, x_routes.py and worker scheduling/outbox modules.
Frontend: x-control-center.tsx (four cards, editing/recovery, schedule stages, analytics).
Migration: 20261206_market_metrics.py.
Tests: test_morning_brief.py, test_market_metrics_migration.py, market-thread/formatter/
publishing suites and x-control-center.test.tsx. All external calls are mocked.
