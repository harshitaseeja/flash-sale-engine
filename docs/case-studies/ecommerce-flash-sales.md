# E-commerce flash sales: Shopify, Alibaba, Flipkart

Prior-art notes for the flash-sale and queueing engine. Every fact carries a citation such as [1], which maps to **Sources** at the bottom. Text marked "(inference)" is our own reasoning and was not stated in a source.

## TL;DR

- **The database row is the first thing that breaks.** All three companies hit the same problem: thousands of buyers decrementing one inventory row serialise on its row lock. Shopify's fix was to use many rows and `SKIP LOCKED` [5]. Alibaba changed MySQL itself so hot-row updates queue up or merge [10][11].
- **Shopify's waiting room took three versions to become fair.** v1 let shoppers retry at random, so some waited 40 minutes and missed a 40-minute sale [1]. v2 stamped each shopper's arrival time into a signed cookie and admitted the oldest first [2]. v3 moved the queue into the app tier, backed by Redis, with 1-second arrival bins and knowledge of stock levels [3][4].
- **Use queue state to tell losers early.** Shopify's v1 throttle didn't know about stock, so people queued for about 30 minutes for items that had sold out 20 minutes earlier [3]. In v3, a sellout tells the queue to back off and stop holding people [4]. Alibaba's reference design keeps a counter of accepted orders and blocks everyone once it reaches total stock [13].
- **Shopify moved reservations from Redis to MySQL.** Shopify used Redis `DECR`/`INCR` for reservations, but claiming stock meant updating MySQL and Redis in steps that couldn't be made atomic, and it could oversell [5]. Alibaba's reference design does the opposite and deducts stock in Redis with a Lua script [13]. This is exactly the trade-off our M2 has to make.
- **Filter traffic in layers.** Alibaba's reference design stacks four layers: browser/CDN for static pages, a cheap counter gate, an atomic Redis deduction, then an async queue that writes orders to the database [13].
- **Isolate merchants from each other.** One Shopify merchant's sale overloaded a shared database shard and took down the other stores on it [1]. That is why Shopify uses pods: groups of shops with their own isolated datastores [6].
- **Rehearse at full scale on production.** Shopify layers a flash-sale burst on top of baseline load [7][8]. Flipkart ran tests at 5x projected load [16]. Alibaba runs full-chain stress tests in production against shadow databases [14].

## Shopify: how it works

**Context.** Shopify is multi-tenant: any merchant can run a sale with little warning. In February 2016 a Kylie Cosmetics sale overloaded the shard hosting the store and took down the other stores on that shard [1]. The bottleneck was checkout writes, because every step of checkout rewrote the same MySQL record [1].

**Architecture: pods.** By 2015 Shopify could no longer buy a bigger database server, so it sharded [6]. A pod is a set of shops on their own fully isolated datastores [6]. App servers and job workers are shared, but each request or job talks to only one pod [6]. A load-balancer component called Sorting Hat matches each request to its pod and adds a header that the app uses to pick the datastore [6]. Each pod has an active data centre and a recovery data centre, and a tool called Pod Mover can move a pod to its recovery site in about a minute [6]. The pods post doesn't mention flash sales specifically [6]. Our inference: pods limit the damage one hot merchant can do to the rest.

**Traffic shaping v1: edge throttle (2016).** Shopify wrote the throttle in Lua running inside Nginx (OpenResty), so it ran at the load balancer without changing the Rails app [1]. It used a **leaky bucket**: a fixed number of requests is admitted per period (5 seconds here) and the rest are rejected [1]. A plain HTTP 429 was ruled out because shoppers would think the site had crashed [1]. Rejected shoppers were sent to a queue page that Nginx cached; JavaScript on the page polled `/checkout` (or a meta refresh did, without JS) [1]. Admitted shoppers got a signed cookie that let them skip the throttle for the rest of their session [1].
*Failure mode:* retries used random timeouts, which made admission a lottery. Some shoppers waited up to 40 minutes, the whole length of the sale [1].

