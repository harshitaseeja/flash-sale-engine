// Shared k6 helpers for M3: merchant-signed buyer tokens (ADR-0013), same format as
// flashsale.shared.signed: base64url(json) "." base64url(HMAC-SHA256).
import crypto from 'k6/crypto';
import encoding from 'k6/encoding';

function hexToBytes(hex) {
  const out = new Uint8Array(hex.length / 2);
  for (let i = 0; i < out.length; i++) out[i] = parseInt(hex.substr(i * 2, 2), 16);
  return out.buffer;
}

export function buyerToken(merchantId, secretHex, buyerRef) {
  const payload = JSON.stringify({ b: buyerRef, exp: Math.floor(Date.now() / 1000) + 600, m: merchantId });
  const body = encoding.b64encode(payload, 'rawurl');
  const mac = crypto.hmac('sha256', hexToBytes(secretHex), body, 'binary');
  return body + '.' + encoding.b64encode(mac, 'rawurl');
}

export const JSON_HEADERS = { headers: { 'Content-Type': 'application/json' } };

// Each simulated buyer is its own client, as production sees them behind a CDN: a stable
// per-VU address in X-Forwarded-For, which the API reads only when told k6 is a trusted hop (FLASHSALE_TRUSTED_PROXY_HOPS=1, D-039).
export function clientIp(vu) { return `100.64.${Math.floor(vu / 250) % 256}.${vu % 250 + 1}`; }
export function headersFor(vu, extra) {
  return { headers: Object.assign({ 'Content-Type': 'application/json', 'X-Forwarded-For': clientIp(vu) }, extra || {}) };
}
