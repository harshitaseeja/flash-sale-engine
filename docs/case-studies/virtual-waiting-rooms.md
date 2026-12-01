# Virtual waiting rooms: Queue-it, Cloudflare, AWS

> Prior-art note for the **Admission** context and milestone **M3** (see `docs/00-problem-framing.md`).
> Facts come from the sources listed at the bottom, cited as [n]. Anything marked *(inference)* is our own reasoning, not a source claim.

## TL;DR

- All three systems reduce queueing to **two numbers**: where you are in line, and how far the line has been served. AWS makes this explicit as a Redis *queue counter* and *serving counter* [9][11][12]. Cloudflare groups arrivals into one-minute *buckets* and admits the oldest buckets first [1].
- Admission is proven with a **signed, short-lived credential** that the protected site checks without calling back to the queue. Queue-it uses an HMAC-SHA256-signed URL token and then a signed cookie [21]. AWS uses RS256 JWTs [10][12]. Cloudflare uses an encrypted cookie [1].
- The **outflow rate is the main control**. Queue-it argues for *rate-based* release (N new visitors per minute, sized with Little's Law) over *one-in-one-out* release, which needs exit signals [18]. Cloudflare enforces both a rate limit and a concurrency limit [3][6]. AWS ships one sample of each strategy [10][13].
- **Fairness model is the same everywhere:** hold early arrivals in a *pre-queue*, shuffle them randomly at start time, then FIFO for later arrivals [7][16][17]. This matches our D4 position.
- **The limits are approximate, not strict.** Cloudflare's distributed design can overshoot the configured limits and can also start queueing early [1][2]. A waiting room cannot be the no-oversell guarantee. That guarantee stays in Inventory *(inference)*.
- **None of these systems knows about inventory.** They meter traffic toward an origin. "Sold out" and "tell losers fast" are left to the protected site or to manual event changes [7][16] *(inference: no source describes inventory-aware admission)*.
- **Bot handling sits at the queue entrance:** proof-of-work or CAPTCHA before getting a spot [19], Turnstile with an *infinite queue* fail action [6], and invite-only or one-ID-per-user enqueue tokens [22]. Client-side-only integration is described as skippable [15].
- The AWS solution is **discontinued**. Its repo has been archived read-only since Nov 2025 [8][14]. Its open-source code is still the clearest reference implementation we found.

## Queue-it: how it works

**Integration and data flow.** A *connector* runs in your stack. Options are server SDKs ("KnownUser"), CDN or edge workers, or client-side JavaScript. On each request to a protected path, the connector checks for a valid Queue-it token or cookie. If neither is present, it sends an HTTP 302 redirect to Queue-it's domain [15]. Queue-it is not a reverse proxy, so it never sees your traffic after admission [15]. The Queue-it side decides whether queueing applies, based on traffic against your threshold, access rules, and room state. Either way, it redirects the visitor back with a signed token [15]. The JavaScript connector is the easiest to integrate but tech-savvy users can bypass it. Proxy, CDN, and server connectors give an unskippable queue [15].

**Token format and validation** (read from the Python connector source [21]):
- The returned `queueittoken` is a string of `key_value` pairs joined by `~`. The keys are event ID `e`, queue ID `q` (the visitor's unique queue identity), timestamp `ts`, cookie validity in minutes `cv`, cookie-extendable flag `ce`, redirect type `rt`, and hash `h`.
- The connector recomputes **HMAC-SHA256** over the token minus the hash, using the customer's secret key. It then checks that the event ID matches and that `ts` is not in the past. A failure sends the user to a Queue-it error URL [21]. The README describes the secret key as 72 characters [20].
- On success, the connector writes a per-event cookie. The cookie holds the queue ID, issue time, optional fixed validity, redirect type, and an HMAC over those fields. Later requests are admitted from the cookie alone, and validity can be extended on each request [21][20]. The connector also redirects to strip the token from the URL so it is not shared [20].
- **Failure mode:** the README example logs connector exceptions and **lets the user through** (fail-open), treating them as configuration errors [20].

**Pre-queue and fairness.** Before a scheduled sale, visitors wait on a countdown page with **no queue position** [17]. At start time, everyone in the pre-queue gets a random position, "like a raffle". Later arrivals join behind them in arrival order [16][17]. Queue-it's argument is that plain FIFO rewards whoever opened a tab earliest or has the fastest connection, which favours bots [17]. Queue-it does not describe its randomisation algorithm or how it can be audited [17]. A threshold-activated *safety-net* queue runs FIFO from the start [16].

**Outflow.** The operator sets outflow in visitors per minute, adjustable live through the platform or API. Queue-it recommends a load test to pick the rate [16]. Their rate-based-queuing post argues for a fixed rate of *new* visitors per interval over one-in-one-out. One-in-one-out counts idle sessions as occupying capacity and requires the queue to learn when users leave [18]. They size the rate with **Little's Law**, `L = λW`, where L is concurrent sessions, λ is arrival rate, and W is session length, so `λ = L / W` [18]. Sessions can also be ended after key actions such as a purchase, to free capacity [16].

**Bots and abuse.** *Traffic Access Rules* can challenge, block, or bypass requests by IP, user agent, or reputation before the queue [16]. A **proof-of-work** challenge (PoW: the browser must solve a CPU puzzle before getting a spot) raises the cost of each extra queue position a bot grabs [19]. An *enqueue token* (Queue Token V1) gates entry for invite-only rooms. It has an AES-256-encrypted payload and a SHA-256 signature. Its fields include token ID `ti` for replay prevention, optional IP binding, and a user key `k` that **stops one user from getting multiple queue IDs** [22].

## Cloudflare Waiting Room: how it works

**Components and state** [1]. A Worker in the nearest data centre handles each request and decides whether to admit or queue it. Each Worker counts the users it let through or queued. The rest of the state path:
- A per-data-centre **Cache API** copy holds a recent snapshot of room state, so most requests never call a Durable Object. *Durable Object* means a single-threaded, strongly consistent object with in-memory state.
- One **data-centre Durable Object** per data centre aggregates its Workers' counts.
- One **global Durable Object** per waiting room stores every data centre's state and returns it to each data centre.
- Sync intervals are only described as periodic [1]. A later post says every data centre gets updates within a few seconds and that there is no central store on the request path [2].
- Workers KV and a central database were rejected. KV is eventually consistent and was expensive for write-heavy use. A central database would add a dependency on core data centres [1].

**Cookie.** Each user gets an encrypted cookie containing `bucketId`, `acceptedAt`, and `lastCheckInTime` [1]. `bucketId` is the first-request time rounded down to the minute [3]. The random-queueing post adds a `refreshIntervalSeconds` field [3]. A user without a valid cookie is treated as new and goes to the back of the queue [2]. App clients must send the cookie on every poll [3].

**Admission control.**
- There are two limits: **total active users** (concurrency) and **new users per minute** (influx rate). Each minute's free slots are the lower of `total − active` and `new-users-per-minute` [3][6].
- A user counts as active for the *session duration* after their last request [2].
- In FIFO mode, slots are reserved for the oldest buckets first [1][3]. Each data centre gets a share of slots based on its historical traffic, and that share is split across its Workers [1][3].
- Splitting slots per Worker made rooms start queueing **before** the limits were reached [2].
- A utilisation-based fix over-provisioned instead, and could overshoot the limit [2].
- The current design uses **data-centre counters**. Small Durable Objects hand out sequential ticket numbers, and a Worker admits a user only if its ticket is below the data centre's slot count. Leftover demand falls through to a shared "Anywhere" Durable Object [2].
- The original post states plainly that the limits are approximate, because of Workers created between syncs and propagation delay [1].

**Wait-time estimate.** FIFO: users ahead of your bucket ÷ average admitted per minute [1]. Random mode: per-minute admission probability `P = admittedPerMin / waiting`, and the minutes needed to reach probability p are `n = log(1−p) / log(1−P)`. The room shows 25th, 50th, and 75th percentile estimates rather than one number [3].

**Queueing methods** [5]:
- **FIFO** orders users by the cookie timestamp.
- **Random** keeps the same bucket structure but ignores it when picking. Switching modes keeps FIFO order for users still waiting [3][5].
- **Passthrough** sends all traffic straight to the origin.
- **Reject** blocks everyone and shows a static page.

**Anti-gaming in random mode.** The server enforces the minimum refresh interval through `lastCheckInTime`, so refreshing faster does not help. Each check-in interval also gets a small pseudo-random offset, so clients cannot time their polls just before slots open [3].

**Events and pre-queue.** A scheduled event can override limits, session duration, and queueing method [4][7]. A *pre-queue* never admits anyone. `shuffle_at_event_start` randomises pre-queued users at start time, and later arrivals queue behind them. This is usually paired with FIFO [7]. The origin can end a session with a `Cf-Waiting-Room-Command: revoke` response header [6].

**Failure modes** [1]:
- A Durable Object restart loses its in-memory state. It falls back to the Cache backup, or rebuilds from Worker reports if the cache was evicted.
- A single Durable Object can become a hot spot. Sharding per data centre avoids this.
- Data-centre traffic shares use data from two minutes earlier, because older data no longer changes.

## AWS Virtual Waiting Room on AWS: how it works

**Status.** The solution is discontinued, and AWS points users to Marketplace vendors or a DIY CloudFront Functions approach [14]. The repo is archived read-only [8]. The implementation-guide pages now return 404, so this section relies on the repo's docs and code [9][10][11][12][13].

**Components** [9]:
- CloudFront in front of a **public API**, with per-API caching.
- An IAM-authorised **private API** for operators and inlet strategies.
- ElastiCache **Redis** inside a VPC across two Availability Zones, holding the counters.
- DynamoDB tables for queue position plus entry time, serving-counter history, and tokens.
- An EventBridge bus for metrics and events.
- Lambda for all logic.
- An optional OpenID Connect adapter, so OIDC-aware services such as load balancers or Cognito can act as the gate [10].

**Data flow** [10][11][12]:
1. `POST /assign_queue_num` puts the request on **SQS** and immediately returns a request ID.
2. A Lambda consumes SQS in batches and **atomically `INCR`s the Redis queue counter by the batch size**. It assigns consecutive positions and writes `{request_id, queue_position, entry_time}` to DynamoDB [11].
3. The client polls `GET /queue_num`, which returns 202 until its position is assigned, and `GET /serving_num` [10].
4. `POST /generate_token` returns 202 while `queue_position > serving_counter`. Once served, it issues access, refresh, and ID JWTs signed **RS256**. The claims are `aud` = event ID, `sub` = request ID, `queue_position`, `iat`, `nbf`, and `exp` [10][12].
5. Issuance is **idempotent**. A second call returns the stored token from the tokens table [10][12].
6. The protected API verifies the token with the public key from `/public_key`, through a supplied API Gateway Lambda authorizer [9][10].

**Admission rate: inlet strategies** decide when to advance the serving counter [9][10]:
- **Periodic:** a CloudWatch rule fires every minute and adds a fixed amount, only between configured start and end times. It can pause on a CloudWatch alarm.
- **MaxSize:** an SNS message reports exits and completed or abandoned request IDs. The strategy then advances the counter by `min(exited, MAX_SIZE − active_tokens)` [13].

**No-shows.** With *queue position expiry*, an unredeemed position stops being able to get a token after a configured number of seconds, and the endpoint returns 410. Optionally, the serving counter advances again to recover the lost slots [9][10].

**Fairness.** Strict FIFO by SQS-processing order. The docs and code describe no pre-queue or randomisation *(inference: none found in the files read)*. Positions are keyed by request ID, and we saw no user identity in `assign_queue_num` [11]. One client could likely hold several positions *(inference)*.

## Common patterns across them

| Concern | Queue-it | Cloudflare | AWS VWR |
|---|---|---|---|
| Position state | Queue ID per visitor [21] | Minute bucket in cookie [1][3] | Redis `INCR` counter, DynamoDB record [11] |
| Admission state | Outflow rate [16] | Per-minute slots, ticket counters [2] | Serving counter [9] |
| Rate control | Visitors/min, rate-based [16][18] | New users/min + total active [6] | Periodic (+N/min) or MaxSize [10][13] |
| Pre-start fairness | Pre-queue → random → FIFO [17] | Pre-queue + shuffle → FIFO [7] | None found |
| Admission proof | HMAC-SHA256 token → signed cookie [21] | Encrypted cookie [1] | RS256 JWT, public key [10][12] |
| Gate location | Your connector (server/edge/JS) [15] | Cloudflare edge Worker [1] | API Gateway authorizer [9] |
| Strict limits? | Not stated | No, approximate [1] | Not stated |
| Bot controls | Rules, CAPTCHA, PoW, enqueue tokens [16][19][22] | Turnstile, infinite-queue action [6] | Not found in files read |

## Numbers worth knowing

- Cloudflare: queued users usually refresh every **20 s** [2]. The JSON example shows `refreshIntervalSeconds: 20` [3].
- Cloudflare: state reaches every data centre within **a few seconds** [2]. Buckets are **1 minute** wide [1].
- Cloudflare: data-centre traffic shares use traffic from **2 minutes** earlier [1]. A later post uses the **prior minute** [2].
- Cloudflare: per-Worker slot division started queueing about **20–30%** before the configured limits [2].
- Cloudflare: counter Durable Object calls take **under 10 ms** locally and about **60–70 ms** for distant calls [2].
- Cloudflare: both limits must be greater than **200**, and new users per minute must be at most total active users [6]. Session duration is **1–30 min**, default **5** [6]. Total active users should be about **75%** of origin capacity [6].
- Cloudflare: the pre-queue must start **≥5 min** before the event. Each room allows up to **5** events [7].
- Cloudflare: worked random-mode example: P = 0.1, median wait ≈ **6 min 35 s** [3].
- Queue-it: Little's Law example: 1,000 concurrent ÷ 5-minute sessions = **200 visitors/min** [18].
- Queue-it: in a 30-min simulation, rate-based release admitted **6,200** vs **4,856** for one-in-one-out [18].
- Queue-it: PoW: about **11%** of visitors failed it at an Oct 2019 concert onsale. It blocked **39%** of users at a Jan 2020 airline sale [19]. These are vendor figures.
- Queue-it: claims **90M+** visitors per day through its rooms [17]. This is marketing.
- AWS: the Periodic inlet and the expiry sweeper both run **every minute** [9][10].

## Implications for our design

**Copy:**
1. **Two-counter model in Redis**, per drop *(inference)*.
   - Join: `INCR queue_ctr` for the position.
   - Admit: advance `serving_ctr` at a controlled rate.
   - Status: compare the two numbers, at O(1) state per drop.
   - This fits the M2 Redis stack and keeps the status poll away from the inventory DB, which is NFR "never touch inventory DB" [9][11].
2. **Pre-queue plus shuffle at T0, then FIFO** [7][17]. Joins before T0 get no position. At T0, assign positions from a random permutation, then continue with `INCR`. Seed and log the permutation so the draw can be audited, a gap no vendor addresses [17] *(inference)*.
3. **Rate-based outflow sized from checkout capacity** with `λ = L / W` [18], plus Cloudflare's concurrency cap as a safety rail [6].
4. **Stateless signed admission token** checked by the Reserve API [10][21].
   - Claims: `drop_id`, `user_id`, `position`, `exp`.
   - Use HMAC while we are the only verifier.
   - Switch to RS256/JWKS if merchants verify tokens themselves.
5. **Idempotent token issuance** keyed by user and drop [12].
6. **Position expiry with slot recycling** for no-shows [9].
7. **Buffer the join burst** (SQS-style queue plus batched `INCR`) [11].
8. **Server-enforced, jittered poll interval** [3]. At 500k waiting users, a 20 s interval means about 25k polls per second. That is half our 50k req/s budget, so the poll path must be cache-cheap *(inference arithmetic)*.
9. **Enforce at the server, never client-only** [15]. Put PoW or CAPTCHA at join [19], and allow **one position per user identity** [22].

**Do not copy:**
- **Treating admission limits as exact.** Cloudflare's are approximate by design [1]. Zero oversell must come from Inventory (M2). Admission only shapes load.
- **Fail-open on gate errors** [20]. For a limited drop, a broken gate in front of Reserve should probably fail closed or shed load with a "you're queued" response *(inference; needs an ADR)*.
- **Concurrency-only (one-in-one-out) release** that depends on exit signals [13][18]. Hold-TTL expiry already gives us exits, but rate-based release is simpler to reason about.
- **Request-ID-only identity** (AWS) [11]. This breaks per-user limits.

**Open questions for Admission / M3:**
- **Inventory-aware admission.** Stop advancing `serving_ctr` once `admitted_unredeemed + reserved ≥ stock`. Tell everyone with `position > stock × k` they have lost immediately. What k? None of the sources cover this.
- **Token TTL vs hold TTL.** Which expires first, and does an expired admission free a serving slot?
- **Fixed or adaptive outflow.** Use a fixed per-drop rate from merchant config, or adapt it to Reserve p99 and hold count?
- **Poll transport.** Polling or SSE for 500k waiters? Cloudflare and AWS both poll [3][10].
- **Pre-queue identity.** Must users be logged in to join the pre-queue (needed for one position each)? How do we stop multi-account farming?
- **Multi-tenancy.** Per-drop counters are isolated, but a shared Redis or poll tier is a noisy-neighbour risk.

## Sources

1. https://blog.cloudflare.com/building-waiting-room-on-workers-and-durable-objects/: Cloudflare, original Waiting Room architecture (Workers, Cache, data-centre and global Durable Objects, cookie, wait-time formula).
2. https://blog.cloudflare.com/how-waiting-room-queues/: Cloudflare, how queueing decisions are made, with per-worker slots, utilisation curve, and data-centre counters.
3. https://blog.cloudflare.com/waiting-room-random-queueing-and-custom-web-mobile-apps/: Cloudflare, random queueing internals, probabilistic wait estimates, jittered refresh, JSON API.
4. https://blog.cloudflare.com/waiting-room-event-scheduling/: Cloudflare, event scheduling, pre-queue, shuffle at event start.
5. https://developers.cloudflare.com/waiting-room/reference/queueing-methods/: Cloudflare docs, FIFO, Random, Passthrough, Reject.
6. https://developers.cloudflare.com/waiting-room/reference/configuration-settings/: Cloudflare docs, limits, session duration, revoke header, Turnstile settings.
7. https://developers.cloudflare.com/waiting-room/additional-options/create-events/: Cloudflare docs, event and pre-queue constraints.
8. https://github.com/aws-solutions/virtual-waiting-room-on-aws: AWS solution repo README, with deprecation notice.
9. https://raw.githubusercontent.com/aws-solutions/virtual-waiting-room-on-aws/main/docs/software-architecture.md: AWS architecture doc covering components, counters, tables, and queue-position expiry.
10. https://raw.githubusercontent.com/aws-solutions/virtual-waiting-room-on-aws/main/docs/developer-guide.md: AWS API reference, JWT claims, inlet strategies.
11. https://raw.githubusercontent.com/aws-solutions/virtual-waiting-room-on-aws/main/source/core-api/lambda_functions/assign_queue_num.py: AWS code, SQS batch plus Redis `INCR` position assignment.
12. https://raw.githubusercontent.com/aws-solutions/virtual-waiting-room-on-aws/main/source/core-api/lambda_functions/generate_token_base.py: AWS code, serving-counter check, idempotent RS256 token issuance.
13. https://raw.githubusercontent.com/aws-solutions/virtual-waiting-room-on-aws/main/source/sample-inlet-strategies/max_size_inlet.py: AWS code, MaxSize inlet logic.
14. https://aws.amazon.com/solutions/implementations/virtual-waiting-room-on-aws/: AWS Solutions page showing the solution is no longer available.
15. https://queue-it.com/developers/how-queue-it-works: Queue-it developer overview of redirect flow, connectors, and skippable vs unskippable integration.
16. https://www.queue-it.com/how-does-queue-it-work/: Queue-it overview of pre-queue, randomisation, outflow, access rules, and sessions.
17. https://www.queue-it.com/blog/first-in-first-out-randomization: Queue-it on pre-queue randomisation followed by FIFO, and why.
18. https://queue-it.com/blog/rate-based-queuing/: Queue-it on rate-based vs one-in-one-out queuing and Little's Law sizing.
19. https://queue-it.com/blog/proof-of-work-block-bad-bots/: Queue-it proof-of-work challenge.
20. https://github.com/queueit/KnownUser.V3.Python: Queue-it Python connector README (integration flow, fail-open example, cookie settings).
21. https://raw.githubusercontent.com/queueit/KnownUser.V3.Python/master/SDK/queueit_knownuserv3/ (`queue_url_params.py`, `user_in_queue_service.py`, `queueit_helpers.py`, `user_in_queue_state_cookie_repository.py`): connector source for the token format, HMAC check, and cookie.
22. https://github.com/queueit/QueueToken.V1.JAVA: Queue-it enqueue token format (encrypted, signed, one queue ID per user key).

**Tried but not readable:** the AWS implementation guide pages (`architecture-overview`, `solution-components`, `design-considerations`, PDF) return 404 since the solution was discontinued. The AWS Compute Blog "Introducing AWS Virtual Waiting Room" and the AWS Architecture Blog SeatGeek post came back truncated, with no article body. The Wayback Machine was blocked for the fetch tool. A search snippet claimed an AWS throughput figure from the design-considerations page, but we could not read the page, so the figure is not used.
