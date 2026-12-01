# Ticketing at scale: Ticketmaster, SeatGeek

Prior-art research for the flash-sale & dynamic queueing engine. Researched 2026-11-27.
Citations like [n] map to the Sources list at the bottom. Anything marked "(inference)" is my reasoning, not a sourced fact.

## TL;DR

- **The Eras Tour presale (15 Nov 2022) failed from overload around the queue, not from overselling.** Ticketmaster reported 3.5 billion system requests, 4x its previous peak, and said about 15% of interactions had problems. It slowed queues, pushed some sales back and then cancelled the general public on-sale [1][3].
- **Gating who may enter did not stop people knocking.** About 1.5M codes went to 3.5M registrants, but Live Nation's largest shareholder said roughly 14M people (bots included) reached the site [1][4]. Attackers also hit the code-validation servers, which had never happened in 400 earlier Verified Fan sales [2]. Validating codes was a hot path that could fail on its own, and some fans lost tickets already in their carts because of code-validation errors [1].
- **Ticketmaster's emergency lever was "slow down or pause the sale"** [2][8]. After the incident it admitted it could have staggered the sale over a longer period [3]. A later big tour (Beyoncé, 2023) used staggered sales with no initial public on-sale [3].
- **SeatGeek built its own waiting room in-house** (internally "Room" or "Vroom") because a vendor's product lacked configuration and custom metrics. Its design is a stateless edge (Fastly CDN) in front of a small stateful backend (API Gateway, Lambda, DynamoDB). Visitor tokens are exchanged for access tokens, and admission runs through a leaky bucket per "protected zone" [10][11][12].
- **SeatGeek orders its queue strictly first-in, first-out (FIFO)** by arrival timestamp. It considered random selection and rejected it [11]. Queue-it, a waiting-room vendor used across ticketing, does exactly our model: it randomises everyone who arrived before the start, then runs FIFO after [13]. Ticketmaster's public statements on how it orders the queue contradict each other [7][9].
- **Engineering lessons that transfer:** autoscaling is too slow for one-second spikes, so a queue meters inflow [11][12]. Run the protection layer in a separate stack from what it protects [11]. Cache 429 responses at the edge as a circuit breaker [11]. Treat "on-sale mode" as its own operational mode with its own SLOs and alerting [11][12].

## Ticketmaster: Taylor Swift Eras Tour presale, November 2022

