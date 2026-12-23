'use client';
import { AdminActionFeedback, adminMessage } from './admin-action-feedback';
import { useCallback, useEffect, useState } from 'react';
import { timestamp } from '@/lib/format';
type Post = {
  id: string;
  kind: string;
  has_image: boolean;
  content: string;
  status: string;
  evidence: Record<string, unknown>;
  post_id: string | null;
  created_at: string;
  approved_at: string | null;
  published_at: string | null;
  attempted_at: string | null;
  attempts: number;
  error_code: string | null;
  api_status: number | null;
  request_id: string | null;
};
type Schedule = {
  enabled: boolean;
  time: string;
  auto_publish?: boolean;
  paused?: boolean;
  research_time?: string;
  validation_time?: string;
};
type Kind = 'MARKET_DAILY' | 'IPO_OPENING' | 'IPO_CLOSING' | 'RESULTS_DAILY';
type PublishingTab = 'ipo' | 'market' | 'results';
type Overview = {
  market_analytics?: {
    completed_sessions: number;
    evaluation_status: string;
    follower_growth: number | null;
    evaluation?: {
      reports_with_metrics: number;
      root_impressions: number | null;
      bookmarks: number | null;
      weighted_engagement_rate: number | null;
    } | null;
    reports: {
      root_id: string;
      date: string;
      status: string;
      post_id: string | null;
      parts_published: number;
      expected_parts: number;
      metrics: Record<string, number | string | null> | null;
    }[];
  };
  test_ipos?: { id: string; name: string }[];
  schedules: Record<Kind, Schedule>;
  openai_configured: boolean;
  enabled: boolean;
  connected: boolean;
  username: string | null;
  auto_publish: boolean;
  error: string | null;
  monthly_limit: number;
  usage?: { used: number; remaining: number; reset: string; categories: Record<string, number> };
  daily_limit: number;
  posts: Post[];
};
export function XControlCenter({ csrf }: { csrf: string }) {
  const [contentTestId, setContentTestId] = useState<string | null>(null);
  const [publishingTab, setPublishingTab] = useState<PublishingTab>('ipo');
  const [companyName, setCompanyName] = useState('');
  const belongs = (kind: string) =>
    kind === 'MANUAL' ||
    (publishingTab === 'ipo'
      ? kind.startsWith('IPO_')
      : publishingTab === 'market'
        ? kind.startsWith('MARKET_')
        : kind.startsWith('RESULTS_'));
  const [manualText, setManualText] = useState('');
  const [openaiTest, setOpenaiTest] = useState<{
    text: string;
    model: string;
    elapsed_ms: number;
  } | null>(null);
  const [testReviewed, setTestReviewed] = useState(false);
  const [openaiDiagnostics, setOpenaiDiagnostics] = useState<Record<string, unknown> | null>(null);
  const [publishingTest, setPublishingTest] = useState(false);
  const [review, setReview] = useState<{
    kind: Kind;
    items: {
      title: string;
      content: string;
      checks: Record<string, boolean>;
      evidence: Record<string, unknown>;
    }[];
  } | null>(null);
  const [share, setShare] = useState<{ status: string; text?: string } | null>(null);
  const [data, setData] = useState<Overview | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const load = useCallback(async () => {
    const r = await fetch('/api/v1/admin/x', { cache: 'no-store' });
    if (!r.ok) throw new Error('Could not load X controls. Sign in again or check deployment.');
    setData(await r.json());
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    fetch('/api/v1/admin/x', { cache: 'no-store', signal: controller.signal })
      .then(async (r) => {
        if (!r.ok) throw new Error('Could not load X controls. Sign in again or check deployment.');
        return r.json();
      })
      .then((value: Overview) => {
        if (!controller.signal.aborted) setData(value);
      })
      .catch((e: Error) => {
        if (!controller.signal.aborted) setMessage(e.message);
      });
    return () => controller.abort();
  }, []);
  async function action(path: string, body?: object) {
    setBusy(true);
    setMessage('');
    try {
      const r = await fetch('/api/v1/admin/x/' + path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
        body: JSON.stringify(body || {}),
      });
      const result = await r.json();
      if (result.openai_diagnostics) setOpenaiDiagnostics(result.openai_diagnostics);
      if (!r.ok) throw new Error(result.error?.message || result.detail || 'X action failed.');
      if (result.share_preview) {
        setShare(result.share_preview);
        return result;
      }
      if (result.review) setReview(result.review);
      if (result.test_id) setContentTestId(result.test_id);
      if (result.openai_test) {
        setOpenaiTest(result.openai_test);
        setTestReviewed(false);
      }
      if (path === 'connect' && result.url) {
        window.location.assign(result.url);
        return;
      }
      setMessage(result.message || 'Saved.');
      await load();
      return result;
    } catch (e) {
      setMessage(e instanceof Error ? e.message : 'Request failed.');
    } finally {
      setBusy(false);
    }
  }
  async function publishTest() {
    if (!openaiTest || !testReviewed || publishingTest) return;
    setPublishingTest(true);
    try {
      const draft = await action('manual-draft', { content: openaiTest.text });
      if (!draft?.id) return;
      const approved = await action(draft.id + '/approve');
      if (!approved) return;
      const queued = await action(draft.id + '/publish');
      if (queued) setTestReviewed(false);
    } finally {
      setPublishingTest(false);
    }
  }
  return (
    <section className="panel x-publishing-panel">
      <h2>X publishing · @MeraIPO</h2>
      <p>
        IPO reminders, market updates and quarterly-results posts. Times are India time (IST). IPO
        reminders can publish automatically from public-feed data. Market research requires an
        approved test first.
      </p>
      <AdminActionFeedback role="status">{message}</AdminActionFeedback>
      <button disabled={busy} onClick={() => void load().catch((e) => setMessage(e.message))}>
        Refresh status
      </button>
      {data && (
        <>
          {data.usage && (
            <section className="panel">
              <h3>Monthly X publishing limit</h3>
              <p>
                <strong>
                  {data.usage.used} of {data.monthly_limit} attempts used
                </strong>
                {' · '}
                {data.usage.remaining} remaining · Resets {data.usage.reset} (IST)
              </p>
              <progress
                aria-label="Monthly attempts used"
                style={{ width: '100%' }}
                max={data.monthly_limit}
                value={Math.min(data.usage.used, data.monthly_limit)}
              />
              {data.usage.used >= data.monthly_limit * 0.75 && (
                <p role="status">
                  {!data.usage.remaining
                    ? 'Limit reached. Publishing is paused until reset or a limit increase.'
                    : data.usage.used >= data.monthly_limit * 0.9
                      ? 'At least 90% used. Check the remaining budget.'
                      : 'At least 75% of your monthly attempts have been used.'}
                </p>
              )}
              <form
                style={{ display: 'flex', gap: 12, flexWrap: 'wrap', alignItems: 'center' }}
                onSubmit={(event) => {
                  event.preventDefault();
                  const limit = Number(new FormData(event.currentTarget).get('limit'));
                  void action('monthly-limit', { limit });
                }}
              >
                <label>
                  Monthly attempts (1–500){' '}
                  <input
                    key={data.monthly_limit}
                    name="limit"
                    type="number"
                    required
                    min={1}
                    max={500}
                    defaultValue={data.monthly_limit}
                  />
                </label>
                <button type="submit" disabled={busy}>
                  Save monthly limit
                </button>
              </form>
              <p>
                Shared across all categories, including failed attempts. Changes apply immediately
                and do not reset usage.
              </p>
              <details>
                <summary>Attempts by category</summary>
                {data.usage.used ? (
                  <table>
                    <thead>
                      <tr>
                        <th>Post category</th>
                        <th>Attempts</th>
                      </tr>
                    </thead>
                    <tbody>
                      {Object.entries(data.usage.categories).map(([kind, count]) => (
                        <tr key={kind}>
                          <th scope="row">{kind.split('_').join(' ')}</th>
                          <td>{count}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : (
                  <p>No attempts this month.</p>
                )}
              </details>
            </section>
          )}
          <p>
            Integration: {data.enabled ? 'Enabled' : 'Disabled on server'} · Account:{' '}
            {data.connected ? '@' + data.username : 'Not connected'} · Mode:{' '}
            {data.auto_publish ? 'Automatic' : 'Approval required'}
          </p>
          {data.error && <AdminActionFeedback role="alert">{data.error}</AdminActionFeedback>}
          <div className="job-actions">
            <button disabled={busy || !data.enabled} onClick={() => action('connect')}>
              {data.connected ? 'Reconnect X' : 'Connect @MeraIPO'}
            </button>
            <button disabled={busy || !data.connected} onClick={() => action('disconnect')}>
              Disconnect
            </button>
          </div>
          <p>
            OpenAI research:{' '}
            {data.openai_configured
              ? 'Key present on server; access and quota require a successful test'
              : 'API key required on server'}
            . No ChatGPT conversation is scraped.
          </p>
          <nav className="screen-tabs" aria-label="X publishing sections">
            {(
              [
                ['ipo', 'IPO publishing'],
                ['market', 'Market updates'],
                ['results', 'Quarterly results'],
              ] as [PublishingTab, string][]
            ).map(([key, label]) => (
              <button
                type="button"
                key={key}
                aria-pressed={publishingTab === key}
                disabled={busy}
                onClick={() => {
                  setPublishingTab(key);
                  setMessage('');
                  setReview(null);
                  setContentTestId(null);
                }}
              >
                {label}
              </button>
            ))}
          </nav>
          <section
            aria-label={
              publishingTab === 'ipo'
                ? 'IPO publishing tab'
                : publishingTab === 'market'
                  ? 'Market updates tab'
                  : 'Quarterly results tab'
            }
          >
            <div className="panel" aria-label="Tab automation controls">
              <h3>Automation for this tab</h3>
              {(() => {
                const kind =
                  publishingTab === 'ipo'
                    ? 'IPO_OPENING'
                    : publishingTab === 'market'
                      ? 'MARKET_DAILY'
                      : 'RESULTS_DAILY';
                const paused = Boolean(data.schedules[kind]?.paused);
                return (
                  <>
                    <p>
                      <strong>
                        {paused
                          ? 'Paused — scheduled generation and unsent posts are held'
                          : 'Not paused'}
                      </strong>
                    </p>
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() =>
                        void action('tab-pause', { tab: publishingTab, paused: !paused })
                      }
                    >
                      {paused ? 'Resume this tab' : 'Pause this tab'}
                    </button>
                    {publishingTab !== 'results' && (
                      <label style={{ display: 'block', marginTop: 16 }}>
                        <input
                          type="checkbox"
                          checked={Boolean(data.schedules[kind]?.auto_publish)}
                          disabled={busy || !data.connected}
                          onChange={(e) =>
                            void action(publishingTab === 'ipo' ? 'ipo-auto' : 'market-auto', {
                              enabled: e.target.checked,
                            })
                          }
                        />{' '}
                        {publishingTab === 'ipo'
                          ? 'Automatically publish IPO opening and closing posts'
                          : 'Automatically publish daily market updates'}
                      </label>
                    )}
                    <p>
                      Enable the schedules below and the global automatic-publishing switch. Market
                      automation requires a successful approved market test first. Pausing preserves
                      times and preferences; it cannot recall a request already sent to X.
                    </p>
                    {!data.auto_publish && (
                      <p>
                        Global automatic publishing is off. This tab will not automatically publish
                        until it is enabled.
                      </p>
                    )}
                  </>
                );
              })()}
            </div>
            {publishingTab === 'results' && (
              <div className="panel">
                <h3>Quarterly results · generate, review, publish</h3>
                <p>
                  Sales (revenue from operations) and PAT must EACH increase more than 20% QoQ.
                  Comparable quarters, matching basis/units and positive prior values are required.
                  GPT extracts official filing evidence; the backend calculates growth.
                </p>
                <form
                  className="x-results-form"
                  onSubmit={(event) => {
                    event.preventDefault();
                    void action('results-test', { company: companyName });
                  }}
                >
                  <label htmlFor="results-company">Company name or exchange symbol</label>
                  <input
                    id="results-company"
                    value={companyName}
                    onChange={(event) => setCompanyName(event.target.value)}
                    minLength={2}
                    maxLength={120}
                    required
                  />
                  <button
                    disabled={busy || !data.openai_configured || companyName.trim().length < 2}
                  >
                    Generate company results test
                  </button>
                </form>
                <button
                  disabled={busy || !data.openai_configured}
                  onClick={() => action('results-generate')}
                >
                  Research today&apos;s declared results · review only
                </button>
                <p>
                  Paid limits: one today scan and up to five named-company tests per IST day. Each
                  scan researches at most 10 companies, not the entire exchange. Tests may use the
                  latest declaration within 90 days; scheduled posts require today&apos;s
                  declaration.
                </p>
                <p>
                  Review the company rows and source evidence below, then Approve and Publish now.
                  Non-qualifying or unverifiable results cannot publish. A test is a real public
                  post when you publish it.
                </p>
                <label>
                  <input
                    type="checkbox"
                    checked={Boolean(data.schedules.RESULTS_DAILY?.auto_publish)}
                    disabled={busy || !data.connected}
                    onChange={(event) => action('results-auto', { enabled: event.target.checked })}
                  />{' '}
                  Automatically publish qualifying results after a successful approved results test
                </label>
              </div>
            )}
            <div className="admin-table-scroll">
              <table>
                <caption>
                  Schedules · IST · one-hour catch-up window. Results: daily; market: trading days;
                  IPOs: trading days.
                </caption>
                <thead>
                  <tr>
                    <th>Post type</th>
                    <th>Enabled</th>
                    <th>Start time (IST)</th>
                    <th>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {(['MARKET_DAILY', 'IPO_OPENING', 'IPO_CLOSING', 'RESULTS_DAILY'] as Kind[])
                    .filter((kind) => belongs(kind))
                    .map((kind) => (
                      <ScheduleRow
                        key={kind + JSON.stringify(data.schedules[kind])}
                        kind={kind}
                        value={
                          data.schedules[kind] || {
                            enabled: false,
                            time: kind === 'RESULTS_DAILY' ? '18:30' : '09:15',
                          }
                        }
                        busy={busy}
                        save={action}
                        ipos={data.test_ipos || []}
                        openaiConfigured={data.openai_configured}
                      />
                    ))}
                </tbody>
              </table>
            </div>
            {review && (
              <section aria-label="Pulled content for review" className="panel">
                <h3>
                  {review.kind === 'MARKET_DAILY'
                    ? 'Market research'
                    : review.kind === 'IPO_CLOSING'
                      ? "Today's closing IPOs"
                      : "Today's opening IPOs"}{' '}
                  · review only
                </h3>
                <p>
                  These previews use stored application data. Pull does not publish or create
                  drafts. For IPOs, Generate next eligible draft creates one company draft at a
                  time; repeat for the next IPO. Blocked previews show the checks that need
                  attention.
                </p>
                {!review.items.length && (
                  <p>
                    No stored content found for today. Check IPO dates or generate the first market
                    draft.
                  </p>
                )}
                {review.items.map((item, i) => (
                  <article key={i}>
                    <h4>{item.title}</h4>
                    <p style={{ whiteSpace: 'pre-wrap' }}>{item.content}</p>
                    {Object.keys(item.checks).length > 0 && (
                      <div className="admin-table-scroll">
                        <table>
                          <thead>
                            <tr>
                              <th>Publishing requirement</th>
                              <th>Result</th>
                            </tr>
                          </thead>
                          <tbody>
                            {Object.entries(item.checks).map(([name, passed]) => (
                              <tr key={name}>
                                <td>{name}</td>
                                <td>{passed ? 'Passed' : 'Needs attention'}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}
                    <dl>
                      {Object.entries(item.evidence).map(([name, value]) => (
                        <div key={name}>
                          <dt>{name}</dt>
                          <dd style={{ overflowWrap: 'anywhere', whiteSpace: 'pre-wrap' }}>
                            {typeof value === 'string' ? value : JSON.stringify(value)}
                          </dd>
                        </div>
                      ))}
                    </dl>
                  </article>
                ))}
              </section>
            )}
            {contentTestId &&
              data.posts
                .filter((post) => post.id === contentTestId)
                .map((post) => (
                  <section className="panel" aria-label="Generated content test" key={post.id}>
                    <h3>
                      2. Review generated{' '}
                      {post.kind === 'MARKET_TEST' ? 'market update' : 'current IPO post'}
                    </h3>
                    <p>Status: {post.status}. Generation never publishes automatically.</p>
                    <p style={{ whiteSpace: 'pre-wrap' }}>
                      {post.content ||
                        adminMessage(post.error_code || 'Generation has not completed.')}
                    </p>
                    {post.has_image && (
                      <a
                        href={'/api/v1/admin/x/' + post.id + '/image'}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        Review generated IPO image ↗
                      </a>
                    )}
                    <details>
                      <summary>Private source evidence and skip reason</summary>
                      <pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>
                        {JSON.stringify(post.evidence, null, 2)}
                      </pre>
                    </details>
                    <p>
                      3. Approve the exact text and image, then publish. This sends a real public
                      post to @MeraIPO.
                    </p>
                    <button
                      disabled={busy || post.status !== 'DRAFT'}
                      onClick={() => action(post.id + '/approve')}
                    >
                      Approve test content
                    </button>{' '}
                    <button
                      disabled={busy || !data.connected || post.status !== 'APPROVED'}
                      onClick={() => action(post.id + '/publish')}
                    >
                      Publish test content to X
                    </button>
                    {post.post_id && (
                      <a
                        href={'https://x.com/MeraIPO/status/' + post.post_id}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        View published test ↗
                      </a>
                    )}
                    <p>
                      4. After verifying the published result, save the schedules and enable
                      automation below. Market automation accepts a successfully published approved
                      market test; manual text and connection tests do not qualify.
                    </p>
                  </section>
                ))}
            {publishingTab === 'market' && (
              <section className="panel" aria-label="OpenAI connection test">
                <h3>MeraIPO Morning Market Brief</h3>
                <p>
                  Research starts 10 minutes before the scheduled publishing time; validation starts
                  5 minutes before. Default: 08:25 → 08:30 → 08:35 IST. Trading days only. One long
                  X post with opening cues, global markets, sector moves, events and a Nifty range
                  when the previous India VIX close is verified.
                </p>
                <h4>Shared Premium post · first choice</h4>
                <p>
                  At publication time, the job checks today’s shared post against the verified
                  brief. If it is missing, outdated or differs in substance, the verified OpenAI
                  brief is used. Only one post is queued. The preview button never publishes.
                </p>
                <button type="button" disabled={busy} onClick={() => void action('market-share')}>
                  Check today’s shared post
                </button>
                {share?.text && (
                  <button
                    type="button"
                    onClick={async () => {
                      try {
                        await navigator.clipboard.writeText(share.text!);
                        setShare({ ...share, status: 'Copied for review. Nothing was published.' });
                      } catch {
                        setShare({ ...share, status: 'Select the preview text to copy it.' });
                      }
                    }}
                  >
                    Copy shared post
                  </button>
                )}
                {share && <p role="status">{share.status}</p>}
                {share?.text && (
                  <textarea
                    readOnly
                    aria-label="Shared Premium post"
                    rows={12}
                    value={share.text}
                  />
                )}
                <h3>Test OpenAI connection and GPT response</h3>
                <p>
                  Generate a short integration-test message using the server API. This is a small
                  paid request, limited to once every five minutes. It does not use web search,
                  verify live market research, or consume the daily market-research allowance.
                </p>
                <button
                  disabled={busy || publishingTest || !data.openai_configured}
                  onClick={() => {
                    setOpenaiTest(null);
                    setOpenaiDiagnostics(null);
                    setTestReviewed(false);
                    void action('openai-test');
                  }}
                >
                  Test OpenAI connection
                </button>
                <button
                  disabled={busy || !data.openai_configured}
                  onClick={() => void action('content-test', { kind: 'MARKET_DAILY' })}
                >
                  Test today's market research · draft only
                </button>
                <button
                  disabled={busy}
                  onClick={() => void action('review', { kind: 'MARKET_DAILY' })}
                >
                  View saved market response and diagnostics
                </button>
                <p>
                  One market-research test run per day, separate from scheduled research. A
                  malformed output may use one additional paid regeneration request. Inspect the
                  saved response below before approving a first market post.
                </p>
                {openaiDiagnostics && (
                  <div role="status">
                    <h4>OpenAI test diagnostics · no X post sent</h4>
                    <pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>
                      {JSON.stringify(openaiDiagnostics, null, 2)}
                    </pre>
                  </div>
                )}
                {openaiTest && (
                  <>
                    <p>
                      Connected · {openaiTest.model} · {openaiTest.elapsed_ms} ms
                    </p>
                    <h4>GPT response · not yet published</h4>
                    <p style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>
                      {openaiTest.text}
                    </p>
                    <label>
                      <input
                        type="checkbox"
                        checked={testReviewed}
                        disabled={busy || publishingTest}
                        onChange={(event) => setTestReviewed(event.target.checked)}
                      />{' '}
                      I reviewed this response and want to publish it publicly to @MeraIPO.
                    </label>
                    <button
                      disabled={busy || publishingTest || !data.connected || !testReviewed}
                      onClick={() => void publishTest()}
                    >
                      Publish reviewed GPT response to X
                    </button>
                    <p>
                      This creates an approved manual test post. It does not unlock automated market
                      research. Track the queued post in the table below.
                    </p>
                  </>
                )}
              </section>
            )}
            {publishingTab !== 'results' && (
              <section className="panel" aria-label="Manual X test post">
                <h3>Write a test post for @MeraIPO</h3>
                <p>
                  This is a real public X post, not a sandbox message. Review any market claims
                  yourself. Saving creates a draft only; use Approve and Publish now below to send
                  it.
                </p>
                <form
                  onSubmit={(event) => {
                    event.preventDefault();
                    void action('manual-draft', { content: manualText });
                  }}
                >
                  <label htmlFor="x-manual-content">Message to publish</label>
                  <textarea
                    id="x-manual-content"
                    value={manualText}
                    onChange={(event) => setManualText(event.target.value)}
                    rows={5}
                    maxLength={4000}
                    required
                    style={{ width: '100%', padding: 12, marginBlock: 12 }}
                    placeholder="Paste or write the exact message you want to post…"
                  />
                  <p>
                    X allows 280 weighted characters; links and emoji count differently. The server
                    validates your draft.
                  </p>
                  <button type="submit" disabled={busy || !data.connected || !manualText.trim()}>
                    Save manual draft for review
                  </button>
                </form>
                {manualText.trim() && (
                  <div>
                    <h4>Preview · not yet published</h4>
                    <p style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{manualText}</p>
                  </div>
                )}
              </section>
            )}
            {publishingTab === 'market' && (
              <p>
                Research starts at the scheduled time, not an exact publication deadline. One market
                scheduled research request plus one optional content test per IST day; incomplete or
                interrupted research is not automatically charged again. Review source dates and all
                figures before approval.
              </p>
            )}
            <label>
              <input
                type="checkbox"
                checked={data.auto_publish}
                disabled={busy || !data.connected}
                onChange={(e) => action('auto', { enabled: e.target.checked })}
              />{' '}
              Global automatic publishing — applies to all enabled tabs
            </label>
            {publishingTab === 'market' && data.market_analytics && (
              <section className="panel" aria-label="Morning brief performance">
                <h3>30-session format evaluation</h3>
                {data.market_analytics.evaluation && (
                  <p>
                    Evaluation: {data.market_analytics.evaluation.reports_with_metrics} reports with
                    snapshots · Root impressions:{' '}
                    {data.market_analytics.evaluation.root_impressions ?? 'Unavailable'} ·
                    Bookmarks: {data.market_analytics.evaluation.bookmarks ?? 'Unavailable'} ·
                    Weighted engagement rate:{' '}
                    {data.market_analytics.evaluation.weighted_engagement_rate != null
                      ? `${data.market_analytics.evaluation.weighted_engagement_rate}%`
                      : 'Unavailable'}
                    . Review coverage and snapshot ages before changing format.
                  </p>
                )}
                <p>
                  {data.market_analytics.completed_sessions}/30 completed trading sessions ·{' '}
                  {data.market_analytics.evaluation_status}. Keep this format unchanged until
                  review.
                </p>
                <p>
                  Account follower growth: {data.market_analytics.follower_growth ?? 'Unavailable'}.
                  Profile clicks below are clicks from the root post, not total account profile
                  visits. Missing values are unavailable.
                </p>
                <div className="admin-table-scroll">
                  <table>
                    <thead>
                      <tr>
                        <th>Report</th>
                        <th>Thread</th>
                        <th>Root impressions</th>
                        <th>Engagement rate</th>
                        <th>Bookmarks</th>
                        <th>Profile clicks</th>
                        <th>Metrics status</th>
                      </tr>
                    </thead>
                    <tbody>
                      {data.market_analytics.reports.map((report) => (
                        <tr key={report.root_id}>
                          <td>{report.date}</td>
                          <td>
                            {report.status} · {report.parts_published}/{report.expected_parts}
                          </td>
                          <td>{report.metrics?.impressions ?? 'Unavailable'}</td>
                          <td>
                            {report.metrics?.engagement_rate != null
                              ? `${report.metrics.engagement_rate}%`
                              : 'Unavailable'}
                          </td>
                          <td>{report.metrics?.bookmarks ?? 'Unavailable'}</td>
                          <td>{report.metrics?.profile_clicks ?? 'Unavailable'}</td>
                          <td>
                            {report.metrics?.error ??
                              (report.metrics ? 'Collected' : 'Awaiting snapshot')}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                <p>
                  Engagement rate = X-reported engagements ÷ root impressions × 100. Daily snapshots
                  are collected at 18:00 IST; follower change is not attributable to a single
                  thread.
                </p>
              </section>
            )}
            <p>
              Sources and dates are checked, but model-extracted figures can still be wrong. Review
              the first live draft and monitor sources before opting into automation.
            </p>
            <p>
              IPO automation uses public-feed checks. Market and results automation each require a
              successful approved post of that type first. Maximum {data.daily_limit} publishing
              attempt(s) per post and {data.monthly_limit} per month, including failures. These are
              request caps, not a guarantee of your X bill; set a spending cap in the X Developer
              Console too.
            </p>
            <div className="admin-table-scroll">
              <table>
                <caption>Latest 50 drafts and publishing outcomes</caption>
                <thead>
                  <tr>
                    <th>Draft and sources</th>
                    <th>Status</th>
                    <th>Times (IST)</th>
                    <th>X post</th>
                    <th>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {data.posts
                    .filter((post) => belongs(post.kind))
                    .map((p) => (
                      <tr key={p.id}>
                        <td>
                          <strong>
                            {p.kind.startsWith('RESULTS_')
                              ? p.kind.endsWith('SCAN')
                                ? 'Results research scan'
                                : 'Company quarterly results'
                              : p.kind === 'MANUAL'
                                ? 'Manual admin post'
                                : p.kind === 'MARKET_TEST'
                                  ? 'Market content test'
                                  : p.kind === 'IPO_TEST'
                                    ? 'Current IPO content test'
                                    : p.kind === 'MARKET_DAILY'
                                      ? 'Daily market update'
                                      : p.kind === 'IPO_CLOSING'
                                        ? 'IPO closing day'
                                        : 'IPO opening / brief'}
                          </strong>
                          {p.has_image && (
                            <a
                              href={'/api/v1/admin/x/' + p.id + '/image'}
                              target="_blank"
                              rel="noopener noreferrer"
                            >
                              Preview IPO image ↗
                            </a>
                          )}
                          <p style={{ whiteSpace: 'pre-wrap' }}>
                            {p.content === 'SKIP_POST'
                              ? 'No verified draft generated'
                              : p.content ||
                                (p.kind.endsWith('SCAN')
                                  ? 'Research report only — review the company rows and evidence.'
                                  : 'No qualifying publishable content')}
                          </p>
                          {Array.isArray(p.evidence.thread_parts) && !p.evidence.thread_parent && (
                            <details open={p.status === 'DRAFT'}>
                              <summary>
                                {p.evidence.thread_parts.length === 1
                                  ? 'Single market post'
                                  : `${p.evidence.thread_parts.length}-post thread`}{' '}
                                · preview before publishing
                              </summary>
                              <p>
                                {p.evidence.thread_parts.length === 1
                                  ? 'Approve and publish this single market update. No replies will be created.'
                                  : 'Approve the first post to approve this thread. Each reply queues only after the previous post succeeds. Each post uses one publishing attempt.'}
                              </p>
                              <ThreadCards
                                post={p}
                                posts={data.posts}
                                busy={busy}
                                action={action}
                              />
                              <p>
                                Current record: post {Number(p.evidence.thread_index || 0) + 1} of{' '}
                                {p.evidence.thread_parts.length}. Status and X link below apply to
                                this post.
                              </p>
                            </details>
                          )}
                          {p.kind.startsWith('MARKET_') && (
                            <div aria-label="Market tweet validation">
                              {typeof p.evidence.reason === 'string' && (
                                <p>
                                  <strong>
                                    {String(
                                      p.evidence.validation_field ||
                                        p.evidence.publication_status ||
                                        'Research',
                                    )}
                                    :
                                  </strong>{' '}
                                  {p.evidence.reason}
                                </p>
                              )}
                              {typeof p.evidence.market_source === 'string' && (
                                <p>Selected source: {p.evidence.market_source}</p>
                              )}
                              {p.evidence.share_preview != null && (
                                <details>
                                  <summary>Shared post · review only</summary>
                                  <p style={{ whiteSpace: 'pre-wrap' }}>
                                    {String(
                                      (p.evidence.share_preview as { text?: string }).text ||
                                        (p.evidence.share_preview as { status: string }).status,
                                    )}
                                  </p>
                                </details>
                              )}
                              <p>
                                {String(
                                  p.evidence.session || p.evidence.publication_status || 'Research',
                                )}{' '}
                                · {String(p.evidence.character_count ?? '—')}/
                                {p.evidence.morning_format === 'morning-premium-v1' ? 25000 : 280}{' '}
                                weighted characters ·{' '}
                                {String(p.evidence.validation_status || 'Review required')}
                              </p>
                              <p>
                                Model: {String(p.evidence.model || '—')} · Generated:{' '}
                                {String(p.evidence.generated_at || '—')}
                              </p>
                              <p>
                                Omitted fields:{' '}
                                {Array.isArray(p.evidence.data_warnings) &&
                                p.evidence.data_warnings.length
                                  ? p.evidence.data_warnings.join('; ')
                                  : 'None reported'}
                              </p>
                              <button
                                type="button"
                                disabled={!p.content || p.content === 'SKIP_POST'}
                                onClick={async () => {
                                  try {
                                    await navigator.clipboard.writeText(p.content);
                                    setMessage('Tweet copied.');
                                  } catch {
                                    setMessage(
                                      'Could not copy. Select the preview text to copy it.',
                                    );
                                  }
                                }}
                              >
                                Copy Tweet
                              </button>{' '}
                              <button
                                type="button"
                                disabled={
                                  busy ||
                                  p.attempts > 0 ||
                                  !['DRAFT', 'BLOCKED', 'APPROVED', 'SKIPPED'].includes(p.status) ||
                                  p.evidence.formatter_version !== 2
                                }
                                onClick={() => void action(p.id + '/regenerate')}
                              >
                                Regenerate from saved data
                              </button>
                              <small>
                                {' '}
                                Rechecks freshness; no paid research. Fresh research uses the
                                existing daily test allowance.
                              </small>
                            </div>
                          )}
                          <details>
                            <summary>Source evidence</summary>
                            {(
                              (p.evidence.result as { sources?: string[] } | undefined)?.sources ||
                              []
                            )
                              .filter((url) => url.startsWith('https://'))
                              .map((url) => (
                                <p key={url}>
                                  <a href={url} target="_blank" rel="noopener noreferrer">
                                    Official quarterly filing ↗
                                  </a>
                                </p>
                              ))}
                            {Array.isArray(p.evidence.facts) &&
                              p.evidence.facts.map((fact, i) => {
                                const f = fact as {
                                  url?: string;
                                  claim?: string;
                                  as_of?: string;
                                  trading_date?: string;
                                };
                                return f.url?.startsWith('https://') ? (
                                  <p key={i}>
                                    <a href={f.url} target="_blank" rel="noopener noreferrer">
                                      {f.claim || 'View source'} ↗
                                    </a>
                                    {f.as_of && (
                                      <>
                                        {' '}
                                        · Observed: {timestamp(f.as_of)} · Trading date:{' '}
                                        {f.trading_date || '—'}
                                      </>
                                    )}
                                  </p>
                                ) : null;
                              })}
                            <dl>
                              {Object.entries(p.evidence).map(([k, v]) => (
                                <div key={k}>
                                  <dt>{k}</dt>
                                  <dd>{typeof v === 'string' ? v : JSON.stringify(v, null, 2)}</dd>
                                </div>
                              ))}
                            </dl>
                          </details>
                        </td>
                        <td>
                          {p.status}
                          <p>{adminMessage(p.error_code || '')}</p>
                          <small>
                            Attempts: {p.attempts} · HTTP: {p.api_status || '—'} · Reference:{' '}
                            {p.request_id || '—'}
                          </small>
                        </td>
                        <td>
                          Created: {timestamp(p.created_at)}
                          <br />
                          Attempted: {p.attempted_at ? timestamp(p.attempted_at) : '—'}
                          <br />
                          Published: {p.published_at ? timestamp(p.published_at) : '—'}
                        </td>
                        <td>
                          {p.post_id ? (
                            <a
                              href={'https://x.com/MeraIPO/status/' + p.post_id}
                              target="_blank"
                              rel="noopener noreferrer"
                            >
                              View post ↗
                            </a>
                          ) : (
                            '—'
                          )}
                        </td>
                        <td>
                          {['IPO_OPENING', 'IPO_CLOSING'].includes(p.kind) &&
                            p.status === 'BLOCKED' &&
                            p.error_code === 'IPO_PUBLIC_SOURCE_NOT_READY' &&
                            p.attempts === 0 && (
                              <IPOManualVerification id={p.id} busy={busy} action={action} />
                            )}
                          <button
                            disabled={busy || !['DRAFT', 'FAILED'].includes(p.status)}
                            onClick={() => action(p.id + '/approve')}
                          >
                            Approve
                          </button>
                          <button
                            disabled={busy || !data.connected || p.status !== 'APPROVED'}
                            onClick={() => action(p.id + '/publish')}
                          >
                            Publish now
                          </button>
                        </td>
                      </tr>
                    ))}
                </tbody>
              </table>
            </div>
            {!data.posts.some((post) => belongs(post.kind)) && <p>No drafts in this tab yet.</p>}
            <p>
              FAILED: correct the source/configuration and reapprove within the daily cap. UNCERTAIN
              or interrupted SENDING: inspect @MeraIPO directly before any recovery; the app never
              blindly retries these posts.
            </p>
          </section>
        </>
      )}
    </section>
  );
}

function ThreadCards({
  post,
  posts,
  busy,
  action,
}: {
  post: Post;
  posts: Post[];
  busy: boolean;
  action: (path: string, body?: object) => Promise<unknown>;
}) {
  const parts = (post.evidence.thread_parts as unknown[]).map(String);
  const [editing, setEditing] = useState<string[] | null>(null);
  const [feedback, setFeedback] = useState('');
  const titles =
    parts.length === 1
      ? ['Daily market update · single post']
      : ['India Market Update', 'Global Market Pulse', 'India Sector Watch', 'Market Outlook'];
  const root = String(post.evidence.thread_root || post.id);
  const records = posts.filter((p) => p.id === root || p.evidence.thread_root === root);
  const count = (text: string) =>
    text
      .split(/(https:\/\/[^\s]+)/)
      .reduce(
        (sum, part) =>
          sum +
          (part.startsWith('https://')
            ? 23
            : Array.from(part).reduce((n, c) => n + (c.codePointAt(0)! < 128 ? 1 : 2), 0)),
        0,
      );
  return (
    <>
      <div
        style={{
          display: 'grid',
          gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 250px), 1fr))',
          gap: 16,
        }}
      >
        {titles.map((title, index) => {
          const record = records.find((p) => Number(p.evidence.thread_index || 0) === index);
          const text = parts[index];
          return (
            <section className="panel" key={title} aria-label={title}>
              <h4>{title}</h4>
              {text ? (
                <>
                  <p>
                    {index + 1}/{parts.length} · {count(text)}/
                    {post.evidence.morning_format === 'morning-premium-v1' ? 25000 : 280} · Source
                    checks passed at generation
                  </p>
                  {editing ? (
                    <textarea
                      aria-label={`Edit ${title}`}
                      value={editing[index]}
                      rows={8}
                      style={{ width: '100%' }}
                      onChange={(e) =>
                        setEditing(
                          editing.map((value, i) => (i === index ? e.target.value : value)),
                        )
                      }
                    />
                  ) : (
                    <p style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{text}</p>
                  )}
                  <p>Status: {record?.status || 'Waiting for previous post'}</p>
                  <button
                    type="button"
                    onClick={async () => {
                      try {
                        await navigator.clipboard.writeText(text);
                        setFeedback(`${title} copied.`);
                      } catch {
                        setFeedback('Copy failed. Select the preview text.');
                      }
                    }}
                  >
                    Copy {index + 1}/{parts.length}
                  </button>
                  {record?.post_id && (
                    <a
                      target="_blank"
                      rel="noopener noreferrer"
                      href={`https://x.com/MeraIPO/status/${record.post_id}`}
                    >
                      View post ↗
                    </a>
                  )}
                  {record?.status === 'FAILED' && (
                    <button
                      disabled={busy}
                      onClick={() => void action(record.id + '/thread-resume')}
                    >
                      Resume failed part once
                    </button>
                  )}
                </>
              ) : (
                <p>
                  No additional verified outlook data. This report contains three connected posts.
                </p>
              )}
            </section>
          );
        })}
      </div>
      {!post.evidence.thread_parent &&
        post.evidence.morning_format &&
        post.attempts === 0 &&
        ['DRAFT', 'APPROVED'].includes(post.status) && (
          <>
            <p>
              Edit line order only. Numbers, claims, branding and the final website link must remain
              unchanged; new facts require fresh verified research. Saving clears approval.
            </p>
            {editing ? (
              <button
                disabled={busy}
                onClick={async () => {
                  await action(post.id + '/thread-edit', { parts: editing });
                  setEditing(null);
                }}
              >
                Validate and save line order
              </button>
            ) : (
              <button disabled={busy} onClick={() => setEditing(parts)}>
                Edit verified line order
              </button>
            )}
          </>
        )}
      <p role="status">{feedback}</p>
    </>
  );
}

function ScheduleRow({
  kind,
  value,
  busy,
  save,
  ipos,
  openaiConfigured,
}: {
  kind: Kind;
  value: Schedule;
  busy: boolean;
  save: (path: string, body?: object) => Promise<void>;
  ipos: { id: string; name: string }[];
  openaiConfigured: boolean;
}) {
  const [testIpo, setTestIpo] = useState('');
  const [enabled, setEnabled] = useState(value.enabled);
  const [time, setTime] = useState(value.time);
  const [researchTime, setResearchTime] = useState(value.research_time || '');
  const [validationTime, setValidationTime] = useState(value.validation_time || '');
  const label =
    kind === 'RESULTS_DAILY'
      ? 'Today’s quarterly results · OpenAI'
      : kind === 'MARKET_DAILY'
        ? 'Daily market update · OpenAI'
        : kind === 'IPO_CLOSING'
          ? 'IPO closing day · image included'
          : 'IPO opening day · image included';
  return (
    <tr>
      <td>{label}</td>
      <td>
        <input
          aria-label={'Enable ' + label}
          type="checkbox"
          checked={enabled}
          disabled={busy}
          onChange={(e) => setEnabled(e.target.checked)}
        />
      </td>
      <td>
        <input
          aria-label={label + ' time in IST'}
          type="time"
          required
          value={time}
          disabled={busy}
          onChange={(e) => setTime(e.target.value)}
        />
        {kind === 'MARKET_DAILY' && (
          <details>
            <summary>Research and validation times</summary>
            <label>
              Research (IST)
              <input
                type="time"
                aria-label="Market research time in IST"
                value={researchTime}
                disabled={busy}
                onChange={(e) => setResearchTime(e.target.value)}
              />
            </label>
            <label>
              Validation (IST)
              <input
                type="time"
                aria-label="Market validation time in IST"
                value={validationTime}
                disabled={busy}
                onChange={(e) => setValidationTime(e.target.value)}
              />
            </label>
            <p>
              Leave blank for 10 and 5 minutes before publishing. All stages must finish before
              09:15 IST.
            </p>
          </details>
        )}
      </td>
      <td>
        {kind === 'MARKET_DAILY' && (
          <div>
            <button
              disabled={busy || !openaiConfigured}
              onClick={() => save('content-test', { kind })}
            >
              1. Generate today&apos;s market update · test
            </button>
            <p>
              Paid research: one test per IST day, separate from the scheduled request. Uses the
              market prompt, not a ChatGPT chat. Weekends or insufficient core data return
              SKIP_POST. Tests work with the schedule disabled.
            </p>
          </div>
        )}
        {kind === 'IPO_OPENING' && (
          <div>
            <label>
              Currently open IPO for test
              <select
                value={testIpo}
                onChange={(event) => setTestIpo(event.target.value)}
                disabled={busy}
              >
                <option value="">Choose an IPO</option>
                {ipos.map((ipo) => (
                  <option key={ipo.id} value={ipo.id}>
                    {ipo.name}
                  </option>
                ))}
              </select>
            </label>
            <button
              disabled={busy || !testIpo}
              onClick={() => save('content-test', { kind, ipo_id: testIpo })}
            >
              1. Generate selected IPO content and image · test
            </button>
            <p>
              Uses an open IPO even after its opening day. Test text and image say open for
              subscription. Scheduled posts still use the actual opening date.
            </p>
          </div>
        )}
        <button
          disabled={busy}
          onClick={() =>
            kind === 'RESULTS_DAILY' ? save('results-generate') : save('review', { kind })
          }
        >
          Pull content for review
        </button>{' '}
        <button
          disabled={busy || !time}
          onClick={() =>
            save('schedule', {
              kind,
              enabled,
              time,
              ...(kind === 'MARKET_DAILY' && (researchTime || value.research_time)
                ? { research_time: researchTime || null }
                : {}),
              ...(kind === 'MARKET_DAILY' && (validationTime || value.validation_time)
                ? { validation_time: validationTime || null }
                : {}),
            })
          }
        >
          Save schedule
        </button>{' '}
        <button
          disabled={busy || !value.enabled}
          onClick={() =>
            kind === 'RESULTS_DAILY' ? save('results-generate') : save('generate', { kind })
          }
        >
          {kind === 'MARKET_DAILY'
            ? "Get today's market-opening draft · OpenAI"
            : 'Generate next eligible draft'}
        </button>
      </td>
    </tr>
  );
}

function IPOManualVerification({
  id,
  busy,
  action,
}: {
  id: string;
  busy: boolean;
  action: (path: string, body?: object) => Promise<unknown>;
}) {
  const [confirmed, setConfirmed] = useState(false);
  const [note, setNote] = useState('');
  return (
    <fieldset disabled={busy}>
      <legend>Manually verify stale IPO data</legend>
      <p>
        Verify today's opening/closing date and current IPO status against a reliable source. This
        overrides feed freshness only, for today. Other checks remain mandatory.
      </p>
      <label>
        Verification source and notes
        <textarea value={note} maxLength={1000} onChange={(e) => setNote(e.target.value)} />
      </label>
      <label>
        <input
          type="checkbox"
          checked={confirmed}
          onChange={(e) => setConfirmed(e.target.checked)}
        />
        I independently verified these IPO dates and status today.
      </label>
      <button
        type="button"
        disabled={!confirmed || note.trim().length < 10}
        onClick={() => void action(id + '/verify-ipo', { confirmed, note })}
      >
        Save verification and prepare draft
      </button>
      <p>
        Text-only draft. Review it, then Approve and Publish now. This does not publish
        automatically.
      </p>
    </fieldset>
  );
}
