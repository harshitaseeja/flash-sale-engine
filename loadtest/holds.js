// Hold load test: RATE buyers per second try to hold 1 unit of a drop with STOCK units.
// STOCK=100 tests correctness (sell-out); a huge STOCK means every request writes the hot row.
// Open workload model (constant-arrival-rate): requests keep arriving at RATE/s no matter how
// slow the server gets, like real flash-sale traffic (ADR-0007 §11, coordinated omission).
import http from 'k6/http';
import { Counter } from 'k6/metrics';

const BASE = __ENV.BASE_URL || 'http://host.docker.internal:8000';
const DROP_ID = __ENV.DROP_ID;
const STOCK = parseInt(__ENV.STOCK || '100', 10);
const RATE = parseInt(__ENV.RATE || '500', 10);
const DURATION = __ENV.DURATION || '5s';
const TAG = __ENV.TAG || 'run';
const ADAPTER = __ENV.ADAPTER || 'unknown';
const JSON_HEADERS = { headers: { 'Content-Type': 'application/json' } };

export const options = {
  scenarios: {
    buyers: {
      executor: 'constant-arrival-rate',
      rate: RATE,
      timeUnit: '1s',
      duration: DURATION,
      preAllocatedVUs: 200,
      maxVUs: 3000,
    },
  },
  summaryTrendStats: ['p(50)', 'p(95)', 'p(99)', 'max'],
};

const granted = new Counter('holds_granted');
const soldOut = new Counter('holds_sold_out');
const busy = new Counter('holds_busy');
const failed = new Counter('holds_failed');

function uuidv4() {
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    return (c === 'x' ? r : (r & 0x3) | 0x8).toString(16);
  });
}

export function setup() {
  const r = http.post(`${BASE}/drops/${DROP_ID}/stock`, JSON.stringify({ total: STOCK }), JSON_HEADERS);
  if (r.status !== 201) throw new Error(`could not create pool: ${r.status} ${r.body}`);
}

export default function () {
  const r = http.post(
    `${BASE}/drops/${DROP_ID}/holds`,
    JSON.stringify({ hold_id: uuidv4(), qty: 1 }),
    Object.assign({ responseCallback: http.expectedStatuses(201, 409, 503) }, JSON_HEADERS),
  );
  if (r.status === 201) granted.add(1);
  else if (r.status === 409) soldOut.add(1);
  else if (r.status === 503) busy.add(1);
  else failed.add(1);
}

export function handleSummary(data) {
  const m = data.metrics;
  const v = (name, key) => (m[name] ? m[name].values[key] : 0);
  const out = {
    tag: TAG, adapter: ADAPTER, rate: RATE, duration: DURATION, stock: STOCK, drop_id: DROP_ID,
    requests: v('http_reqs', 'count'),
    achieved_rps: Math.round(v('http_reqs', 'rate')),
    dropped_iterations: v('dropped_iterations', 'count'),
    holds_granted: v('holds_granted', 'count'),
    holds_sold_out: v('holds_sold_out', 'count'),
    holds_busy: v('holds_busy', 'count'),
    holds_failed: v('holds_failed', 'count'),
    latency_ms: {
      p50: v('http_req_duration', 'p(50)'), p95: v('http_req_duration', 'p(95)'),
      p99: v('http_req_duration', 'p(99)'), max: v('http_req_duration', 'max'),
    },
  };
  return { stdout: JSON.stringify(out) + '\n', [`/out/${TAG}.k6.json`]: JSON.stringify(out, null, 2) };
}
