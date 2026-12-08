// M8 Q5: hammer /serving through the CDN stand-in at a fixed arrival rate, with a cache-busting
// query string and a random header on every request. Tallies X-Cache so the hit ratio is measured.
import http from 'k6/http';
import { Counter } from 'k6/metrics';
const hit = new Counter('cache_hit'), miss = new Counter('cache_miss'), other = new Counter('cache_other');
const bad = new Counter('status_not_200');
const URL = __ENV.CDN_URL || 'http://cdn:8080', D = __ENV.DROP_ID, RATE = parseInt(__ENV.RATE || '5000', 10);
export const options = {
  scenarios: { load: { executor: 'constant-arrival-rate', rate: RATE, timeUnit: '1s',
    duration: __ENV.DURATION || '30s', preAllocatedVUs: 400, maxVUs: 3000 } },
  summaryTrendStats: ['p(50)', 'p(99)', 'max'],
};
export default function () {
  const r = http.get(`${URL}/a/drops/${D}/serving?cb=${Math.random()}`, { headers: { 'X-Bust': `${Math.random()}` } });
  if (r.status !== 200) bad.add(1);
  const x = r.headers['X-Cache'];
  if (x === 'HIT' || x === 'UPDATING' || x === 'STALE') hit.add(1); else if (x === 'MISS' || x === 'EXPIRED') miss.add(1); else other.add(1);
}
export function handleSummary(data) {
  const m = data.metrics, v = (n, k) => (m[n] ? m[n].values[k] : 0);
  const out = { rate: RATE, requests: v('http_reqs', 'count'), achieved_rps: Math.round(v('http_reqs', 'rate')),
    dropped: v('dropped_iterations', 'count'), p50: v('http_req_duration', 'p(50)'), p99: v('http_req_duration', 'p(99)'),
    hits: v('cache_hit', 'count'), misses: v('cache_miss', 'count'), other: v('cache_other', 'count'), not_200: v('status_not_200', 'count') };
  return { stdout: JSON.stringify(out) + '\n', [`/out/${__ENV.TAG}.k6.json`]: JSON.stringify(out, null, 2) };
}
