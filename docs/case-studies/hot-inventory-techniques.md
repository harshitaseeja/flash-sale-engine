# Hot inventory: techniques for the contended stock counter

Scope: how to decrement a per-SKU stock count when tens of thousands of buyers hit the same row or key, without overselling (selling more than we have) or stranding units (stock stuck in a hold or a lost update, never sold). Facts carry a citation such as [n]. Anything marked "(inference)" is my reasoning, not a sourced claim.

## TL;DR

- **Read-then-write in application code oversells.** PostgreSQL's default READ COMMITTED level does not prevent lost updates (anomaly "P4"); REPEATABLE READ and SERIALIZABLE do [7]. A single conditional `UPDATE ... SET qty = qty - 1 WHERE qty > 0` is safe at READ COMMITTED, because PostgreSQL re-checks the `WHERE` clause against the newest row version after waiting on a concurrent writer [1].
- **A single hot row is limited by serial lock handoff plus commit latency, not by CPU.** Every writer queues on one row lock that is held until commit [3]. When the holder commits, the waiters wake and all but one must redo their work, a cost one PostgreSQL developer called quadratic in the number of contenders [6]. Each commit also waits for a WAL flush (WAL = write-ahead log, the on-disk redo log) [4].
- **Vendor hot-row features show both the ceiling and the fix.** Alibaba's PolarDB groups same-row updates and reports roughly 26x to 50x more throughput at 1024 threads, for example about 1.8k vs 88k QPS on MySQL 5.6 [9]. AliSQL's "inventory hint" commits inside the UPDATE itself and is documented at up to 31,000 TPS on one row [10][11].
- **Redis: put the check and the decrement in one Lua script.** Redis runs a script atomically and blocks everything else while it runs [12]. `DECR` alone has no floor at zero, so it can go negative [13]. Alibaba's flash-sale reference design does the check and the decrement in one Lua script [23].
- **Redis can lose acknowledged writes.** With AOF `everysec` you can lose about 1 second of writes [16]. Replication is asynchronous, and even `WAIT` does not prevent acknowledged writes being lost on failover [17][18]. So Redis is a fast gate, and Postgres stays the system of record.
- **Distributed locks are the wrong tool here.** Kleppmann shows lock leases are unsafe without fencing tokens [21]. antirez disputes that Redlock is unsafe, but argues that a store which can enforce fencing could just issue the IDs itself [22]. A single atomic script on the key that owns the stock avoids the whole debate (inference).
- **Sharded or bucketed counters spread contention** (N sub-counters, pick one at random) [24][25]. The cost is false "sold out" answers when one bucket is empty and others are not. No source I found gives a standard tail-rebalancing algorithm.
- **Redis to Postgres must not be a dual write** (two separate writes with no shared transaction). Use an outbox in the same transaction, or a log relay, with idempotent consumers [26][27], plus a reconciliation job that checks the stock invariant (inference).

---

## 1. Relational approaches (PostgreSQL)

### 1a. Naive read-then-write (the M0 baseline)
```sql
SELECT qty FROM inventory WHERE sku = $1;          -- app sees qty = 1
-- app: if qty > 0 ...
UPDATE inventory SET qty = $qty_seen - 1 WHERE sku = $1;
INSERT INTO orders ...;
```
- **Why it oversells:** two transactions both read `qty = 1`, both pass the check, and both write `0`. That is two sales of one unit and a lost update. Hermitage's tests show PostgreSQL READ COMMITTED does not prevent P4 (lost update) [7]. If you change the write to `qty = qty - 1` but keep the check in app code, the update is no longer lost, but stock goes negative, which is still an oversell (inference, consistent with [1]).
- **Use:** M0 only, to prove the load test can detect overselling.

