// M4: the whole journey. join → wait turn → admit → checkout → details → pay → confirmed.
// Each buyer's behaviour is a seeded draw (see docs/experiments/m4-checkout-end-to-end.md).
import http from 'k6/http';
import { sleep } from 'k6';
import { Counter } from 'k6/metrics';
import { buyerToken, headersFor } from './m3_common.js';

const A = __ENV.ADMISSION_URL || 'http://host.docker.internal:8001';
const C = __ENV.CHECKOUT_URL || 'http://host.docker.internal:8000';
const D = __ENV.DROP_ID, M = __ENV.MERCHANT_ID, S = __ENV.SECRET;
const BUYERS = parseInt(__ENV.BUYERS || '2000', 10);

export const options = {
  scenarios: { buyers: { executor: 'per-vu-iterations', vus: BUYERS, iterations: 1, maxDuration: '9m' } },
  summaryTrendStats: ['p(50)', 'p(95)', 'p(99)', 'max'],
};
const c = (n) => new Counter(n);
const confirmed = c('confirmed'), failedCapture = c('failed_capture'), abandoned = c('abandoned');
const declinedRetry = c('declined_then_retried'), soldOut = c('sold_out_seen'), turnExpired = c('turn_expired');
const holdSoldOut = c('checkout_sold_out'), retried = c('retried'), errors = c('errors'), gaveUp = c('gave_up');
const DEBUG = __ENV.DEBUG === '1';
// Every error always logs its reason (decision log D-013: failures must leave evidence; run 2's
// two errors left none). DEBUG only adds more detail elsewhere.
function fail(where, r) { errors.add(1); console.warn(`error at ${where}: ${r ? r.status + ' ' + String(r.body).slice(0, 200) : ''}`); }

// Like a browser: retry when there was no response (status 0), and when the server says
// "busy" (429) or "temporarily unavailable" (503), waiting as long as Retry-After asks (capped).
function retrying(send) {
  let r = send();
  for (let i = 0; i < 6 && (r.status === 0 || r.status === 429 || r.status === 503); i++) {
    retried.add(1);
    const hinted = parseFloat((r.headers && r.headers['Retry-After']) || '0');
    sleep(Math.min(8, Math.max(hinted, 0.2 * 2 ** i)) * (0.5 + Math.random()));
    r = send();
  }
  return r;
}
function seeded(vu) { const x = Math.sin(vu * 9301 + 49297) * 233280; return x - Math.floor(x); }  // deterministic per buyer
const post = (url, body, headers) => retrying(() => http.post(url, JSON.stringify(body), headers || headersFor(__VU)));

export default function () {
  const token = buyerToken(M, S, `buyer-${__VU}`);
  let ticket = null, position = 0;
  for (let i = 0; i < 200 && !ticket; i++) {
    const r = post(`${A}/a/drops/${D}/join`, { buyer_token: token });
    if (r.status === 200) { ticket = r.json('ticket'); position = r.json('position'); break; }
    if (r.status !== 202) { fail('join', r); return; }
    sleep(Math.min(1, r.json('poll_after_ms') / 1000) * (0.8 + Math.random() * 0.4));
  }
  if (!ticket) { fail('join-timeout', null); return; }

  const deadline = Date.now() + 500000;
  let admissionToken = null;
  while (Date.now() < deadline && !admissionToken) {
    const s = retrying(() => http.get(`${A}/a/drops/${D}/serving`, headersFor(__VU)));
    if (s.status !== 200) { fail('serving', s); return; }
    if (s.json('state') === 'sold_out') { soldOut.add(1); return; }
    const distance = position - s.json('serving');
    if (distance <= 0) {
      const g = post(`${A}/a/drops/${D}/admit`, { ticket });
      if (g.status === 200) { admissionToken = g.json('admission_token'); break; }
      if (g.status === 410) { soldOut.add(1); return; }
      if (g.status === 409 && g.json('error') === 'turn_expired') turnExpired.add(1);
      else if (g.status !== 409) { fail('admit', g); return; }
    }
    sleep(Math.min(5, Math.max(0.5, Math.max(distance, 1) / Math.max(s.json('rate_per_s'), 1) / 4)) * (0.8 + Math.random() * 0.4));
  }
  if (!admissionToken) { gaveUp.add(1); return; }

  const start = post(`${C}/checkout`, { admission_token: admissionToken, qty: 1, idempotency_key: `start-${__VU}-xyz` });
  if (start.status === 409 && start.json('error') === 'sold_out') { holdSoldOut.add(1); return; }
  if (start.status !== 201) { fail('checkout', start); return; }
  const rid = start.json('reservation.reservation_id');
  const session = headersFor(__VU, { 'X-Checkout-Session': start.json('session_token') });

  const roll = seeded(__VU);
  if (roll >= 0.9) { abandoned.add(1); return; }                 // 10%: walks away
  sleep(0.5 + Math.random());                                     // fills in details
  retrying(() => http.put(`${C}/reservations/${rid}/details`, JSON.stringify({ city: 'Pune' }), session));
  let method = roll < 0.7 ? 'tok_card' : roll < 0.8 ? 'tok_upi' : roll < 0.85 ? 'tok_decline' : 'tok_capture_fail';
  let pay = post(`${C}/reservations/${rid}/pay`, { method_token: method, idempotency_key: `pay-${__VU}-1-xyz` }, session);
  if (pay.status === 200 && pay.json('payment') === 'declined') {
    declinedRetry.add(1);
    sleep(1 + Math.random());
    pay = post(`${C}/reservations/${rid}/pay`, { method_token: 'tok_card', idempotency_key: `pay-${__VU}-2-xyz` }, session);
  }
  if (pay.status !== 200) { fail('pay', pay); return; }
  const state = pay.json('state');
  if (state === 'confirmed') confirmed.add(1);
  else if (state === 'failed') failedCapture.add(1);
  else fail('pay-state:' + state, pay);
}

export function handleSummary(data) {
  const m = data.metrics, v = (n) => (m[n] ? m[n].values.count : 0);
  const out = { buyers: BUYERS };
  for (const n of ['confirmed', 'failed_capture', 'abandoned', 'declined_then_retried', 'sold_out_seen',
    'checkout_sold_out', 'turn_expired', 'gave_up', 'retried', 'errors', 'http_reqs']) out[n] = v(n);
  out.p99_ms = m.http_req_duration.values['p(99)'];
  return { stdout: JSON.stringify(out) + '\n', [`/out/${__ENV.TAG}.k6.json`]: JSON.stringify(out, null, 2) };
}