**v2: fair, stateless edge queue.** The first checkout attempt's timestamp goes into a tamper-proof signed cookie [2]. Each load balancer computes a now-serving threshold on its own. Requests older than the threshold count as high priority and go on to the unchanged leaky bucket [2]. The threshold is adjusted by a feedback controller borrowed from PID control (after MATLAB simulation they kept only the proportional term). The error signal is the bucket's limit minus the requests actually passed to it [2]. A shared database was ruled out as a new point of failure, and replicating across data centres was too slow [2]. After release there were no reports of long or unfair queues [2].

**v3: business-aware queue in the app tier (2022 talk).** The edge throttle was hard to test and maintain, couldn't see business state such as inventory, and could throttle one shop unevenly across load balancers [3]. Logan Martel's Strange Loop talk describes moving the queue into the Rails monolith [3]. The slide deck [4] adds the following details. The deck is mostly slide fragments, so treat this as medium confidence:
- Each shopper gets a signed ticket holding their arrival time. Arrivals are grouped into **1-second bins**, so ordering is fair between bins and loose within one [4].
- The queue tracks `latest_bin` (the bin new arrivals join), the `client_bin` signed into each ticket, and `working_bin` (the newest bin allowed through). The admission window adapts in a TCP/PID-like way [4].
- The server tells each client when to poll next, so clients don't race each other with retries [4]. The queue logic runs as Lua in Redis, and multi-layer caching keeps most requests from reaching Redis [4].
- Cacheable inventory reads stop shoppers queueing for sold-out items, and a sellout acts as a backoff signal [4].
- A queue simulator and the Genghis load tester were used to drive a simulation-led migration [4].

**Inventory handling.** Shopify's post on scaling inventory reservations [5] is the most relevant source for us:
- Checkout holds stock for several minutes while payment runs. On payment success, a "claim" permanently deducts it from the inventory ledger, which is the source of truth [5].
- Reservations originally lived in Redis (`DECR` to reserve, `INCR` to release) while the ledger lived in MySQL. Claiming meant updating MySQL and cleaning up Redis, which couldn't be atomic, so depending on failure order it could oversell or leave stock stuck as reserved [5]. Shopify moved reservations into MySQL so reservations and the ledger share one ACID transaction (all-or-nothing) [5].
- **One row per sellable unit.** Reserving N units claims N rows. `SKIP LOCKED` lets each transaction skip rows another transaction has locked instead of waiting for them [5].
- **Bounded pool.** At most 1,000 available rows exist per item/location. A replenisher refills the pool from the ledger. The cap was chosen from peak flash-sale reservation rates [5]. When a hot item's pool runs dry, one transaction refills it inline under a lock so the refill doesn't stampede [5].
- **Lock tuning.**
  - A composite primary key cut locking from two row locks per reservation to one [5].
  - READ COMMITTED replaced the default REPEATABLE READ to avoid gap locks (locks on ranges between index entries), which had blocked refills and caused deadlocks [5].
  - Locks are always taken in the same order: units first, then reserved quantities [5].
- **Bottleneck found: connections, not CPU.** Throughput hit a ceiling while CPU stayed moderate. Tagging every SQL statement with its business process showed other checkout code holding connections too long [5].
- **Rollout.** Shadow-mode dual writes came first, then cutover with a kill switch, then pod by pod from low- to high-traffic merchants [5].

**Caching.** Shopify split the storefront renderer out of the monolith. It reads only from replicas and keeps a data cache, an in-process cache and a full-page cache [9]. A cache outage is treated as a miss [9]. Semian circuit breakers (which stop calls to a failing dependency) protect the datastores [9].