### 1b. Conditional atomic UPDATE (the guard lives in the WHERE clause)
```sql
UPDATE inventory SET qty = qty - $n
 WHERE sku = $1 AND qty >= $n
RETURNING qty;          -- 0 rows returned => sold out, no error
```
- **Correctness:** under READ COMMITTED, if another transaction has updated the row, this statement waits for it. Once that transaction commits, the statement re-evaluates `WHERE` against the updated version and applies only if the row still matches [1]. Stock can never go below zero, and no retry loop is needed. This is the simplest correct M1.
- **Throughput:** one statement, one round trip, and the row lock is held only until commit. Keep the transaction tiny: lock hold time includes every network round trip before commit [8].
- **Failure modes:** all writers still serialize on one tuple. Under REPEATABLE READ the same statement fails with `could not serialize access due to concurrent update` and the whole transaction must be retried [1], which under heavy contention turns into retry storms (inference). Stay on READ COMMITTED for this pattern.

### 1c. `SELECT ... FOR UPDATE` (pessimistic lock)
```sql
BEGIN;
SELECT qty FROM inventory WHERE sku = $1 FOR UPDATE;   -- others block here
-- app checks qty, then:
UPDATE inventory SET qty = qty - 1 WHERE sku = $1;
COMMIT;
```
- **Correctness:** correct. `FOR UPDATE` blocks other updaters and lockers until our transaction ends, and returns the latest version once it gets the lock [3].
- **Throughput:** worse than 1b, because the lock spans at least two statements and the app logic between them. Each extra round trip lengthens the time others wait [8]. Waiters wait indefinitely unless there is a deadlock [3], so set `lock_timeout` or use `NOWAIT` to fail fast [2] (inference on which settings to use).
- **Use:** when you must read several columns and decide in app code. For a plain counter it adds cost with no benefit.

### 1d. Optimistic concurrency (version column)
```sql
UPDATE inventory SET qty = qty - 1, version = version + 1
 WHERE sku = $1 AND version = $v_seen AND qty > 0;     -- 0 rows => retry
```
- **Correctness:** correct, with no oversell, if every writer checks the version.
- **Throughput on a hot row:** poor. Under optimistic concurrency only one of the concurrent updaters succeeds and the rest roll back [8], so for N racers you get about N-1 wasted round trips per sale. It works well for low-contention rows such as cart edits, and badly for the flash-sale counter (inference).

### 1e. Isolation levels, summarized
| Level (PostgreSQL) | Lost update (P4) | Behaviour on concurrent update of our row |
|---|---|---|
| READ COMMITTED (default) | not prevented [7] | waits, then re-evaluates `WHERE` on the new version [1] |
| REPEATABLE READ (snapshot isolation) | prevented [7] | waits, then errors, so retry the whole transaction [1] |
| SERIALIZABLE (SSI) | prevented [7] | as above, plus detection of read/write dependency cycles (SQLSTATE `40001`) [1] |

Takeaway: raising the isolation level makes read-then-write code correct by converting races into errors. On a hot row, those errors become retries (inference). The PostgreSQL docs also advise keeping serializable transactions short and dropping explicit `FOR UPDATE` where SERIALIZABLE already protects you [1].

### 1f. Pre-materialised unit rows + `SKIP LOCKED`
Store one row per sellable unit (`unit_id, sku, status, hold_id, expires_at`) and claim any free one:
```sql
UPDATE units SET status = 'held', hold_id = $h, expires_at = now() + interval '10 min'
 WHERE unit_id = (SELECT unit_id FROM units
                   WHERE sku = $1 AND status = 'available'
                   LIMIT 1 FOR UPDATE SKIP LOCKED)
RETURNING unit_id;
```
- **How it works:** `SKIP LOCKED` skips rows it cannot lock immediately instead of waiting. The docs describe it as suitable for multiple consumers of a queue-like table [2].
- **Correctness:** each unit row is claimed by at most one transaction, so you cannot oversell. Holds become ordinary rows that a sweeper can expire, which makes stranded units visible (inference).
- **Caveats:** the docs warn that skipping gives an inconsistent view of the data [2]. A zero-row result can mean "all remaining units are locked by in-flight transactions that might still roll back", not "sold out", so the caller should retry briefly before reporting sold out (inference). Every claim is still a separate commit with its own WAL flush (inference from [4]), and N rows per SKU means more storage and vacuum work.
- **Source note:** the 2ndQuadrant post on SKIP LOCKED now redirects to the EDB homepage, so I could not read it.

