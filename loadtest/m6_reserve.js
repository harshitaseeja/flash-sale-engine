// M6: the reserve call (POST /checkout) in isolation, at a fixed arrival rate, with no waiting-
// room polling competing for the laptop's CPUs. Mints admission tokens with the DEV platform
// secret (the same format as flashsale.shared.signed), one fresh buyer per request.
import http from 'k6/http';
import crypto from 'k6/crypto';
import encoding from 'k6/encoding';
import { Counter } from 'k6/metrics';
import { headersFor } from './m3_common.js';

const C = __ENV.CHECKOUT_URL || 'http://host.docker.internal:8000';
const D = __ENV.DROP_ID, SECRET = __ENV.PLATFORM_SECRET, RATE = parseInt(__ENV.RATE || '50', 10);
const ok = new Counter('reserved'), bad = new Counter('not_reserved');
const s409 = new Counter('status_409'), s429 = new Counter('status_429'), s503 = new Counter('status_503'), s5xx = new Counter('status_5xx_other'), s0 = new Counter('status_none');
export const options = {
  scenarios: { reserve: { executor: 'constant-arrival-rate', rate: RATE, timeUnit: '1s',
    duration: __ENV.DURATION || '20s', preAllocatedVUs: 100, maxVUs: 1000 } },
  summaryTrendStats: ['p(50)', 'p(95)', 'p(99)', 'max'],
};
function uuid() {
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0; return (c === 'x' ? r : (r & 0x3) | 0x8).toString(16); });
}
function admissionToken(buyer) {
  const body = encoding.b64encode(JSON.stringify({ b: buyer, d: D, exp: Math.floor(Date.now() / 1000) + 120, u: 1 }), 'rawurl');
  return body + '.' + encoding.b64encode(crypto.hmac('sha256', SECRET, body, 'binary'), 'rawurl');
}
export default function () {
  const r = http.post(`${C}/checkout`, JSON.stringify({ admission_token: admissionToken(uuid()), qty: 1,
    idempotency_key: `iso-${__VU}-${__ITER}-${Math.random()}` }), headersFor(__VU));
  if (r.status === 201) ok.add(1); else bad.add(1);
  if (r.status === 409) s409.add(1); else if (r.status === 429) s429.add(1); else if (r.status === 503) s503.add(1);
  else if (r.status >= 500) s5xx.add(1); else if (r.status === 0) s0.add(1);
}
export function handleSummary(data) {
  const m = data.metrics, v = (n, k) => (m[n] ? m[n].values[k] : 0);
  const out = { rate: RATE, reserved: v('reserved', 'count'), not_reserved: v('not_reserved', 'count'),
    p50: v('http_req_duration', 'p(50)'), p95: v('http_req_duration', 'p(95)'), p99: v('http_req_duration', 'p(99)'),
    max: v('http_req_duration', 'max'), s409: v('status_409', 'count'), s429: v('status_429', 'count'),
    s503: v('status_503', 'count'), s5xx: v('status_5xx_other', 'count'), none: v('status_none', 'count') };
  return { stdout: JSON.stringify(out) + '\n', [`/out/${__ENV.TAG}.k6.json`]: JSON.stringify(out, null, 2) };
}
