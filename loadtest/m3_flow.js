// M3: the whole buyer journey with BUYERS concurrent buyers and a small drop.
// Each buyer: join (pre-queue until T0) → poll the counter (server-directed interval, capped at 1 s
// for the test) → admit when it's their turn → hold 1 unit → "pay" (commit). Stops on sold out.
import http from 'k6/http';
import { sleep } from 'k6';
import { Counter } from 'k6/metrics';
import { buyerToken, headersFor } from './m3_common.js';

const A = __ENV.ADMISSION_URL || 'http://host.docker.internal:8001';
const C = __ENV.CHECKOUT_URL || 'http://host.docker.internal:8000';
const D = __ENV.DROP_ID, M = __ENV.MERCHANT_ID, S = __ENV.SECRET;
const BUYERS = parseInt(__ENV.BUYERS || '2000', 10);
const DEBUG = __ENV.DEBUG === '1';
function fail(where, r) { errors.add(1); if (DEBUG) console.warn(`error at ${where}: ${r ? r.status + ' ' + r.body : 'no response'}`); }

export const options = {
  scenarios: { buyers: { executor: 'per-vu-iterations', vus: BUYERS, iterations: 1, maxDuration: '3m' } },
  summaryTrendStats: ['p(50)', 'p(95)', 'p(99)', 'max'],
};
const admitted = new Counter('admitted'), held = new Counter('held'), bought = new Counter('bought');
const soldOutSeen = new Counter('sold_out_seen'), holdSoldOut = new Counter('hold_sold_out');
const polls = new Counter('polls'), errors = new Counter('errors');
const turnExpired = new Counter('turn_expired'), gaveUp = new Counter('gave_up');
const retried = new Counter('retried');

function uuid() {
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0; return (c === 'x' ? r : (r & 0x3) | 0x8).toString(16);
  });
}

// Like a browser: retry a request that got no response at all (status 0), with jittered backoff.
// Laptop note: 2,000 clients connecting at once overflow macOS's default listen backlog (128).
function retrying(send) {
  let r = send();
  for (let i = 0; i < 4 && r.status === 0; i++) { retried.add(1); sleep(0.2 * 2 ** i * (0.5 + Math.random())); r = send(); }
  return r;
}

export default function () {
  const token = buyerToken(M, S, `buyer-${__VU}`);
  let ticket = null, position = 0;
  for (let i = 0; i < 120 && !ticket; i++) {              // join; pre-queue until the T0 shuffle
    const r = retrying(() => http.post(`${A}/a/drops/${D}/join`, JSON.stringify({ buyer_token: token }), headersFor(__VU)));
    if (r.status === 200) { ticket = r.json('ticket'); position = r.json('position'); break; }
    if (r.status !== 202) { fail('join', r); return; }
    sleep(Math.min(1, r.json('poll_after_ms') / 1000) * (0.8 + Math.random() * 0.4));
  }
  if (!ticket) { fail('join-timeout', null); return; }
  // Wait for our turn, polling as the server advises (ADR-0014 section 6): about a quarter of the
  // expected wait, clamped (0.5–5 s here so the test fits in minutes; production is 1–20 s).
  const deadline = Date.now() + 170000;
  let g = null;
  while (Date.now() < deadline) {
    const c = retrying(() => http.get(`${A}/a/drops/${D}/serving`, headersFor(__VU))); polls.add(1);
    if (c.status !== 200) { fail('serving', c); return; }
    if (c.json('state') === 'sold_out') { soldOutSeen.add(1); return; }
    const distance = position - c.json('serving');
    if (distance <= 0) {
      g = retrying(() => http.post(`${A}/a/drops/${D}/admit`, JSON.stringify({ ticket }), headersFor(__VU)));
      if (g.status === 200) break;
      if (g.status === 410) { soldOutSeen.add(1); return; }
      if (g.status === 409 && g.json('error') === 'turn_expired') { turnExpired.add(1); }
      else if (g.status !== 409) { fail('admit', g); return; }
    }
    const waitS = Math.max(distance, 1) / Math.max(c.json('rate_per_s'), 1) / 4;
    sleep(Math.min(5, Math.max(0.5, waitS)) * (0.8 + Math.random() * 0.4));
  }
  if (!g || g.status !== 200) { gaveUp.add(1); return; }
  admitted.add(1);
  const hold = uuid();
  const h = http.post(`${C}/drops/${D}/holds`, JSON.stringify({ hold_id: hold }), headersFor(__VU));
  if (h.status === 409) { holdSoldOut.add(1); return; }
  if (h.status !== 201) { fail('hold', h); return; }
  held.add(1);
  sleep(0.5 + Math.random());                             // "filling in details and paying"
  const p = http.post(`${C}/holds/${hold}/commit`);
  if (p.status === 200 && p.json('result') === 'sold') bought.add(1); else fail('commit', p);
}

export function handleSummary(data) {
  const m = data.metrics, v = (n) => (m[n] ? m[n].values.count : 0);
  const out = { buyers: BUYERS, admitted: v('admitted'), held: v('held'), bought: v('bought'),
    hold_sold_out: v('hold_sold_out'), sold_out_seen: v('sold_out_seen'), polls: v('polls'),
    turn_expired: v('turn_expired'), gave_up: v('gave_up'), retried: v('retried'),
    errors: v('errors'), http_reqs: v('http_reqs'),
    p99_ms: m.http_req_duration.values['p(99)'] };
  return { stdout: JSON.stringify(out) + '\n', [`/out/${__ENV.TAG}.k6.json`]: JSON.stringify(out, null, 2) };
}