### 1g. What limits a single hot row in PostgreSQL
- **Lock handoff:** competing updaters contend on the updater's transaction lock, then queue on the tuple lock, then wait for the holder to finish. When it commits, all waiters wake, and all but one find the tuple is stale and must find and lock the new version. The author of [6] calls this quadratic in the number of competitors. His prototype patch, which chains waiters instead, showed more than 3x improvement at 50 to 70 clients. That patch was an incomplete proposal, not a shipped feature [6].
- **Commit latency:** by default each commit waits for its WAL record to be flushed to durable storage, which is a major share of the time for short transactions [4]. Group commit, where one flush covers many transactions, happens automatically under load, and `commit_delay` can widen the groups [5]. The serial row lock still means at most one inventory update per lock-hold interval (inference).
- **`synchronous_commit = off`:** this returns before the flush. A crash can lose up to about 3x `wal_writer_delay` of recent commits, but cannot corrupt the database [4]. The docs say it is unsuitable when clients take external actions that assume durability [4], such as charging a card. Treat it as a measured experiment, not a default (inference).
- **Not read:** the AWS Aurora PostgreSQL row-lock-contention blog (part 1) returned only navigation text when fetched, so it is not used here.

## 2. Database-level hot-row optimisations (Alibaba AliSQL / PolarDB)
- **Problem statement [8]:** with pessimistic locking, throughput on one row peaks when only one transaction updates it at a time. More concurrency adds context switches, lock waits and wakeups, so throughput drops. Lock hold time includes client round trips up to the commit reply.
- **Techniques [8]:**
  1. **No-wait:** roll back instead of waiting.
  2. **Thread-pool caps:** limit concurrency.
  3. **Queue same-row updates:** throughput then tends towards 1 s divided by the transaction response time.
  4. **Shorten lock hold:** return the updated row from the UPDATE, and use `COMMIT_ON_SUCCESS` / `ROLLBACK_ON_FAIL` / `TARGET_AFFECT_ROW(1)` hints so the UPDATE statement itself commits or rolls back, with no extra COMMIT round trip.
  5. **Group update:** merge concurrent same-row updates into one storage-engine change. The binlog still reads as if they ran serially. This needs primary-key equality in `WHERE`, and the group succeeds or fails together.
- **PolarDB hot-row optimisation [9]:** a Leader/Follower scheme. Only the Leader locks the row and walks the B-tree. Followers reuse the cached row, and two execution units pipeline (one collects the next group while the other commits). Limits: not applied to partitioned tables or tables with triggers, and binlog must be enabled.
- **AliSQL inventory hint [10]:** `TARGET_AFFECT_ROW(N)` is effectively our `WHERE qty > 0` guard pushed into the engine. Hints must be on the last statement of the transaction and do not work in autocommit mode.
- **Lesson for us (inference):** these vendors attack the same two costs from §1g, lock handoff and per-commit overhead. We can copy the idea in application code, for example with a single-writer queue per SKU that applies a batch of decrements in one transaction. That is application-level group commit.

## 3. Redis-based inventory

### 3a. Atomic check-and-decrement
`DECR` is O(1) and atomic, but has no floor: it simply returns the new value, which may be negative [13]. "DECR, then INCR back if negative" works, but the counter briefly goes negative and every reader sees it (inference). A Lua script avoids that, because Redis guarantees the script runs atomically and blocks all other server activity while it runs [12]. That also means scripts must be short.
```lua
-- KEYS[1]=stock:{sku}  KEYS[2]=holds:{sku} (ZSET)  KEYS[3]=hold:{sku}:<id>
-- ARGV[1]=qty  ARGV[2]=expires_at_ms  ARGV[3]=hold_id
if redis.call('EXISTS', KEYS[3]) == 1 then return 1 end          -- idempotent retry
local s = tonumber(redis.call('GET', KEYS[1]) or '0')
if s < tonumber(ARGV[1]) then return 0 end                        -- sold out
redis.call('DECRBY', KEYS[1], ARGV[1])
redis.call('ZADD',  KEYS[2], ARGV[2], ARGV[3])                    -- hold index by expiry
redis.call('HSET',  KEYS[3], 'qty', ARGV[1], 'exp', ARGV[2])
return 1
```
- **Key naming:** all keys must be passed in `KEYS`, not built inside the script, for correctness in cluster mode [12]. Put a hash tag such as `{sku}` in every key name so they land in the same slot [18].
- **Script caching:** load the script once with `SCRIPT LOAD` and call it with `EVALSHA`. The script cache is volatile and is lost on restart or failover, so handle `NOSCRIPT` errors by reloading [12]. Alibaba's flash-sale guide uses the same Lua check-and-reserve with `EVALSHA`, using a hash of total and booked counts [23].
- **Replication:** since Redis 5, scripts replicate their effects (the write commands they ran, wrapped in MULTI/EXEC), so non-deterministic calls like `TIME` are allowed [12].