**Load testing.**
- Shopify runs five full-scale tests from April to October each year, with a flash-sale flow layered on top of baseline load. The traffic comes from the Genghis load tester, run from three GCP regions [7].
- Toxiproxy injects network faults, and Game Days rehearse failures [7].
- An older post names the tool Cronograma. Its flash-sale flow has many simulated users buying one product, and it has an abort switch, a mock payment gateway and some deliberate cache-busting [8].
- *Failures found:*
  - Checkout queues backed up in early tests [7].
  - A test hit limits that triggered an unplanned failover [7].
  - Signed-in checkout hit rate-limit paths that anonymous load never reached [7].

## Alibaba (Taobao/Tmall, Double 11): how it works

**History.** In 2012, load on the inventory database at 00:00 exceeded its capacity, which contributed to many oversells [10]. In 2013 Alibaba added two features to AliSQL, its MySQL fork: queuing and concurrency control. Each sits behind a switch, and the idea was to turn the disorderly fight for a row into an ordered queue [10]. A 2016 optimisation made inventory deduction 10x faster than the 2013 version [10].

**Hot-row techniques in the database** [11]:
- *no_wait*: a transaction that would wait for a lock is rolled back immediately, which is optimistic concurrency for hot rows.
- *Thread-pool caps and per-row queuing*: these cut lock-wakeup overhead, so throughput approaches 1 / (transaction time).
- *Shorter lock hold*: fewer statements and round trips inside the hot transaction, for example update-and-return in one statement (like `UPDATE … RETURNING`). Single-thread throughput approaches ~10,000 TPS.
- *Commit On Success / Target Affect Row hints*: the database commits or rolls back automatically based on the number of affected rows.
- *Group update*: concurrent updates to the same primary-key row are merged into one engine write. In the example, 10 decrements become `b = b - 10`. The whole group commits or rolls back together.

**PostgreSQL experiment** [12]. An Alibaba Cloud post benchmarked flash-sale patterns on Postgres:
- `SELECT … FOR UPDATE NOWAIT`: about 86k TPS.
- An advisory lock (`pg_try_advisory_xact_lock`, a lock on an arbitrary integer key rather than a row) guarding a single-row update: about 391k TPS.
- Real deductions on one product: about 6,112 per second.

The post warns that merging requests breaks ACID guarantees, because one failure fails the whole merged batch [12].

**Layered filtering with Redis/Tair** (Alibaba Cloud reference architecture [13]):
1. **Static layer.** Flash-sale item pages are hosted as static pages separate from normal item pages and cached in the browser and on the CDN, so only "place order" reaches the servers.
2. **Gate.** A read/write-splitting cache instance holds `count`, `start` (0/1) and `access` (accepted requests) for each item. Requests are rejected until `start = 1` and once `access` reaches `count`.
3. **Deduction.** Each item is a hash with `Total` and `Booked`. A Lua script loaded with `SCRIPT LOAD` and run with `EVALSHA` atomically checks `Booked + n <= Total`, then runs `HINCRBY`. It returns 0 if there isn't enough stock.
4. **Async orders.** Successful deductions are pushed onto a list with `LPUSH`, which counts as a successful order. A worker drains the list with `BRPOP` and writes orders to the database.
5. **Reconciliation.** After the event, a data-control module periodically recomputes state from the database and pushes it back into the caches.

**Traffic control.**
- Alibaba's Sentinel library has handled Double 11 for about ten years [15]. Features include QPS (queries-per-second) thresholds set from stress tests, warm-up ramps, a constant-rate queuing mode for smoothing bursts, hotspot detection, circuit breaking, and adaptive protection based on system load [15].
- Hot items are identified in advance from marketing plans and seller sign-ups, then isolated at the page, application and data layers [14].
- The example hotspot rule admits 100 requests per second for a hot product and queues the rest [14].
- RocketMQ shifts peak load by decoupling producers from consumers [14].
- Full-chain stress tests run in production using API mocks, shadow databases and data offsets [14].

## Flipkart (Big Billion Days): how it works

