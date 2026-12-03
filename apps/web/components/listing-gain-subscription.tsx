'use client';
import type { Company } from '@/lib/types';
import { EmailSubscription } from './email-subscription';

export function ListingGainSubscription({
  companies = [],
  asOf = 0,
}: {
  companies?: Company[];
  asOf?: number;
}) {
  const fresh = companies.filter(
    (c) =>
      !c.is_demo &&
      c.gmp != null &&
      c.gmp > 0 &&
      c.price_high &&
      c.price_high > 0 &&
      c.gmp_timestamp &&
      asOf - Date.parse(c.gmp_timestamp) >= 0 &&
      asOf - Date.parse(c.gmp_timestamp) <= 12 * 3600000,
  );
  const money = (n: number) =>
    new Intl.NumberFormat('en-IN', {
      style: 'currency',
      currency: 'INR',
      maximumFractionDigits: 0,
    }).format(n);
  return (
    <section className="subscription-page" aria-label="IPO Alerts">
      <div className="signup-layout">
        <aside className="signup-story">
          <p className="signup-eyebrow">MERAIPO • YOUR MARKET WATCH</p>
          <h2>
            Follow the opportunity.
            <br />
            <em>Know the risk.</em>
          </h2>
          <p>Opening-day reminders. Your GMP threshold. Straight to your inbox.</p>
          <svg
            viewBox="0 0 360 140"
            role="img"
            aria-label="Decorative market chart, not a price forecast"
            className="signup-chart"
          >
            <defs>
              <linearGradient id="signup-fill" x1="0" y1="0" x2="0" y2="1">
                <stop stopColor="#77e0b5" stopOpacity=".5" />
                <stop offset="1" stopColor="#77e0b5" stopOpacity="0" />
              </linearGradient>
            </defs>
            <path
              d="M10 115 L55 90 L95 104 L145 58 L185 75 L225 33 L265 49 L310 18 L350 30 L350 140 L10 140Z"
              fill="url(#signup-fill)"
            />
            <path
              d="M10 115 L55 90 L95 104 L145 58 L185 75 L225 33 L265 49 L310 18 L350 30"
              fill="none"
              stroke="#92f4ca"
              strokeWidth="4"
              strokeLinejoin="round"
            />
          </svg>
          <h3>Open IPOs · understand the possible gain</h3>
          <p className="signup-risk">
            GMP (grey market premium) is an unofficial extra price quoted before shares start
            trading on the stock exchange. It can change and does not guarantee a profit.
          </p>
          {[
            ['Mainboard', 15000],
            ['SME', 250000],
          ].map(([board, budget]) => {
            const best = fresh
              .filter((c) =>
                board === 'SME'
                  ? c.board.toUpperCase() === 'SME'
                  : c.board.toUpperCase() === 'MAINBOARD',
              )
              .sort((a, b) => b.gmp! / b.price_high! - a.gmp! / a.price_high!)[0];
            const percent = best ? (best.gmp! / best.price_high!) * 100 : null;
            return (
              <div className="signup-example" key={board}>
                <span>{board === 'SME' ? 'SME · smaller-company IPOs' : 'Mainboard IPOs'}</span>
                {best && percent !== null ? (
                  <>
                    <strong>{best.name}</strong>
                    <p>Example investment: {money(Number(budget))}</p>
                    <p>
                      Example gain: <b>{money((Number(budget) * percent) / 100)}</b>
                    </p>
                    <p>
                      Based on a {percent.toFixed(2)}% GMP above the IPO upper price. This gain
                      would apply only if the shares start trading at that premium.
                    </p>
                    <small>
                      GMP last updated:{' '}
                      {new Date(best.gmp_timestamp!).toLocaleString('en-IN', {
                        timeZone: 'Asia/Kolkata',
                      })}{' '}
                      IST
                    </small>
                  </>
                ) : (
                  <p>
                    We don’t have a recent GMP above the IPO price for an open {board} IPO, so we
                    can’t show a gain example yet. This does not mean the gain will be zero.
                  </p>
                )}
              </div>
            );
          })}
          <p className="signup-risk">
            Each example shows the open IPO with the highest positive GMP percentage updated within
            12 hours in its group. The example investments of ₹15,000 and ₹2,50,000 are for
            explanation only; check the IPO’s lot size and minimum application amount before
            applying. Example gain = example investment × GMP percentage, before fees. You may not
            receive shares. The actual listing price can be lower than the IPO price, and you could
            lose money.
          </p>
        </aside>
        <EmailSubscription />
      </div>
    </section>
  );
}