### 3b. Holds with TTL: sorted set + sweeper, not key-expiry events
- **Pattern:** keep a ZSET (sorted set) `holds:{sku}` with score = expiry time in ms (ZADD is O(log N)) [20]. A sweeper runs a Lua script that takes due members by score, removes them with `ZREM`, and `INCRBY`s the stock back in one atomic step. Payment success removes the hold and does not return stock; payment failure releases it the same way an expiry does (inference).
- **Why not keyspace notifications:** Pub/Sub delivery is fire-and-forget, so events are lost while a subscriber is disconnected [15]. `expired` events fire when Redis actually deletes the key, either on access or through background sampling, not when the TTL reaches zero, and that can lag significantly [15]. In a cluster the events are node-local [15]. Using them alone to release stock would strand units.
- **Clock note:** key expiry accuracy has been 0 to 1 ms since Redis 2.6, and expiry depends on a stable host clock [14]. Inside a script, time is frozen, so keys do not expire partway through it [17].

### 3c. Durability and failover
- **RDB snapshots:** you should expect to lose minutes of data on an unclean stop [16].
- **AOF (append-only file):** `appendfsync everysec` is the default and may lose about 1 s. `always` is "very very slow" but supports group commit. `no` leaves flushing to the OS, typically every 30 s on Linux [16].
- **Replication:** asynchronous. `WAIT` waits for replica acknowledgements but does not make Redis a CP system, so acknowledged writes can still be lost on failover [17]. `min-replicas-to-write` bounds the loss window but does not close it [17]. Redis Cluster's spec lists explicit scenarios that lose acknowledged writes ("last failover wins") [18].
- **What a lost write means here (inference):** a lost decrement means Redis thinks it has more stock than it does, so it can oversell. A lost release means stranded units. Both must be caught by reconciliation against Postgres (§5). Consider gating checkout on a Postgres confirm step.

### 3d. Redlock and why we don't need it
- **Kleppmann [21]:** a client can pause (GC, page fault, network) after its lock lease expires and then write unsafely. Only fencing tokens, checked by the storage layer, fix this, and Redlock cannot produce them. Its safety also rests on timing and clock assumptions. Use a single Redis for efficiency locks, and a consensus system or transactional DB for correctness locks.
- **antirez [22]:** Redlock only needs bounded relative clock rates, and the post-acquire time check handles network delays. If your store can enforce fencing, it can generate the IDs itself. He accepted the switch to monotonic clocks.
- **For us (inference):** a lock around "read stock, then write stock" recreates §1a's race with extra failure modes. The atomic script makes the shard owning `{sku}` the single serialization point, so no client-held lock exists to expire.

## 4. Sharded / bucketed counters
- **How:** split stock S across N sub-counters, for example `stock:{sku}:00..49`. Increment or decrement a random one, and read the total as the sum of all of them [24]. The Aerospike forum gives the example of 100,000 units split into 50 keys of 2,000 each, picked at random or by session ID modulo 50, and notes this only works if strict fairness is not required [25]. Firestore documents roughly 1 write/s per shard document and says 10 shards handle 10x as many writes. Reads cost more as shards grow, and a periodically updated roll-up document can serve reads [24].
- **Tail problem:** once some buckets are empty, a buyer routed to one gets "sold out" while stock remains elsewhere. None of the sources describes a standard fix: [25] does not address it, and a blog found while searching just names fragmented leftover stock as the hard part. Options (all inference):
  1. On a miss, probe K other random buckets, or all of them, before saying sold out.
  2. Keep a small central reserve that empty buckets refill from.
  3. When remaining stock < N × small, collapse to a single counter.
  4. Have a sweeper move stock from full buckets to empty ones.
