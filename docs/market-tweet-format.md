# Session-aware market tweets

The existing OpenAI Responses/web-search request, Celery schedules, approval gates,
X API publishing and spending caps are retained. No new environment variables or
migrations are required. Deploy API and workers together with the web admin build.

The request now uses a JSON calendar/session envelope and a strict structured output
schema. Numeric observations carry value, percentage move where applicable, source
URL, observation time, observation/trading date and context. Only observations whose
URLs appear in the actual retrieved sources and approved source domains are used.
NSE's migrated nseindia.in domain is included. This checks provenance and timestamps;
it is not independent verification of every model-extracted figure. Keep first-draft
review and source monitoring enabled.

The server formats the final post rather than trusting the model's prose or count:
- Before 09:15 IST: Pre-Market, absolute date, explicitly labelled previous close.
- 09:15–15:29: Market Update; same-session observations no older than 15 minutes.
- From 15:30: Market Close; today's observations recorded at or after close.
- Weekends: SKIP_POST. Configured exchange holidays: closure plus verified global cue.
- Missing core Nifty data (global cue on holidays): SKIP_POST; never fabricate values.
- GIFT indications expire after 60 minutes, global cues after 48 hours and GDP releases
  after 96 hours. Prior Indian close must match the configured previous trading session.
- GDP, indices, GIFT/global cue, material sectors, then conservative outlook. At most
  two sectors; absolute movement must reach 1%. Use controlled sector names and at
  most five emojis. Conflicting domestic/global directions produce a cautious outlook.
- Enforce the existing conservative X-weighted count (URLs count as 23). Remove the
  secondary sector, Sensex, shorten the outlook, reduce hashtags, then remove optional
  remaining observations if needed. Never cut a sentence. Add the MeraIPO URL only
  when it fits. Final output is at most 280 weighted characters.

Publication revalidates saved inputs and requires the regenerated text to match.
Crossing from pre-market into live trading, stale observations, or modified content
requires a new review rather than automatic publication.

If OpenAI fails, the application checks the latest retained structured market drafts
for still-valid session data and builds a deterministic fallback, recording the original
error. It makes no additional paid request. If no valid retained data exists it remains
blocked: a fallback cannot invent fresh prices. Existing duplicate-content checks still
prevent a second identical post.

MeraAdmin's market rows show the final count, session, validation status, model, generation
time, source observation dates and omitted-field reasons. Copy Tweet copies the public
text. Regenerate from saved data is free, only applies to today's unattempted/unqueued
structured drafts, rechecks freshness and resets approval. Fresh research continues to
use the existing one scheduled request plus one content test per IST day. Regeneration
never triggers publication or resets the paid-request allowance.

Focused tests cover pre/live/post sessions, absent optional values, stale/conflicting
observations, positive/negative/mixed cues, whole-line shortening, weekends/holidays,
OpenAI failure fallback and admin regeneration. No live OpenAI request or X post is
required to run these tests.

## Per-tab automation and pause

IPO publishing now has one automatic-publishing preference for opening and closing posts,
with separate enabled schedules and start times. Market and results retain their own
preferences and approved-test requirements. The global auto-publish switch is the master.
All relevant switches and the schedule must be enabled for automatic publishing.

Pause this tab preserves settings, stops scheduled generation and holds unsent posts,
including approved posts. The outbox continues other tabs. Resume restores the saved
preferences; expired drafts still fail freshness checks. Manual content tests may be
created for review while paused, but their typed posts cannot publish. Standalone manual
text posts are not assigned to a tab. A request already sent to X cannot be recalled.

Stored in existing X schedule JSON: no migration or environment changes. Existing IPO
automation is preserved on upgrade; pause flags default false. Deploy API, worker and web
together. Enable each desired schedule, the tab automation option and global automation;
ensure the tab is not paused. Production switches are not changed by this code update.

## OpenAI HTTP 400 investigation — 3 December 2026

Production retained four BLOCKED market runs on 2–3 December with HTTP 400, but no
provider explanation or request ID. Read-only model metadata returned HTTP 200 for
the configured gpt-6.2-astra. No new paid research request was made. The exact historical
rejection cannot be established from the retained evidence.

The raw Pydantic Decimal schema contained number/string unions with a negative-lookahead
regex. The outbound market schema now requests native JSON numbers (nullable percentage
change) and omits string regex/format/length constraints to reduce schema compatibility
risk. Full Decimal bounds, date parsing, string lengths and market freshness checks remain
in the backend. This is a compatibility fix, not proof that the historical 400 had this
specific cause. OpenAI supports a subset of JSON Schema:
https://developers.openai.com/api/docs/guides/structured-outputs

Future failures retain allowlisted provider error codes, known parameter groups and a
validated request ID in private admin evidence. Recognized request-validation messages
are bounded and credential-redacted; arbitrary error messages, prompts and headers
are not retained. Historical 400 messages now explain the
missing diagnostics rather than suggesting that market evidence was unavailable.

Deploy API and worker together, then use the next eligible market-generation request
under the existing daily research limit. There is no automatic retry or limit reset.
No environment changes are required. A live successful generation remains unverified.

## Market automation and diagnostic testing

Global automation and the market tab's auto-publish switch must both be enabled,
with the schedule enabled and tab unpaused. Market opt-in retains the successful
approved market-post prerequisite. An unattempted saved daily draft is revalidated
at schedule time and queued without repeating paid research. Failed/uncertain posts
are not retried automatically. Existing spending and freshness checks still apply.

In MeraAdmin → X publishing → Market updates:
1. Test OpenAI connection for a small text-only request (five-minute cooldown).
2. Test today's market research for the actual search/schema pipeline (one paid
   test per day, separate from scheduled research). Testing never publishes to X.
3. View saved market response and diagnostics for today's scheduled and test runs.
   Retained output is unverified model text, bounded to 12,000 characters and
   credential-redacted. HTTP status, request ID, model and schema fingerprint help
   correlate validation errors. Raw reasoning and authorization headers are omitted.
4. Review the valid draft and use the existing approval/publish controls for testing.

Connection failures are stored in admin audit logs. Provider rejection and response
validation failures emit structured worker log entries without full output text.
Deploy API, worker and web for these changes; the database needs no migration.
Rollback code independently, and pause the market tab before troubleshooting production.