Primary engineering material was hard to get. The most relevant Flipkart Tech Blog post, "When Good Locks Go Bad", returned HTTP 403 and **was not read**. Its contents aren't used here.

- **2015 memoir by a Flipkart engineer** [16]:
  - Preparation started about four months ahead, with deliberately extreme non-functional (NFR) tests at 5x projected load for about a month.
  - In production, systems throttled slightly below the NFR benchmarks.
  - The order path used an internal async messaging and queueing system designed so no message was lost.
  - After 2014 they learned that high site QPS is useless without packing and delivery capacity, so the top-level system had to know each downstream system's capacity.
  - Items were to be marked out-of-stock immediately to avoid overselling, except in rare race conditions.
  - The response plan included fallbacks, hot standbys, 24x7 "tiger teams" and playbooks.
- **Inventory reservation talk (SlashN slides, uploaded by a third party)** [17]:
  - The inventory system reserves stock for every order across hundreds of millions of listings.
  - Hotspots, where many users reserve one item, can't be fixed by sharding, and network packets-per-second becomes a limit.
  - Caching was rejected because the data changes too often and is too large.
  - They encoded values compactly (e.g. `100::50`) in a key-value store. Decoding in the app caused concurrency bugs, so updates were moved inside the data store.
  - They added transaction buffering (batching writes in the app, at the cost of latency) and precomputed read stores (at the cost of read-your-writes consistency).
- **Aerospike usage (vendor post summarising a talk by Flipkart engineers)** [18]: more than 50 use cases including inventory and pricing, more than 200 clusters, an aggregate 90M QPS across three data centres, and continuous chaos testing that kills pods.

## Common patterns across them

1. **Shed load before it reaches the database.** Every source puts something cheap in front of the write path: Shopify's edge or app queue [1][4], Alibaba's CDN plus counter gate [13], Flipkart's throttles [16].
2. **Treat the hot row as a known enemy.** The fixes are to spread it (row-per-unit pool [5]), serialise or merge it in the engine [10][11], or move it to an atomic in-memory counter [13].
3. **Make the queue explicit and ordered.** Random retries are unfair [1]. Arrival timestamps in signed tokens, plus server-paced polling, fix that [2][4].
4. **Keep reservations separate from orders.** Hold stock briefly, then claim it on payment [5]. Alternatively, accept into a queue and write orders asynchronously [13][16].
5. **Isolate tenants and hot items.** Shopify has pods [6]. Alibaba isolates hot items and caps them per parameter [14][15].
6. **Rehearse on production at full scale with a kill switch** [7][8][14][16].

## Numbers worth knowing

| Number | Context | Src |
|---|---|---|
| 5 s | Leaky-bucket window in Shopify's v1 throttle | [1] |
| up to 40 min | Queue wait in a 40-minute sale under random polling | [1] |
| up to 5x baseline | Write-heavy burst size during Shopify flash sales | [3] |
| ~30 min wait vs 20 min | Queued for stock that had sold out 20 min earlier | [3] |
| 1 s | Arrival-bin width in Shopify's v3 queue | [4] |
| 1,000 rows | Cap on available reservation rows per item/location | [5] |
| 2 → 1 | Row locks per reservation after the composite primary key | [5] |
| <50% / <16% | Writer / reader CPU at peak flash-sale load after the changes | [5] |
| $5.1M/min | Shopify peak sales per minute, Black Friday 2025 | [5] |
| 146M RPM, >80k checkouts/min | Shopify 2025 scale test 4 | [7] |
| 284M RPM (edge), 80M RPM (app) | Shopify BFCM 2024 peaks | [7] |
| 150% | Shopify 2025 readiness target relative to the previous year's load | [7] |
| 10x | AliSQL inventory deduction, 2016 vs 2013 | [10] |
| ~10,000 TPS | Single-row single-thread ceiling after shortening the lock hold | [11] |
| ~86k / ~391k TPS | Postgres `NOWAIT` vs advisory-lock single-row update | [12] |
| ~6,112/s | Real deductions on one product in the Postgres test | [12] |
| >600k QPS / >100k QPS | Gate instance / deduction instance in Alibaba's reference design | [13] |
| 583,000 TPS | Tmall peak, 26 s after midnight on 11.11 | [14] |
| ~0.1% | Write share when 1M+ shoppers chase 1,000 units | [14] |
| 5x | Flipkart 2015 stress tests relative to projected load | [16] |
| 90M QPS | Flipkart's aggregate Aerospike load across 3 data centres (vendor-reported) | [18] |