- **Do we even need it? (inference):** a single Redis Lua decrement is an in-memory O(1) operation. Alibaba cites over 100k QPS for its single-instance inventory layer [23], and the sold-out check is cheap once stock hits 0. Measure in M2 before sharding. Sharding matters more for the Postgres row.

## 5. Reconciling Redis (fast path) with Postgres (system of record)
- **Dual-write problem:** writing to Redis and then to Postgres (or to Postgres and a broker) with no shared transaction leaves them inconsistent whenever one write fails [26][27]. Neither ordering of the two writes is safe [26].
- **Transactional outbox [26]:** in the same Postgres transaction as the business change (for example inserting an order or hold row), insert an `outbox` row. A relay publishes it, either by polling or by tailing the WAL (CDC, change data capture, for example with Debezium [27]). The relay may publish duplicates, so consumers must be idempotent, keyed by event ID [26][27].
- **Write-behind (Alibaba pattern) [23]:** Redis accepts the reservation and pushes the order onto a Redis list, and a separate consumer writes it to the DB. A periodic job recomputes from the DB and syncs back to Redis [23]. The risk (inference) is that the queue lives in Redis, so the losses in §3c apply to it too.
- **Reconciliation job (inference):** per SKU, assert `redis_stock + active_holds + sold = initial_stock`, and compare holds and orders against Postgres. On drift, trust Postgres for sold units and recompute Redis stock under a brief per-SKU pause. Emit `stranded_units` and `oversold_units` metrics, where any value above 0 means a bug.

## Comparison table

| Technique | Oversell-safe? | Hot-row throughput | Durability | Complexity |
|---|---|---|---|---|
| Read-then-write (RC) | **No** [7] | n/a (wrong) | DB | trivial |
| Conditional `UPDATE ... WHERE qty>=n` (RC) | Yes [1] | serial on one row; limited by lock handoff + commit [6][4] | full (WAL) | low |
| `SELECT ... FOR UPDATE` | Yes [3] | lower than above (longer lock hold) [8] | full | low |
| Optimistic version column | Yes | poor under contention: one winner, rest retry [8] | full | low-med |
| REPEATABLE READ / SERIALIZABLE + retry | Yes [1][7] | poor under contention (serialization errors) | full | med |
| Unit rows + `SKIP LOCKED` | Yes | spreads lock contention; still 1 commit/claim | full | med |
| DB group update / inventory hint (AliSQL/PolarDB) | Yes (guarded) [10] | ~31k TPS one row [10]; 26-50x gain [9] | full | vendor-specific |
| Redis `DECR` alone | No floor: goes negative [13] | very high | async; can lose acked writes [16][17] | low |
| Redis Lua check-and-decrement + ZSET holds | Yes (on one node) [12] | very high; single-threaded per shard [19] | ~1 s loss (AOF everysec) + failover loss [16][18] | med |
| Sharded counters (N buckets) | Yes per bucket | ~N× write throughput [24] | as underlying store | med-high (tail) |

## Numbers worth knowing
- **PolarDB hot-row optimisation** (single hot row, 8-core, sysbench, 1024 threads), QPS without vs with the feature [9]:
  - MySQL 5.6: 1,833 vs 87,689.
  - MySQL 5.7: 1,836 vs 66,501.
  - MySQL 8.0: 1,984 vs 50,988.
- **AliSQL inventory hint:** up to 31,000 TPS on a single hot row [10]. In the published test (`UPDATE ... SET k=k+1 WHERE id=100`, MySQL 5.7, 90 cores, 720 GB) it reached 12,000 TPS on High-availability Edition and 30,823 TPS on Enterprise Edition. That page gives no baseline without the hint [11].
- **Alibaba hot-spot article:** after shortening lock hold time, the article puts single-row throughput at about 10,000 TPS, which it says is hard to exceed [8].
- **PostgreSQL:**
  - Asynchronous commit can lose up to about 3 × `wal_writer_delay` of commits [4].
  - The xlock prototype patch gave more than 3x at 50 to 70 clients. It was not merged [6].
