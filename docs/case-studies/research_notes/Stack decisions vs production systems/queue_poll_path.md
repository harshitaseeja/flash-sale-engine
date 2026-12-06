# Queue-status poll path: is "CDN-cached serving counter + position in a signed token" what real waiting rooms do?

Proposed design under test: publish the serving counter (highest admitted position) as a tiny CDN-cacheable resource (~1 s TTL). Put each buyer's position in a signed token. The browser compares the two, so most polls never reach app servers. Target: ~500k concurrent waiters, ~50k polls/s.

Researched 2026-12-06. Facts already in `virtual-waiting-rooms.md` and `ticketing.md` are only restated where the poll path needs them.

## AWS Virtual Waiting Room: is the serving counter a cached public endpoint?

### Takeaway
Yes, almost exactly. The AWS reference implementation serves `GET /serving_num` through CloudFront with a 1–5 s TTL. The cache key is only `event_id`. The sample browser client polls it every 3 s and compares it with its own stored position. The difference from our proposal is that the position is not in a signed token. The client fetches its position by `request_id` from a separate cached endpoint. Admission is still a server call (`generate_token`), which re-checks the position against Redis.

### Cited Findings
- `get_serving_num.py` reads the Redis `SERVING_COUNTER` and returns `{"serving_counter": ...}`. It sends no `Cache-Control` header, so CloudFront's cache policy sets the TTL. — [AWS repo, get_serving_num.py](https://raw.githubusercontent.com/aws-solutions/virtual-waiting-room-on-aws/main/source/core-api/lambda_functions/get_serving_num.py)
- The CloudFormation template creates `PublicApiCloudFront` ("CDN for Waiting Room Public API"). `/serving_num` has no path-specific behavior, so it falls to the default `CachePolicy`:
  - TTLs: `DefaultTTL: 5`, `MaxTTL: 5`, `MinTTL: 1`.
  - Cache key: the query-string whitelist holds only `event_id`. Cookies and headers are excluded with `CookieBehavior: none` and `HeaderBehavior: none`.
  - So every waiter for an event shares one cache object per edge.
  — [AWS repo, deployment/virtual-waiting-room-on-aws.json](https://raw.githubusercontent.com/aws-solutions/virtual-waiting-room-on-aws/main/deployment/virtual-waiting-room-on-aws.json)
- Same template, per-user endpoints:
  - `/queue_num` uses `EventRequestMaxCachePolicy`: `DefaultTTL: 86400`, `MaxTTL: 31536000`, keyed on `event_id` and `request_id`. A user's assigned position is immutable, so it can be cached at the edge for a day.
  - `/queue_pos_expiry` uses a 1–5 s TTL keyed on `event_id` and `request_id`.
  - `/public_key` is cached for a day.
  — [same template](https://raw.githubusercontent.com/aws-solutions/virtual-waiting-room-on-aws/main/deployment/virtual-waiting-room-on-aws.json)
- The origin request policy forwards no cookies or headers. CloudFront adds an `x-api-key` custom header to origin requests, so the API Gateway origin only accepts traffic via CloudFront. — [same template](https://raw.githubusercontent.com/aws-solutions/virtual-waiting-room-on-aws/main/deployment/virtual-waiting-room-on-aws.json)
- The sample waiting-room site (`ServingPosition.vue`) polls the serving counter in the browser:
  - It sets `UPDATE_INTERVAL_MS = 3000` and calls `${publicApiUrl}/serving_num?event_id=...` on a repeating timer.
  - It shows "Counter N and lower are being served" by comparing `queuePosition` (the serving counter) with `myPosition`.
  - It retries with exponential backoff, up to 10 retries.
  — [AWS repo, ServingPosition.vue](https://raw.githubusercontent.com/aws-solutions/virtual-waiting-room-on-aws/main/source/sample-waiting-room-site/src/components/ServingPosition.vue)
- `MyPosition.vue` gets the user's number in two steps: `POST /assign_queue_num` returns a request ID, then it looks up the position by that request ID. The client keeps the position in local app state (Vuex), not in a signed token. — [AWS repo, MyPosition.vue](https://raw.githubusercontent.com/aws-solutions/virtual-waiting-room-on-aws/main/source/sample-waiting-room-site/src/components/MyPosition.vue)
- The architecture doc confirms the setup:
  - "The public API is configured with a CloudFront distribution with multiple caching policies based on the API called."
  - The waiting page "periodically updates the serving position."
  — [AWS repo, software-architecture.md](https://raw.githubusercontent.com/aws-solutions/virtual-waiting-room-on-aws/main/docs/software-architecture.md)
- Known from earlier notes: `POST /generate_token` returns 202 while `queue_position > serving_counter`. Once served, it issues an RS256 JWT that includes `queue_position`. Issuance is idempotent per request ID. The solution is discontinued and the repo was archived in Nov 2025. — see `virtual-waiting-rooms.md` [10][12][8]

### Inferences
- This is the closest public precedent for the proposal. A shared, cookie-less, query-whitelisted counter object at the edge, polled every few seconds, with the turn check done in the browser.
- The browser comparison only drives the UI. The real gate is a server call (`generate_token`) that re-checks Redis. Our design should do the same: when the browser sees its turn, it calls an uncached admit endpoint that verifies `token.position <= serving_counter` on the server.
- The whitelist-only cache key also blocks a cheap attack. Appending random query parameters to bust the cache would otherwise send every poll to origin.
- We can move the position into a signed token instead of AWS's cached `/queue_num` lookup. That removes one per-user endpoint. AWS shows per-user immutable data can also be edge-cached by `request_id`, so either works.

### Gaps
- No published load or throughput numbers for this AWS design. The implementation-guide pages are 404 and the design-considerations page could not be read; see `virtual-waiting-rooms.md`.
- I did not check whether CloudFront caches the 202 response from `/queue_num` before a position exists. That would be a stale-response bug with a one-day TTL.

## Cloudflare Waiting Room: how a queued client learns its turn

### Takeaway
Every refresh is a full request to Cloudflare's edge Worker. The Worker decides using room state cached per data center, so the poll never reaches the customer's origin. The turn decision is made at the edge, not in the browser. The cookie is rewritten on every response, which lets the server enforce the refresh interval. A shared static counter object cannot do that.

### Cited Findings
- A queued client gets a Waiting Room response with `inWaitingRoom`, `waitTime`, `waitTimeKnown`, `waitTimeFormatted`, `queueIsFull`, `queueAll`, `lastUpdated` and `refreshIntervalSeconds` (20 in the example). — [Cloudflare docs, mobile traffic](https://developers.cloudflare.com/waiting-room/how-to/mobile-traffic/)
- The client must retry every `refreshIntervalSeconds` to move up the queue. Browsers do this automatically. Admission happens when the request is forwarded to the origin and the origin's response comes back instead of the queue response. — [Cloudflare docs, mobile traffic](https://developers.cloudflare.com/waiting-room/how-to/mobile-traffic/)
- The cookie "is mandatory regardless of a user having been queued or not". Each response updates it, and a request without one goes to the back of the queue. — [Cloudflare docs, mobile traffic](https://developers.cloudflare.com/waiting-room/how-to/mobile-traffic/)
- Known from earlier notes:
  - Each request runs a Worker in the nearest data center that reads a per-data-center Cache API snapshot of room state. Durable Objects aggregate the counts.
  - The cookie is encrypted, so its contents are opaque to the client, and holds `bucketId`, `acceptedAt` and `lastCheckInTime`.
  - The server enforces the minimum refresh interval and adds a pseudo-random offset to each check-in.
  - Queued users usually refresh about every 20 s.
  — see `virtual-waiting-rooms.md` [1][2][3]

### Inferences
- Cloudflare's poll path is "cheap" because edge compute plus an edge-cached global state answers it, not because the CDN serves a static object. The design pays for a Worker invocation on every poll and gets in return server-side turn decisions, anti-gaming via `lastCheckInTime`, and per-user wait estimates.
- An encrypted cookie hides the position from the user. That is a different choice from a signed-but-readable token.

### Gaps
- No public per-poll cost or capacity figures for the Waiting Room edge path.

## Queue-it: client polling, token, and what the browser talks to

### Takeaway
The browser's queue page calls a per-Queue-ID status API on Queue-it's own servers (QueueFront on EC2 behind ALB and WAF). CloudFront serves only static assets. The status API tells the page when to call next, so the poll interval is set by the server and used as a backoff lever. This contradicts the "CDN answers most polls" part of the proposal. Queue-it pays for per-user origin polls and sizes its fleet to absorb them.

### Cited Findings
- From the High Availability White Paper, dated 24 Sep 2026:
  - Queue-it uses CloudFront "to cache static assets like images". Pages load assets from the edge, which reduces requests to QueueFront.
  - QueueFront has a "tailored cache service layer" in front of PostgreSQL and DynamoDB.
  — [Queue-it High Availability White Paper](https://queue-it.com/media/vm3ol1li/queue-it-high-availability-white-paper.pdf)
- Same paper: backoff applies to "waiting room page status API calls to get specific Queue ID information". That information includes expected wait and the number of Queue IDs ahead. The API "responds with the next time it should be called". If the API times out, the page shows the latest correct response (cached data). — [white paper](https://queue-it.com/media/vm3ol1li/queue-it-high-availability-white-paper.pdf)
- Same paper: WAF rules cap "how many requests per minute can occur for a single Queue ID", regardless of IP. QueueFront redirects suspicious requests to a challenge page, for example when one IP asks for many Queue IDs. — [white paper](https://queue-it.com/media/vm3ol1li/queue-it-high-availability-white-paper.pdf)
- Same paper, isolation and capacity:
  - A cell-based design maps each customer subdomain (`customerid.queue-it.net`) to one of at least three partitions per region.
  - Autoscaling takes 2–5 minutes, so planned events are pre-scaled.
  - A load test ran 1 million users joining per minute for 2 minutes, with 0 ALB 503s and 2 million inflows registered.
  — [white paper](https://queue-it.com/media/vm3ol1li/queue-it-high-availability-white-paper.pdf)
- Known from earlier notes: the `queueittoken` handed back to the protected site holds the event ID, queue ID, timestamp, validity and an HMAC-SHA256 hash. It does **not** carry a queue position. It is an admission credential, issued after the wait. — see `virtual-waiting-rooms.md` [21]

### Inferences
- In Queue-it, position lives on the server and is looked up by Queue ID on each poll. That is the opposite of a client-held position. They answer the cost with per-ID WAF rate limits, server-set intervals, pre-scaling, and a cache in front of the DB, not with CDN offload.
- A server-dictated "next call at" time is worth copying even with a static counter. Put a global `poll_after_ms` in the counter object. The client can also scale it by its distance to the front (inference).

### Gaps
- No public poll-interval value or per-event status QPS from Queue-it.

## SeatGeek waiting room (Fastly edge plus AWS backend)

### Takeaway
SeatGeek avoids polling for the turn signal. It pushes the access token over a WebSocket. The Fastly edge only validates access tokens and zone state from an edge dictionary, and caches 429s as a circuit breaker. There is no shared counter for clients to compare against.

### Cited Findings
- Known from earlier notes:
  - The browser opens a WebSocket and gets a visitor token.
  - An exchanger turns visitor tokens into access tokens in DynamoDB, and a DynamoDB Stream pushes each access token to the client. The client never polls.
  - Fastly validates access tokens and zone state at the edge with no backend call.
  - A full bucket returns a 429 that Fastly caches.
  - Edge dictionary replication takes about 30 s.
  — see `ticketing.md` [10][11][12]
- Fastly's own "stateful waiting room" Compute tutorial (undated) is the closest to our token idea:
  - Each visitor's position is stored in a "tamper-proof cookie" (JWS, signed and with an expiry).
  - Two Redis counters (back of queue, and a "now serving" cursor) live in Upstash over HTTP.
  - The edge forwards to origin once the cursor reaches the visitor's number.
  - The holding page uses a `Refresh` header.
  - The comparison happens at the edge, and every check does an HTTP round trip to Redis. It is not cached.
  - Rotating the signing key invalidates all positions, which the tutorial frames as an emergency reset.
  — [Fastly docs, stateful waiting room tutorial](https://www.fastly.com/documentation/solutions/tutorials/compute/stateful-waiting-room/)

### Inferences
- The Fastly tutorial confirms "signed position token plus serving cursor" is an idiomatic pattern. It does the compare at the edge rather than in the browser. Its Redis call per check would need caching to reach 50k req/s.

### Gaps
- No public SeatGeek WebSocket connection counts or per-connection cost.

## Shopify checkout throttle / queue

### Takeaway
Shopify (2017) ran a close cousin of the proposal on its Nginx/OpenResty load balancers:
- A signed cookie holds the customer's arrival timestamp, which acts as their position.
- Each load balancer computes its own threshold, which acts as its serving counter. There is no shared store.
- The comparison is done on the load balancer, not in the browser.

### Cited Findings
- Part I (Emil Stolarsky, 3 Feb 2017):
  - The throttle is a leaky bucket on the Nginx + OpenResty Lua edge tier, and the bucket resets every 5 seconds.
  - Throttled users get a queue page that Nginx caches. Its JavaScript "constantly polled the `/checkout` endpoint".
  - Users without JavaScript get a meta refresh.
  - Admitted users get a "securely signed cookie" to skip the throttle.
  - Flaw: random polling turned the queue into a lottery. Some waited about 40 minutes and others arrived after the sale had sold out.
  — [Shopify Engineering, Part I](https://shopify.engineering/surviving-flashes-of-high-write-traffic-using-scriptable-load-balancers-part-i)
- Part II (Emil Stolarsky, 5 Feb 2017):
  - The first checkout attempt stores a timestamp in a "securely signed cookie".
  - Each load balancer sets its own threshold from the timestamps seen in its last bucket. A proportional-only (P of PID) controller tunes it so the bucket gets exactly its limit.
  - A shared DB of timestamps was rejected as a new point of failure. Cross-data-center Redis replication was called nontrivial and slow.
  - The gap between median and p95 wait time narrowed after the change.
  - No poll interval is given.
  — [Shopify Engineering, Part II](https://shopify.engineering/surviving-flashes-of-high-write-traffic-using-scriptable-load-balancers-part-ii)

### Inferences
- Shopify shows that position in a signed client-held token works in production at flash-sale scale. It also shows a serving threshold can be approximate and local per node. Fairness becomes approximate, which our earlier notes already accept for Cloudflare.
- Polls still hit Shopify's edge tier (its own load balancers), but not the app servers. Our proposal moves that edge tier to a CDN.

### Gaps
- Whether Shopify's current checkout queue (post-2017) still works this way is not covered by any source I found. No newer Shopify engineering post on the queue poll path turned up.

## Ticketmaster Smart Queue: how status is served

### Takeaway
There is no public technical description. Only consumer guidance exists: don't refresh, one tab, and manual refreshes can get you flagged.

### Cited Findings
- Consumer guides say to use one tab per show and not to refresh manually, which can get you flagged as a bot. Your position survives sign-out and errors. — see `ticketing.md` [5][7]

### Inferences
- The "don't refresh" guidance suggests the page polls on its own schedule and that extra requests are policed, not served cheaply. This is unconfirmed.

### Gaps
- No Ticketmaster engineering source on the status endpoint, interval, or caching. I did not spend further searches here, given earlier notes found no Ticketmaster architecture posts.

## Risks of the proposed design

### Takeaway
The pattern is sound if the browser comparison is treated as a UI hint and admission stays a server check. The main risks are:
- herd bursts when the counter jumps;
- token sharing or replay at the admit step;
- loss of server-side poll-rate enforcement;
- CDN request cost of roughly $180 per hour at 50k req/s at US list price.

### Cited Findings
- **Request collapsing protects origin on expiry.** When a cached object expires, CloudFront forwards one request per edge location and pauses the other simultaneous requests with the same cache key. It serves them the first response. Collapsing only works when requests share a cache key, so caching on cookies, headers or extra query strings breaks it. — [AWS CloudFront docs, request collapsing](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/RequestAndResponseBehaviorCustomOrigin.html)
- **Stale on error.** If the origin is unavailable, CloudFront can serve the expired cached object. — [AWS CloudFront docs](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/RequestAndResponseBehaviorCustomOrigin.html)
- **CDN cost.** CloudFront US pricing is $0.0100 per 10,000 HTTPS requests. Origin Shield requests in the US are $0.0075 per 10,000. — [AWS CloudFront pricing](https://aws.amazon.com/cloudfront/pricing/pay-as-you-go) (via search snippet; confirm on the live page)
- **Position disclosure is normal practice.** AWS's sample UI shows "Your counter number is N" [MyPosition.vue](https://raw.githubusercontent.com/aws-solutions/virtual-waiting-room-on-aws/main/source/sample-waiting-room-site/src/components/MyPosition.vue). Queue-it's status API returns the number of Queue IDs ahead [white paper](https://queue-it.com/media/vm3ol1li/queue-it-high-availability-white-paper.pdf). Cloudflare is the exception: its cookie is encrypted (`virtual-waiting-rooms.md` [1]).
- **Signing stops tampering, not sharing.** Fastly's tutorial signs the position cookie so people "can't cheat" by editing it. Its listed next steps (per-IP limits, CAPTCHA) acknowledge it does not stop one person holding many positions. — [Fastly tutorial](https://www.fastly.com/documentation/solutions/tutorials/compute/stateful-waiting-room/)
- **Per-ID rate limiting exists in production.** Queue-it caps requests per minute per Queue ID at the WAF. — [white paper](https://queue-it.com/media/vm3ol1li/queue-it-high-availability-white-paper.pdf)
- **Coarse counter advances.** AWS's Periodic inlet advances the serving counter once per minute by a fixed amount (`virtual-waiting-rooms.md` [9][10]). Cloudflare adds a pseudo-random offset to check-ins so clients can't time polls just before slots open (`virtual-waiting-rooms.md` [3]).

### Inferences
**Budget arithmetic**
- 500k waiters at 50k req/s means a uniform poll interval of 10 s.
- Cost: 50k × 3,600 = 180M requests per hour, or about $180/hour at the US HTTPS list price. Bandwidth is negligible for a ~100-byte body. Free tier and committed-use discounts are ignored.
- Origin load becomes about (number of edge caches) / TTL. With a 1 s TTL that is at most hundreds of requests per second. With Origin Shield it collapses to about 1 req/s per shield region. Either way it is small next to Redis capacity.

**Admission latency**
- Worst-case delay from counter advance to the browser noticing ≈ CDN TTL (1 s) + poll interval (10 s) + origin publish lag.
- That delay is dead time for each admitted slot. If admitted users must act within a grace window, size it at 10 s or more.
- Distance-scaled polling cuts both latency and load. Users far back poll every 30–60 s and users near the front every 2–3 s. Base it on `(position − serving) / admit_rate` and add jitter.

**Herd at the admit step**
- If the counter jumps by N at once, up to N browsers call the uncached admit endpoint within one poll interval.
- Advance the counter in small steps, e.g. every second (rate/60 per step), rather than AWS-style once a minute. Jitter client polls.
- The admit endpoint must be idempotent per token (as in AWS `generate_token`) and rate-limited per token.

**Loss of server-side poll policing**
- A shared static object cannot see who is polling, unlike Cloudflare's `lastCheckInTime`. Bots can poll faster, but gain nothing because admission is checked on the server. Their only cost lands on our CDN bill and edge rate limits.
- Calls to the uncached admit endpoint are the abuse surface. Rate-limit them per token and per IP, and return 425/429 quickly from cheap state.

**Token sharing and replay**
- A copied position token works on any device. Make admission single-use. On the first successful admit, record `token_id → admitted`. Later redemptions are refused or return the same session, idempotently.
- Bind the token to user/account ID. It cannot be bound to IP because mobile IPs change.
- One position per identity is enforced at join time, not here; see `virtual-waiting-rooms.md` [22].

**Cache hygiene**
- Key the counter object only on drop ID. Strip cookies, headers and unknown query strings, as AWS does with `QueryStringBehavior: whitelist`. Otherwise cache-busting turns the CDN into a pass-through.
- Send `Cache-Control: public, max-age=1` (or `s-maxage=1`). The client must not add timestamps to the URL.

**Counter object contents**
- Besides `serving`, include `poll_after_ms`, `state` (`blockade`/`throttle`/`sold_out`/`paused`), `admit_rate`, and `updated_at`.
- This makes the one cached object a broadcast channel for "sold out, stop waiting" (SeatGeek-style broadcast) and gives server-directed intervals (Queue-it-style) with no per-user origin calls.

**Stale or dead origin**
- With stale-on-error, waiters keep seeing an old counter and the UI just looks frozen. This is safe, because admission is checked on the server.
- Show `updated_at` so a frozen counter is visible to users.

### Gaps
- No vendor publishes measured CDN hit ratios, origin QPS, or cost for a waiting-room counter object. The cost figure above is list-price arithmetic only.
- I found no primary source comparing the per-request cost of edge compute (Cloudflare Workers, Fastly Compute) with a plain CDN cache hit for this workload. That comparison is out of scope here.

## Verdict

### Takeaway
**Mixed, leaning supported.**
- The AWS reference solution does almost exactly the proposed poll path: a public serving counter behind CloudFront with a 1–5 s TTL keyed only on event, the browser polling every 3 s and comparing it with its own number, and a server re-check at token issuance.
- Shopify (2017) and Fastly's tutorial put the position in a signed cookie, but compare at the edge or load balancer.
- The large commercial products do something different:
  - Cloudflare evaluates every poll in an edge Worker against cached state, using an encrypted cookie.
  - Queue-it serves per-Queue-ID status from its origin fleet, with server-directed intervals and per-ID WAF limits.
  - SeatGeek pushes the turn signal over WebSocket.
- No source found does the full combination (signed position token, static CDN counter, browser-side compare) at production scale and reports numbers.

### Cited Findings
- AWS: cached `/serving_num` (TTL 1–5 s, key `event_id`), 3 s client poll, browser compare. — [template](https://raw.githubusercontent.com/aws-solutions/virtual-waiting-room-on-aws/main/deployment/virtual-waiting-room-on-aws.json), [ServingPosition.vue](https://raw.githubusercontent.com/aws-solutions/virtual-waiting-room-on-aws/main/source/sample-waiting-room-site/src/components/ServingPosition.vue)
- Shopify: signed timestamp cookie plus per-load-balancer threshold. — [Part II](https://shopify.engineering/surviving-flashes-of-high-write-traffic-using-scriptable-load-balancers-part-ii)
- Fastly: signed JWS position cookie plus Redis cursor, compared at the edge. — [tutorial](https://www.fastly.com/documentation/solutions/tutorials/compute/stateful-waiting-room/)
- Queue-it: per-Queue-ID status API on origin servers, with the next-call time set by the server; CDN serves static assets only. — [white paper](https://queue-it.com/media/vm3ol1li/queue-it-high-availability-white-paper.pdf)
- Cloudflare: Worker per request, cookie rewritten each response, ~20 s refresh. — [docs](https://developers.cloudflare.com/waiting-room/how-to/mobile-traffic/)

### Inferences
- Adopt the pattern with these changes:
  1. Treat the browser compare as a hint only. Use an uncached, idempotent, single-use, rate-limited admit endpoint that re-checks on the server.
  2. Put `poll_after_ms` and drop state in the counter object, and use distance-scaled, jittered polling.
  3. Advance the counter smoothly, not in large batches.
  4. Use a whitelist-only cache key with request collapsing, and optionally Origin Shield.
  5. Budget about $180/hour of CDN requests at peak (list price) and size the admit endpoint for the admission rate plus abuse.
- The commercial vendors spend more per poll (edge compute or origin) to buy per-user wait estimates, rate policing and hidden positions. If we need those, the fallback is edge compute with a cached counter (Cloudflare/Fastly style), not app servers.

### Gaps
- No production numbers validate a pure static-CDN counter at 50k req/s. That is something to measure in our own load test.