### What happened (timeline)
- **1–9 Nov 2022:** fans registered for the "TaylorSwiftTix Presale powered by Verified Fan". Ticketmaster said more than 3.5M registered, its largest registration ever [1][3].
- **Codes:** about 1.5M registrants received codes for the on-sale across 52 dates (47 sold by Ticketmaster). The other ~2M were put on a waitlist. Ticketmaster planned around its history that about 40% of invitees buy, averaging 3 tickets each [1].
- **15 Nov (presale day):** the site crashed within about an hour [3]. Ticketmaster reported 3.5B total system requests, 4x its previous peak, and blamed bot attacks plus fans *without* codes hitting the site [1]. It estimated about 15% of interactions across the site had issues. Passcode-validation errors made some fans lose tickets already in their carts [1]. To keep the system stable it slowed the queues and pushed some sales back [1]. More than 2M tickets still sold that day, which it called a single-day record for an artist [1].
- **16 Nov:** Greg Maffei (CEO of Liberty Media, Live Nation's largest shareholder) said the site had been prepared for about 1.5M verified fans, but about 14M people showed up, including bots that should not have been able to get in [4]. The Capital One cardholder presale was moved to this day [3].
- **17 Nov:** Ticketmaster cancelled the 18 Nov general on-sale, citing very high demand on its systems and not enough inventory left [3].
- **Dec 2022:** about 170k remaining seats were offered later through a second purchase opportunity, capped at 2 tickets per fan [3].

### What Ticketmaster and Live Nation said publicly
- **Press release (Nov 2022):** blamed bots and fans without codes for the traffic. Claimed every ticket in the Verified Fan on-sale went to a verified fan. Claimed under 5% of tickets were sold or listed on resale sites, against a typical 20–30% for sales without Verified Fan. Apologised to Swift and fans [1].
- **Senate Judiciary hearing (24 Jan 2023), Joe Berchtold, President/CFO of Live Nation Entertainment.** Per the oral statement in the hearing record [2]:
  - Ticketmaster expected bots and had planned for them.
  - Bot traffic was three times anything it had seen before.
  - For the first time in 400 Verified Fan on-sales, attackers targeted the Verified Fan *password/access-code servers*.
  - The bots did not get in or obtain tickets, but "the attack required us to slow down and even pause our sales" [2].
  - He said there were several things the company could have done better. Wikipedia summarises this as an admission that sales could have been staggered over a longer period [3]. That word does not appear in the oral opening statement in the record [2]. I could not fetch the written testimony PDF.
  - In Q&A he described bot defence as an "arms race" and said Ticketmaster had invested over $1B over the past decade, including in bot defence. He estimated bots take 20–30% of concert tickets. He said bots are hard to identify until a transaction completes [2].
  - Senators were sceptical. They noted Ticketmaster had reported only one bot case to the FTC, said the company underestimated demand, and asked why suspicious buyers were not flagged during checkout rather than after it [2].
  - A promoter witness argued that "pick-a-seat" selling, rather than "best available", made each checkout slower [2]. *(Inference: letting buyers browse a seat map costs time per admitted user, which lowers how many users per minute the system can safely admit.)*
- **What changed afterwards (as sourced):**
  - The 2023 Beyoncé tour kept Verified Fan but used staggered sales and had no initial public on-sale [3].
  - A Feb 2023 blog post says Ticketmaster may slow or pause an on-sale during a cyber attack to watch traffic and reject suspicious activity. It also says an engineering team monitors attacks in real time and new defences were built [8].
  - The later regulatory fallout includes a DOJ antitrust suit (May 2024) and a 2026 jury verdict finding Live Nation liable for monopolisation [3]. None of it is technical.
  - Ticketmaster has **not** published an engineering postmortem. My searches turned up no architecture posts on a Ticketmaster engineering blog.

### How Ticketmaster's queueing works (public, consumer-facing descriptions)
- **Verified Fan:** fans register in advance and verification is tied to the account and checked at login. Selected fans get a unique code that is needed to buy. Only verified buyers could enter the queue [1]. Ticketmaster claims this filters out bots [1][8].
- **Smart Queue (virtual waiting room):**
  - Fans sign in and join a waiting room before the sale. When the sale starts they are given a place in line, and then let into the sale at a paced rate meant to cut checkout errors [6].
  - Only "a few hundred" people shop at once (fewer for small venues) [5].
  - When your turn comes, your spot is held for 10 minutes so you can start shopping [5][7].
  - Joining even one minute after the start puts you at the back of the line [5].
  - The waiting room opens about 15–30 minutes early [5][7].
- **Client rules:**
  - Use one tab per show in one browser.
  - Don't manually refresh. Manual refreshes can get you flagged as a bot and removed.
  - Your position survives errors and sign-out/sign-in [5][7].
  - Presale codes are entered *after* reaching the front of the queue [5].
- **Ordering is ambiguous:**
  - Ticketmaster's Australian guide says the time you join the waiting room doesn't decide your place [7].
  - In May 2026 Ticketmaster's global president said queue positions are *not* random, because real-time security checks must block bad actors. He did not explain how positions are set [9].
  - *(Inference: arrival before the start probably doesn't matter, and a bot/risk score likely affects position. Not confirmed.)*

### Failure modes (engineering reading, from the sources)
1. **Load came from outside the allow-list.** Gating by code cut how many people could *buy*, but not how many could *send requests*. About 14M arrived for about 1.5M slots [4]. Uninvited traffic still consumed capacity [1].
2. **Code validation was an attackable dependency on the hot path.** Attackers went after the code servers [2]. Validation errors made fans lose items already in their carts [1]. *(Inference: a failure in an auxiliary check undid admission and hold state that should have stayed put.)*
3. **The only safety valve was coarse.** Slowing or pausing the whole sale protected the system but made the experience worse for everyone [1][2].
4. **Demand was badly underestimated.** Ticketmaster planned around about a 40% show-up rate [1]. Senators said the company underestimated demand [2].

## SeatGeek: an in-house virtual waiting room

### Why they built it
- The third-party waiting room they used had limited configuration, needed manual limits on concurrent events, and couldn't record custom metrics such as how long people waited before leaving [10].
- Autoscaling often cannot react fast enough. On-sale peaks can be 2–4 orders of magnitude above baseline [11][12].
- The business wanted fair first-come, first-served ordering. It also wanted seats from abandoned or failed purchases to go back on sale [11].

### Architecture
- **Protected zone:** a guarded path, typically the ticket-selection and purchase pages. More than 2,000 zones run in production, created automatically when an event is set up [11][12].
- **Zone states:**
  - *Blockade*: before the sale, all traffic is held on a holding page.
  - *Throttle*: the queue drains at a configured exit rate.
  - *Done*: the sale is over.
  - Example automation: blockade at 10:30 for an 11:00 sale, then switch to throttle [11].
  - The AWS post calls the first two "Waiting Room mode" and "Queueing mode" [10].
- **Edge (Fastly CDN):** the entry point for all web and app traffic. Zone state is cached in Fastly's edge dictionary (key-value store), so blockade routing and access-token validation need no backend call [11][12].
  - A pure CDN has no shared state and so can't guarantee order. That is why ordering lives in the backend: a hybrid design [11].
  - The AWS post's version calls this piece the "Gatekeeper" and notes that CloudFront with Lambda@Edge could do the same job [10].
- **Backend:** API Gateway (WebSocket and HTTP), Lambda (written in Go), DynamoDB plus DynamoDB Streams, Datadog, and Amazon Timestream for long-term metrics [11]. S3 holds audit data [10].
- **Token flow:**
  1. The browser opens a WebSocket and receives a **visitor token**, timestamped at registration. Sorting by that timestamp gives the queue order [11].
  2. A periodic **exchanger** function turns visitor tokens into **access tokens** and writes them to DynamoDB [11].
  3. A DynamoDB Stream triggers a function that pushes the access token to the waiting client over its WebSocket. The client never polls [11].
  4. The edge validates the access token on each request to the protected zone [11].
- **Admission control:** each zone has a **leaky bucket** (a limiter that lets requests out at a fixed rate). If the bucket is full the user is queued; if not, an access token is issued immediately [11].
  - Operators can raise the exit rate, pause the queue, or broadcast messages such as "sold out" [11].
  - The rate was set by hand at the time (300 people/minute was given as an example). Making it adjust to system load was a goal [12].
- **The 429 trick:** when a bucket is full, the Lambda returns HTTP 429 (Too Many Requests) and Fastly caches that response for a while. This acts as a circuit breaker that shields the backend [11].
- **Token Service, as the AWS post describes it:** before a sale, the number of access tokens is set equal to the number of available tickets. Tokens expire when the user buys or leaves [10].
  - DynamoDB tables: zone metadata; a counter of tokens issued per minute per zone; user connection (visitor token to WebSocket connection id); and queue (visitor token to access token) [10].
- **Isolation:** the waiting room runs on Lambda, in a stack separate from the product platform (Nomad). The protector should not fail together with the thing it protects [11].

### Storage choices and consistency
- They chose DynamoDB over MySQL mainly because it makes streaming changes easy. The data is short-lived: the tables are effectively empty outside on-sales [11].
- **Hot partitions:**
  - Default per-partition limits (3,000 reads/s, 1,000 writes/s) caused throttling [11].
  - Spreading each key across 10 shards raised this about 10x. The cost is that queries and scans must fan out across all shards [11].
- **Edge sync uses the transactional outbox pattern:** a change is written once to DynamoDB, streamed out, and applied to the Fastly dictionary by a Lambda that retries until it succeeds. This avoids writing to two stores at once in exchange for some propagation delay [11].
  - The podcast mentions about 30 s for the Fastly store to replicate. It also gives a figure of about 2 min tied to DynamoDB, without clear context [12].

### Bot defence, holds, operations
- **Bot defence:** a combination of request fingerprinting, Fastly bot signals and ML fraud detection, rather than relying on one signal. Per-buyer ticket limits are agreed with enterprise clients [12]. Whether opening many tabs counts as abuse was left as an open question [11].
- **Holds:** a reserved seat is held for a limited time. If payment fails or the buyer abandons, it goes back on sale [12].
- **Load testing:** they built their own tool on AWS Batch after judging a commercial one too expensive. It drives 1,000 real browsers weekly against staging [11].
- **Operations:** they want SLOs, alerting and telemetry scoped to on-sale windows. An error during an on-sale matters far more than the same error at other times [11][12].

## Other: Queue-it (waiting-room vendor used across ticketing)
- **Pre-queue:** people who arrive before a scheduled sale wait on a countdown page. At zero they are **randomised, raffle-style** into the queue. Anyone arriving after that joins the back in FIFO order [13].
- **Why randomise:** it gives every on-time arrival an equal chance and removes the advantage of bots and fast connections. The pre-queue also absorbs early traffic spikes [13].
- **Invite-only queues:**
  - In one high-profile concert on-sale, over 3.2M bot or uninvited requests were blocked. Only about 138k of 3.3M (4%) came from trusted visitors.
  - One scalper opened a presale link 31,325 times and got one queue spot [13].
- **Outflow:** the seller sets the rate. One festival seller started steady and raised it gradually while scaling up its infrastructure [13].
- It is a vendor marketing page, so treat its claims as self-reported.

## Lessons (engineering terms)
1. **Shed load before identifying people, at the cheapest layer.** Ticketmaster's allow-list decided who could *buy*, but uninvited and bot traffic still reached systems that cost capacity [1][4]. SeatGeek answers blocked or overflow traffic at the edge from cached state, with no backend call [11].
2. **Every check on the admission path is a target and a single point of failure.** The code-validation servers were attacked [2], and their errors caused fans to lose items from their carts [1]. *(Inference: validate eligibility once, before or at admission, then carry the result in a signed token. Never re-validate in a way that can revoke a hold.)*
3. **Autoscaling is not a spike strategy.** Meter inflow with a queue and a fixed exit rate [11][12]. Admission rate is the main control knob. Ticketmaster had to throttle in an emergency [1][2], while SeatGeek throttles by design [11].
4. **Keep the protector isolated from what it protects,** in a separate stack or platform [11].
5. **Partition hot keys.** A single event or zone key will hit per-partition limits, so shard it and accept that reads fan out [11].
6. **Write state once and propagate it asynchronously** (outbox pattern) instead of writing to the database and the CDN separately [11].
7. **Stagger big demand** across time windows or regions rather than opening one huge sale [3].
8. **Make on-sale a first-class mode,** with its own SLOs, paging and fraud rules [11][12].

## Numbers worth knowing
| Number | What | Source |
|---|---|---|
| 3.5B | total system requests on the Eras presale, 4x the previous peak | [1] |
| 3.5M / 1.5M / 2M | registered / sent codes / waitlisted | [1] |
| ~14M | people (incl. bots) who reached the site, per Maffei | [4] |
| ~15% | site interactions with issues | [1] |
| ~40%, 3 | historical invitee show-up rate; average tickets per buyer | [1] |
| >2M | tickets sold on 15 Nov 2022 | [1] |
| 3x | bot traffic vs any prior on-sale; first such attack in 400 VF sales | [2] |
| <5% vs 20–30% | tickets reaching resale with vs without Verified Fan | [1][8] |
| "a few hundred" | concurrent shoppers admitted by Smart Queue | [5] |
| 10 min | hold on your turn once you reach the front | [5][7] |
| 2–4 orders of magnitude | on-sale peak vs baseline traffic (SeatGeek) | [12] |
| >2,000 | SeatGeek protected zones in production | [11][12] |
| 3,000 r/s, 1,000 w/s | DynamoDB per-partition limits that throttled; 10 shards to ~10x | [11] |
| 300/min | example manual exit rate | [12] |
| ~30 s | Fastly edge store replication time | [12] |
| 1,000 | real browsers per weekly load test | [11] |
| 3.3M / 138k (4%) | requests vs trusted visitors in one invite-only on-sale | [13] |

## Implications for our design
**Admission**
- *Copy:*
  - Use a SeatGeek-style split. A stateless edge holds a cached drop state (`blockade` / `throttle` / `done`) and validates signed access tokens with no backend call. A small stateful core owns ordering and token exchange [11].
  - Have the core return 429 with a cache TTL so the edge absorbs overflow [11].
  - Use a per-drop leaky bucket with an operator-controlled exit rate and pause button [11].
- *Copy:* push the "your turn" event to the client (SeatGeek uses WebSocket) instead of having clients poll [11]. *(Inference: with ~500k waiting clients, polling alone would be a large share of our 50k req/s budget, so either push, or poll with long server-dictated intervals.)*
- *Avoid:* a single global "pause the sale" as the only safety valve [1][2]. We want throttling per drop, adjustable live.
- *Open:*
  - Should the exit rate adapt automatically to downstream latency? SeatGeek wanted this but set it manually [12].
  - How do we size the rate? *(Inference: from per-user checkout time and how many concurrent shoppers the inventory service can handle, like Ticketmaster's "a few hundred".)*

**Inventory holds**
- *Copy:*
  - Holds with a time limit that return stock to the pool on abandonment or payment failure [12].
  - A grace window for the admitted user, like Ticketmaster's 10-minute hold on your turn [5].
- *Consider:* SeatGeek issues a number of access tokens equal to the tickets available [10]. *(Inference: for fungible stock, issuing roughly stock × (1 / expected conversion) tokens tells losers early, and reissues as holds expire. Never overselling must still be enforced in the inventory store, not by the token count.)*
- *Avoid:*
  - Any secondary check (code or eligibility validation) that can fail *after* a hold and silently drop it [1].
  - Make holds independent of side services. *(Inference)*

**Bot defence**
- *Copy:*
  - Pre-registration or invite lists for high-risk drops, so admission gates on an allow-list (Verified Fan [1], Queue-it invite-only [13]).
  - Layered signals rather than one: fingerprinting, CDN bot scores, behaviour [12].
  - One queue slot per identity regardless of how many tabs or requests it opens [13].
- *Avoid:* putting code or eligibility validation on a separate service that becomes the attack target [2]. Check eligibility once when the queue token is issued, then sign it into the token. *(Inference)*
- *Open:*
  - Do merchants on our B2B platform want a "registration window" feature?
  - How do we treat multiple tabs or devices for one user? SeatGeek left this open [11]; Ticketmaster errors on extra tabs [5].

**Fairness**
- Our rule (randomise everyone who arrived before the start, then FIFO) matches Queue-it's model exactly [13]. SeatGeek chose pure FIFO by registration timestamp [11]. Ticketmaster's own statements contradict each other [7][9].
  - *Copy:* publish the rule plainly to buyers. Ticketmaster's ambiguity became a trust problem [9].
- *Open:*
  - Should bot or risk scores affect position (Ticketmaster seems to do this [9]), or only gate entry?
  - Making the randomisation auditable, e.g. a seeded shuffle with the seed logged. *(Inference)*

**Tell losers fast**
- *Copy:* in-queue broadcast of "sold out" or inventory updates [6][11].
- *Inference:* once committed holds plus admitted users cover all the stock, push "sold out / waitlist" to everyone behind a computed cutoff position, rather than letting them wait. Keep a waitlist for released holds, as Ticketmaster did with its waitlist of 2M [1].

**Operations**
- *Copy:*
  - A separate deployment for the queue layer [11].
  - Hot-key sharding for per-drop counters [11].
  - Outbox-style propagation from the core store to the edge config [11].
  - On-sale-scoped SLOs and alerting [11][12].
  - Regular load tests that use real browsers [11].
- *Copy:* stagger huge drops (in waves or by cohort) [3].

## Sources
1. https://business.ticketmaster.com/press-release/taylor-swift-the-eras-tour-onsale-explained/ — Ticketmaster's official Nov 2022 explanation of the Eras on-sale (registrations, codes, 3.5B requests, 15% issues, apology).
2. https://www.govinfo.gov/content/pkg/CHRG-118shrg52250/html/CHRG-118shrg52250.htm — Official record of the 24 Jan 2023 Senate Judiciary hearing (S. Hrg. 118-31): Berchtold's testimony and Q&A.
3. https://en.wikipedia.org/wiki/2022_Ticketmaster_controversy — Timeline of the incident, the public on-sale cancellation, follow-ups (Beyoncé staggered sales, DOJ suit, 2026 verdict).
4. https://fortune.com/2022/11/18/taylor-swift-ticket-fiasco-bots-ticketmaster-greg-maffei/ — Maffei's 14M vs 1.5M remarks.
5. https://blog.ticketmaster.com/how-ticketmaster-queue-works/ — Ticketmaster consumer guide to its queue (few hundred shoppers, 10-minute hold, tab and refresh rules).
6. https://business.ticketmaster.com/smart-queue/ — Ticketmaster B2B page for Smart Queue (paced entry, in-queue messaging; no architecture).
7. https://discover.ticketmaster.com.au/guide-to/ticketmasters-guide-to-smart-queue-15286 — Ticketmaster AU guide: join time doesn't decide your place; 10-minute hold.
8. https://blog.ticketmaster.com/ticket-scalpers/ — Ticketmaster blog post (Feb 2023) on bot defences; may slow or pause on-sales during attacks.
9. https://www.digitalmusicnews.com/2026/05/15/ticketmaster-queue-positions-controversy/ — May 2026 report: Ticketmaster president says queue positions are not random.
10. https://noise.getoto.net/2021/07/29/build-a-virtual-waiting-room-with-amazon-dynamodb-and-aws-lambda-at-seatgeek/ — Mirror of the AWS Architecture Blog post on SeatGeek's waiting room (Gatekeeper, Bouncer, Token Service, DynamoDB tables). The original at https://aws.amazon.com/blogs/architecture/build-a-virtual-waiting-room-with-amazon-dynamodb-and-aws-lambda-at-seatgeek/ returned only navigation when fetched.
11. https://www.infoq.com/presentations/ticketing-system-virtual-waiting-room/ — InfoQ/QCon talk by SeatGeek engineers (Parra, Pellegrino): full architecture, tokens, sharding, outbox, lessons.
12. https://www.infoq.com/podcasts/handling-high-demand-ticket-on-sales-parra-pellegrino — InfoQ podcast with the same engineers: edge sync, exit rate, bot signals, on-sale operations.
13. https://queue-it.com/blog/online-ticket-queue/ — Queue-it (vendor) explainer: pre-queue randomisation then FIFO, invite-only queues, bot numbers.

**Could not fetch:** Berchtold's written testimony PDF at judiciary.senate.gov (HTTP 403, both the /imo/media and /download URLs). Ticketmaster AU "What is Verified Fan?" page (404). No Ticketmaster engineering-blog architecture posts were found by search.