## Implications for our design

- **M1 (DB locking).** Reproduce the hot-row ceiling, then try several fixes and benchmark each:
  - A conditional `UPDATE … WHERE stock >= n RETURNING`, Alibaba's "shorter lock hold" idea [11].
  - `SELECT … FOR UPDATE NOWAIT`.
  - A Postgres advisory-lock gate [12].
  - Shopify's row-per-unit pool with `SKIP LOCKED` and READ COMMITTED [5].

  Watch the connection pool as well as CPU [5]. Copy consistent lock ordering [5].
- **M2 (Redis inventory).** Copy Alibaba's `Booked + n <= Total` Lua script and the `start`/`access` gate [13]. Also take Shopify's warning seriously: a Redis hold with a Postgres ledger is a dual write that can oversell when it fails part-way [5].

  Proposal (inference): Redis decides admission and holds stock; Postgres remains the source of truth; the claim is idempotent; a reconciliation job runs like Alibaba's data-control sync [13]; a kill switch can fall back to M1 [5].
- **M3 (waiting room).** Our fairness rule maps onto Shopify v3 [4] (inference):
  - Everyone who arrives before the start shares one "pre-start bin" and gets a random position inside it.
  - After the start, arrivals get 1-second FIFO bins.
  - Signed tickets carry the bin [2][4], and the server advises when to poll next [4].
  - To tell losers fast, wire the sellout signal into the queue so remaining tickets get "sold out" right away instead of waiting [3][4][13].
  - Avoid v1's random retry [1]. Pick between a stateless per-node threshold [2] and a Redis-backed queue [4]; our ~500k users suggest Redis-backed (inference).
- **M4 (checkout saga).** Hold stock for a short TTL, claim on payment, release on failure or expiry [5]. Accept-then-write-async via a queue/outbox is the Alibaba [13] and Flipkart [16] pattern. Add capacity awareness for downstream systems such as payments [16].
- **M5 (abuse).** None of the sources we read cover bots or CAPTCHAs; this is a gap to research elsewhere. Useful pieces they do give: signed, tamper-proof tokens [2], per-item hot-parameter caps [15], and the observation that signed-in flows hit different rate limits than anonymous ones [7].
- **M6 (load testing).** Build a "flash-sale flow" (many users, one SKU) layered on a baseline flow [7][8]. Include an abort switch, a mock payment gateway and Toxiproxy-style fault injection [7][8]. Build a small queue simulator before load-testing the real queue [4]. Test at more than expected peak; sources used 5x [16] and 150% [7].
- **M7 (multi-tenant / multi-region).** Our B2B platform has Shopify's noisy-neighbour problem [1]. Per-merchant isolation in the style of pods plus Sorting Hat routing [6] is the reference design.
- **Avoid:**
  - HTTP 429 as the user-facing response [1].
  - Queues that don't know about stock [3].
  - Merging requests in a way that breaks per-request atomicity [12].
- **Open questions:**
  - Can we afford per-unit rows at 50k req/s, or only a single Redis counter?
  - How long should holds last?
  - How do we keep the pre-start lottery fair across multiple queue nodes?
  - How do we handle tickets that are abandoned mid-queue? Shopify v2 limited this skew by computing the threshold only from recent requests [2].

## Sources

