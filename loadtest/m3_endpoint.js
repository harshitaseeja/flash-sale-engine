// M3: capacity of one admission endpoint at a fixed arrival rate (open model).
// ENDPOINT=serving: GET the cacheable counter. ENDPOINT=join: a new buyer joins each request.
import http from 'k6/http';
import { Counter } from 'k6/metrics';
const c2 = new Counter('status_2xx'), c4 = new Counter('status_4xx'), c429 = new Counter('status_429');
const c5 = new Counter('status_5xx'), c0 = new Counter('status_none');
function tally(r) { if (r.status === 0) c0.add(1); else if (r.status >= 500) c5.add(1); else if (r.status === 429) { c429.add(1); c4.add(1); } else if (r.status >= 400) c4.add(1); else c2.add(1); }
import { buyerToken, headersFor } from './m3_common.js';

const A = __ENV.ADMISSION_URL || 'http://host.docker.internal:8001';
const D = __ENV.DROP_ID, M = __ENV.MERCHANT_ID, S = __ENV.SECRET;
const ENDPOINT = __ENV.ENDPOINT || 'serving';
const RATE = parseInt(__ENV.RATE || '1000', 10);

export const options = {
  scenarios: { load: { executor: 'constant-arrival-rate', rate: RATE, timeUnit: '1s',
    duration: __ENV.DURATION || '10s', preAllocatedVUs: 300, maxVUs: 3000 } },
  summaryTrendStats: ['p(50)', 'p(95)', 'p(99)', 'max'],
};

export default function () {
  if (ENDPOINT === 'serving') {
    tally(http.get(`${A}/a/drops/${D}/serving`, headersFor(__VU)));
  } else {
    const ref = `vu${__VU}-it${__ITER}-${Math.random()}`;
    tally(http.post(`${A}/a/drops/${D}/join`, JSON.stringify({ buyer_token: buyerToken(M, S, ref) }), headersFor(__VU)));
  }
}

export function handleSummary(data) {
  const m = data.metrics, v = (n, k) => (m[n] ? m[n].values[k] : 0);
  const out = { endpoint: ENDPOINT, rate: RATE, requests: v('http_reqs', 'count'),
    achieved_rps: Math.round(v('http_reqs', 'rate')), failed_rate: v('http_req_failed', 'rate'),
    dropped: v('dropped_iterations', 'count'),
    p50: v('http_req_duration', 'p(50)'), p95: v('http_req_duration', 'p(95)'),
    p99: v('http_req_duration', 'p(99)'), max: v('http_req_duration', 'max'),
    status_2xx: v('status_2xx', 'count'), status_4xx: v('status_4xx', 'count'), status_429: v('status_429', 'count'),
    status_5xx: v('status_5xx', 'count'), status_none: v('status_none', 'count') };
  return { stdout: JSON.stringify(out) + '\n', [`/out/${__ENV.TAG}.k6.json`]: JSON.stringify(out, null, 2) };
}