- **Redis persistence:** AOF `everysec` can lose about 1 s of writes. With `appendfsync no`, Linux typically flushes every 30 s. RDB snapshots are usually 5 min or more apart [16].
- **Redis benchmark examples** [19]:
  - Example run: SET 180,180 req/s, p50 0.143 ms, no pipelining. With a 16-deep pipeline on a laptop: SET about 1.54M req/s.
  - Redis has sustained 50,000 q/s with more than 60,000 connections.
  - Rule of thumb: 30,000 connections gives about half the throughput of 100 connections.
- **Alibaba Redis flash-sale design:** above 100,000 QPS for inventory deduction and above 600,000 QPS for request filtering [23].
- **Firestore distributed counters:** about 1 increment/s per shard; 10 shards handle 10x the writes [24].
- **Redis Cluster:** 16,384 hash slots. Failover usually takes 1 to 2 s after `NODE_TIMEOUT` [18].

## Implications for our design
- **M0 (naive baseline, must oversell):** implement §1a. Load-test with 1k+ concurrent buyers against small stock (for example 100). Measure `oversold = orders - initial_stock` (expect > 0), throughput, and p99 latency. Also run `qty = qty - 1` without a guard to see negative stock rather than lost updates.
- **M1 (correct in DB):** implement §1b on READ COMMITTED as the main path, and benchmark §1c, §1d and §1f against it. Measure:
  - TPS vs client count. Expect a plateau and then degradation [6][8].
  - Lock waits, from `pg_stat_activity` wait events and `pg_locks`.
  - p99 latency, retries and serialization failures (for the REPEATABLE READ variant).
  - `synchronous_commit` on vs off.
  - Optionally, an app-level batching variant with one writer per SKU applying k decrements per transaction (our version of §2's group update).

  Expect to fall well short of 50k req/s on one row (inference from [9][10][11]). That is the justification for M2.
- **M2 (Redis inventory + holds + reconciliation):** build the §3a script with idempotent `hold_id` and §3b's ZSET sweeper, and never rely on keyspace notifications [15].
  - **Measure:** script latency, Redis CPU, `stranded_units` (holds past expiry and not yet swept), and reconciliation drift.
  - **Chaos tests:** `kill -9` Redis with AOF everysec, fail over a replica, and confirm reconciliation detects and repairs drift.
  - **Decide:** whether checkout must also pass the §1b guarded UPDATE in Postgres, a "Redis gate, DB truth" double check.
- **M4 (outbox):** write order/hold/release rows plus outbox rows in one PG transaction. The relay feeds downstream consumers (payments, notifications). Use idempotent consumers keyed by event ID [26]. Measure relay lag, duplicate rate, and end-to-end time to consistency.
- **Open questions:**
  1. Is Redis or Postgres authoritative for holds during the sale window?
  2. Given [16][17][18], what is our maximum acceptable oversell, if not 0? If it must be 0, does the DB need a final guarded decrement?
  3. Can stock in a single SKU's slot reach the 50k req/s peak, or does admission control or a queue in front cap the decrement rate well below it (inference: most of the 50k are rejected once sold out)?
  4. What tail strategy should bucketed counters use (§4)? Is the extra complexity justified by M2 measurements?
  5. Should time come from client timestamps or Redis `TIME` inside the script (allowed with effects replication [12]) for hold expiry?

## Sources
1. https://www.postgresql.org/docs/current/transaction-iso.html — PostgreSQL docs: isolation levels, re-evaluation under READ COMMITTED, serialization failures and retries.
2. https://www.postgresql.org/docs/current/sql-select.html — PostgreSQL docs: locking clause, `NOWAIT`, `SKIP LOCKED` and its queue-table caveat.
3. https://www.postgresql.org/docs/current/explicit-locking.html — PostgreSQL docs: row-level lock modes and conflicts, deadlocks, advisory locks.
4. https://www.postgresql.org/docs/current/wal-async-commit.html — PostgreSQL docs: commit waits for WAL flush; `synchronous_commit=off` risk window.
5. https://www.postgresql.org/docs/current/wal-configuration.html — PostgreSQL docs: group commit, `commit_delay`/`commit_siblings`.
6. https://www.postgresql.org/message-id/cf0fc37d-2ddd-5c1e-a03e-7020610097dc%40postgrespro.ru — pgsql-hackers (K. Knizhnik): diagnosis of same-row update contention and prototype patch.
7. https://github.com/ept/hermitage — Kleppmann's Hermitage: tested anomalies per isolation level (PostgreSQL RC allows lost update).
8. https://www.alibabacloud.com/blog/how-to-process-hot-spot-data-in-e-commerce-scenarios_596491 — Alibaba Cloud blog: why hot rows collapse; queuing, hints, group update.
9. https://www.alibabacloud.com/help/en/polardb/polardb-for-mysql/user-guide/hot-row-optimization — PolarDB hot-row optimisation: mechanism, limits, sysbench numbers.
10. https://www.alibabacloud.com/help/en/rds/apsaradb-rds-for-mysql/inventory-hint — ApsaraDB RDS (AliSQL) inventory hint: hints, restrictions, 31k TPS claim.
11. https://www.alibabacloud.com/help/ja/rds/support/test-method-and-results-of-hot-data-updates-on-a-single-row — Alibaba single-row hot update test method and results (Japanese-locale page).
12. https://redis.io/docs/latest/develop/programmability/eval-intro/ — Redis docs: Lua scripting atomicity, KEYS rule, script cache, effects replication.
13. https://redis.io/docs/latest/commands/decr/ — Redis docs: `DECR` semantics.
14. https://redis.io/docs/latest/commands/expire/ — Redis docs: expiry mechanics, accuracy, replication of expires.
15. https://redis.io/docs/latest/develop/pubsub/keyspace-notifications/ — Redis docs: keyspace notifications; fire-and-forget, expired-event timing, cluster caveat.
16. https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/ — Redis docs: RDB vs AOF, fsync policies and loss windows.
17. https://redis.io/docs/latest/operate/oss_and_stack/management/replication/ — Redis docs: async replication, `WAIT` limits, min-replicas, expiry in scripts.
18. https://redis.io/docs/latest/operate/oss_and_stack/reference/cluster-spec/ — Redis Cluster spec: write-safety and lost-write scenarios, hash tags.
19. https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/benchmarks/ — Redis docs: redis-benchmark results, pipelining, connections, single-threaded note.
20. https://redis.io/docs/latest/develop/data-types/sorted-sets/ — Redis docs: sorted sets (ZADD complexity, range by score).
21. https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html — Kleppmann: critique of Redlock, fencing tokens.
22. http://antirez.com/news/101 — antirez: "Is Redlock safe?" rebuttal.
23. https://www.alibabacloud.com/help/en/redis/use-cases/use-apsaradb-for-redis-to-build-a-business-system-that-can-handle-flash-sales — Alibaba Cloud: Redis flash-sale architecture with Lua inventory and async DB writes.
24. https://firebase.google.com/docs/firestore/solutions/counters — Google Firestore: distributed (sharded) counters.
25. https://discuss.aerospike.com/t/how-to-manage-traffic-spike-for-single-data-item/449 — Aerospike forum: splitting one hot item's stock into sub-keys.
26. https://microservices.io/patterns/data/transactional-outbox.html — Chris Richardson: transactional outbox pattern.
27. https://developers.redhat.com/articles/2021/07/30/avoiding-dual-writes-event-driven-applications — Red Hat: dual writes, outbox plus Debezium CDC.

**Could not read:**
- AWS Aurora PostgreSQL row-lock contention blog, part 1: the fetch returned only navigation.
- 2ndQuadrant "What is SELECT SKIP LOCKED for": it redirects to the EDB homepage.
- The old redis.io `eval-intro` URL returned 404; the current URL [12] was used instead.