1. https://shopify.engineering/surviving-flashes-of-high-write-traffic-using-scriptable-load-balancers-part-i: Shopify, the Nginx/Lua leaky-bucket checkout throttle, the queue page, and the unfairness failure.
2. https://shopify.engineering/surviving-flashes-of-high-write-traffic-using-scriptable-load-balancers-part-ii: Shopify, the fair stateless queue with signed timestamps and a proportional controller.
3. https://thestrangeloop.com/2022/a-commerce-centric-approach-to-queuing-fairly-at-high-throughput.html: Strange Loop 2022 abstract (Logan Martel, Shopify) on moving queueing into the app tier.
4. https://speakerdeck.com/martelogan/a-commerce-centric-take-on-queueing-fairly-at-high-throughput: slides for [3]. Some details were reconstructed from slide fragments, so confidence is medium.
5. https://shopify.engineering/scaling-inventory-reservations: Shopify moves reservations from Redis to MySQL; row-per-unit, SKIP LOCKED, connection bottleneck.
6. https://shopify.engineering/a-pods-architecture-to-allow-shopify-to-scale: pods, Sorting Hat, Pod Mover.
7. https://shopify.engineering/bfcm-readiness-2025: BFCM 2025 prep covering Genghis, scale tests, Game Days, failures found, and 2024 peaks.
8. https://shopify.engineering/scale-performance-testing: Cronograma, the flash-sale test flow, and production-testing safeguards.
9. https://shopify.engineering/how-shopify-reduced-storefront-response-times-rewrite: storefront renderer with replicas, layered caches and circuit breakers.
10. https://www.alibabacloud.com/blog/a-decade-of-evolution-of-alibabas-databases---part-1_594444: AliSQL inventory hotspot history from 2012 to 2016.
11. https://www.alibabacloud.com/blog/how-to-process-hot-spot-data-in-e-commerce-scenarios_596491: Alibaba Cloud (Hu Wei) on hot-row techniques: no_wait, queuing, group update.
12. https://www.alibabacloud.com/blog/double-eleven-technology-series-flash-sales-optimization-on-postgresql_594096: Postgres flash-sale benchmarks (NOWAIT vs advisory locks).
13. https://www.alibabacloud.com/help/en/redis/use-cases/use-apsaradb-for-redis-to-build-a-business-system-that-can-handle-flash-sales: Alibaba Cloud reference architecture with a layered Redis gate, Lua deduction and an async order list. This is product documentation, not an incident write-up.
14. https://www.alibabacloud.com/blog/system-stability-assurance-for-large-scale-flash-sales_596968: Alibaba Cloud on hotspot isolation, AHAS queuing, PTS full-chain tests, and the 583k TPS peak.
15. https://www.alibabacloud.com/blog/learn-how-an-open-source-microservice-component-has-supported-double-11-for-the-past-10-years_596094: Sentinel flow control used for Double 11.
16. https://stories.flipkart.com/tbbd-throwback-the-big-billion-day-2015/: a Flipkart engineer's memoir of BBD 2015 covering 5x NFR tests, throttling and the async order path.
17. https://www.slideshare.net/slideshow/slashn-talk-oltp-in-supply-chain-handling-superscale-and-change-propagation-rajesh-kannan-vijay-babu/210468864: Flipkart SlashN talk on inventory reservation hotspots, uploaded by a third party.
18. https://aerospike.com/blog/flipkart-journey-90-million-qps: vendor (Aerospike) summary of a talk by Flipkart engineers. Secondary source.

**Tried but not read:** the Flipkart Tech Blog post "When Good Locks Go Bad" (HTTP 403), and the X-Engine SIGMOD'19 paper PDF (text could not be extracted). Nothing from either is used above. The optional extra company (Amazon/JD/Xiaomi) was skipped because the only Amazon source found (the AWS Prime Day stats posts, seen only in search snippets and not read) has aggregate numbers but no architecture.
