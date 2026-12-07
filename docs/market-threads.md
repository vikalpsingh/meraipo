# Three-post market threads

This describes the legacy three-post format. New morning reports use the branded
three/four-card workflow in [Morning Market Brief](morning-market-brief.md).

New structured MARKET_DAILY and MARKET_TEST research produces one preview with three
posts: India, global markets, sectors. A single research request supplies the data.
Each post is independently limited to 280 weighted characters. Missing verified core,
global or sector observations blocks generation with MARKET_THREAD_INSUFFICIENT_EVIDENCE.
No filler or guessed market data is substituted. Legacy single-post records remain valid.

In MeraAdmin → X publishing → Market updates, generate a draft-only market test,
expand the thread preview, and check all three texts and source timestamps. Approving
the first post approves that exact three-part thread; Publish now queues its first post.
The existing market automation controls also apply to scheduled threads.

The minute outbox publishes one part at a time. X confirmation of each part and creation
of the next queued reply are committed together. Each part has its own XPost record,
attempt count, status and X ID; its evidence records thread_root, thread_parent and
thread_index. The next request uses reply.in_reply_to_tweet_id with the confirmed
parent's X ID. Thus replies usually appear about a minute apart, not simultaneously.

Pause the market tab to hold unsent replies. A request already sent cannot be recalled.
A failed or uncertain part never automatically queues its successor. Inspect X before
recovering an uncertain send; do not reset attempt counters or recreate the root.
Previously published parts remain visible if a later part fails or becomes stale.
Replies cannot be regenerated independently. The full preview is revalidated before
each send, including the one-hour research freshness limit.

Three posts use three publishing attempts. The worker checks the remaining thread
against the monthly cap before sending, then rechecks on each part. Other jobs can use
the budget between parts, so a thread may stop partway. For 20 trading days allow for
60 market posts plus IPO posts/tests when choosing the deployment's existing cap.
This change does not increase spending limits automatically.

Deploy API, worker and web together using the existing deployment procedure. No database
migration or new credentials are needed: parts use existing XPost rows and JSON evidence.
To roll back, pause the market tab and drain/reconcile queued thread parts before reverting
code; older workers do not understand reply metadata and must not process these rows.
