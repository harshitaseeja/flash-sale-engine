# Testing and load: how production systems verify correctness and capacity (Decisions 3 and 6)

Scope: Decision 3 (model-based / stateful property testing of the StockPool spec against Postgres guarded UPDATE, SKIP LOCKED pool and Redis Lua adapters, plus separate concurrency stress tests) and Decision 6 (laptop-based M0–M5 relative comparisons, then a few hours of rented cloud machines for one full-scale Tier B test). Target: ~500k concurrent waiting users, ~50k req/s peak. Research date: 2026-12-06.

## Q1 (Decision 3): Who uses model-based / stateful property testing or formal methods for this kind of correctness in production?

### Takeaway
**Verdict: supported.** The closest precedent is AWS S3 ShardStore (SOSP 2021). It uses small executable reference models as the spec, runs random API sequences against both the model and the implementation, and checks that they agree and that invariants hold. That is the same shape as Decision 3. Dropbox, FoundationDB, TigerBeetle and Quviq (Volvo, Klarna) all use seeded randomized testing against a spec or invariants. The difference from our plan is that the strongest of them do not leave concurrency to plain stress tests. They check concurrency against the same model, using linearizability or controlled scheduling.

### Cited Findings
**AWS S3 ShardStore (Bornholt et al., SOSP 2021)**
- The paper's approach "decomposes correctness into independent properties", each checked with the tool best suited to it. Executable reference models serve as the specifications. — [Amazon Science abstract](https://www.amazon.science/publications/using-lightweight-formal-methods-to-validate-a-key-value-storage-node-in-amazon-s3)
- The checks prevented 16 issues from reaching production, including subtle crash-consistency and concurrency bugs. Engineers who are not formal-methods experts have since extended them to new features. — [Amazon Science abstract](https://www.amazon.science/publications/using-lightweight-formal-methods-to-validate-a-key-value-storage-node-in-amazon-s3)
- The reference models are about 1% the size of the implementation and favour simplicity; the LSM-tree model is a hash map. The same models double as mocks in unit tests. — [SOSP'21 paper PDF](https://www.cs.utexas.edu/%7Ebornholt/papers/shardstore-sosp21.pdf), [Murat Demirbas summary](https://muratbuffalo.blogspot.com/2021/10/using-lightweight-formal-methods-to.html) (seen in search-result summaries; I could not extract the PDF text myself)
- Functional correctness: random API sequences run against both the implementation and the model, outputs are compared, then invariants are checked. — [Murat Demirbas summary](https://muratbuffalo.blogspot.com/2021/10/using-lightweight-formal-methods-to.html)
- Concurrency is checked separately, by testing that the implementation is **linearizable with respect to the same reference model** using stateless model checking (Loom, which is sound but slower, and Shuttle, which is probabilistic but scales). — [SOSP'21 poster](https://www.cs.utexas.edu/%7Ebornholt/papers/shardstore-sosp21.poster.pdf), [2022 talk notes (A. Satarin)](https://asatarin.github.io/talks/2022-02-formal-methods-at-amazon-s3)
- Crash consistency is checked against a weaker version of the model that allows recent updates to be lost. Resource exhaustion is outside the scope of the property-based tests. — [search summary of paper/slides](https://www.cs.utexas.edu/%7Ebornholt/papers/shardstore-sosp21.slides.pdf)

**Dropbox Nucleus ("Testing sync at Dropbox", Isaac Goldberg, 2020-04-20)**
- Every randomized run is driven by a seed, so failures replay exactly. Nightly runs number in the tens of millions, and CI files a task for each failing seed. The post says "All randomized testing frameworks must be fully deterministic and easily reproducible." — [dropbox.tech](https://dropbox.tech/infrastructure/-testing-our-new-sync-engine)
- CanopyCheck tests the planner by checking invariants (termination, no panics, convergence of the three trees) and shrinks failing inputs QuickCheck-style. Trinity tests concurrency as a separate layer. It acts as a custom executor that reorders and fails I/O, injects crashes, and mocks the filesystem, network and timers. — [dropbox.tech](https://dropbox.tech/infrastructure/-testing-our-new-sync-engine)
- Nucleus runs almost all code on one control thread, so the whole system can be serialized under test. — [dropbox.tech](https://dropbox.tech/infrastructure/-testing-our-new-sync-engine)

**FoundationDB**
- The simulator runs a whole cluster in one single-threaded process built on the Flow actor model. Input comes from a seed, so every run is deterministic. BUGGIFY biases runs toward dangerous code paths. — [FoundationDB docs: Simulation and Testing](https://apple.github.io/foundationdb/testing.html)
- Cited scale is roughly the equivalent of a trillion CPU-hours of simulation. — [FDB book / talk notes](https://pierrez.github.io/fdb-book/meet_fdb/correctness.html) (secondary source)

**TigerBeetle VOPR**
- The VOPR runs the production consensus and storage code in a deterministic simulator keyed by seed and git commit. It injects network partitions, dropped and reordered packets, and disk corruption, and it checks linearizability. A state checker observes every replica's state transitions. — [TigerBeetle docs: VOPR](https://docs.tigerbeetle.com/about/vopr)
- Jepsen's analysis of 0.16.11 says the VOPR simulates the clock, disk, scheduler and network, all controlled for reproducibility. — [Jepsen: TigerBeetle 0.16.11](https://jepsen.io/analyses/tigerbeetle-0.16.11)
- A 2026-08-20 post describes "protocol-aware" DST that checks safety and liveness invariants on each replica. — [TigerBeetle blog](https://tigerbeetle.com/blog/2026-08-20-protocol-aware-dst)

**Quviq QuickCheck (John Hughes)**
- "Experiences with QuickCheck" (2016) covers acceptance tests for AUTOSAR C code written for Volvo Cars, and a race-detection method that found a long-standing bug in dets (Mnesia's storage layer) that was affecting Klarna. — [Chalmers research record](https://research.chalmers.se/en/publication/232550)
- From 2013 slides: the Volvo work tested code from six suppliers and reported 200+ issues, plus 100+ in the AUTOSAR standard itself. — [Hughes slides](https://www.cse.chalmers.se/edu/year/2013/course/DAT260/files/12-GL-QuickCheck.pdf) (secondary, from search summary)
- The Klarna/dets method (QuickCheck + PULSE, 2009–2011) generates *parallel* tests from the same state-machine model and runs them under a randomizing scheduler to provoke races. — [Testing a database for race conditions with QuickCheck](https://research.chalmers.se/en/publication/?id=150540); [Erlang Factory slides](https://www.erlang-factory.com/upload/presentations/427/HowIfound5raceconditions--JohnHughes.pdf)

**Hypothesis stateful testing (API check)**
- In stateful testing Hypothesis generates "not just data but entire tests": you define primitive actions and it searches for failing sequences of them. — [Hypothesis docs: stateful](https://hypothesis.readthedocs.io/en/latest/stateful.html)
- API confirmed: `RuleBasedStateMachine`, `@rule`, `Bundle` (with `target=` and `consumes()`), `@initialize` (runs once before other rules), `@precondition` (preferred over `assume()`), `@invariant` (runs after every step), `Machine.TestCase` for pytest, and `stateful_step_count`. The docs example sets `max_examples=50, stateful_step_count=100`. — [Hypothesis docs: stateful](https://hypothesis.readthedocs.io/en/latest/stateful.html)
- The docs' main example checks a real database implementation against a plain in-memory `dict` model and looks for discrepancies. That is our model-vs-adapter pattern. — [Hypothesis docs: stateful](https://hypothesis.readthedocs.io/en/latest/stateful.html)

### Inferences
- Decision 3's sequential half (reference model + `RuleBasedStateMachine` + `available + held + sold = total` as an `@invariant`) matches ShardStore's conformance checking almost one to one. The Hypothesis docs show the same model-vs-implementation pattern. **Verdict for the sequential half: supported.**
- ShardStore's model is about 1% of its code. That suggests keeping `StockPool` small and obviously correct, and reusing it as the in-memory adapter or test double, as ShardStore does.
- Lease expiry is time-dependent. Dropbox, FoundationDB and TigerBeetle all virtualize time (mocked timers, simulated clock). The state machine should get an injectable clock and a `advance_time(dt)` rule, not real sleeps. Otherwise runs will not be deterministic or replayable.
- Every exemplar stresses determinism and seed replay. Hypothesis's database of failing examples and `@seed` do this job, but only if adapter state is reset between examples (truncate tables, `FLUSHDB`) inside `@initialize` or `teardown`.

### Gaps
- I could not extract the ShardStore PDF text (binary fetch failed). The 1% size, Loom/Shuttle and crash-model details come from search-result summaries of the paper, poster, slides and blog, not from my own reading of the text.
- No public evidence found that Shopify, MongoDB or another e-commerce inventory system uses model-based testing for inventory. Not searched in depth because of the tool budget.
- No primary source found on whether Hypothesis stateful tests are thread-safe or can drive concurrent rules. Hypothesis's own docs describe sequential rule execution only.

## Q2 (Decision 3): Is "separate concurrency stress tests" the accepted complement, or would a linearizability checker (Knossos / Elle / Porcupine) fit better?

### Takeaway
**Verdict: mixed. The plan is defensible but weaker than best practice.** Practitioners do test concurrency separately from sequential conformance (ShardStore, Dropbox Trinity, Quviq PULSE). But they check concurrent runs *against the same model*, through linearizability checking or controlled scheduling. They do not rely on stress tests that assert only end-state invariants. For a model in Python, a Porcupine-style checker of concurrent histories against `StockPool` is the better fit. Elle is a poor fit.

### Cited Findings
- ShardStore checks concurrency by verifying that the implementation is linearizable with respect to the reference model, using stateless model checking (Loom/Shuttle). — [SOSP'21 poster](https://www.cs.utexas.edu/%7Ebornholt/papers/shardstore-sosp21.poster.pdf); [talk notes](https://asatarin.github.io/talks/2022-02-formal-methods-at-amazon-s3)
- Porcupine is "a fast linearizability checker". It takes a sequential spec written as executable code (`Init`, `Step(state, input, output) -> (ok, newState)`) plus a concurrent history, and decides whether the history is linearizable. — [Porcupine README](https://github.com/anishathalye/porcupine)
- On Jepsen histories Porcupine is generally 1,000x to 10,000x faster than Knossos. It is used in etcd's robustness tests, Amazon MemoryDB, S2 and MIT 6.5840. — [Porcupine README](https://github.com/anishathalye/porcupine)
- Elle is a *transactional* isolation checker. It detects Adya anomalies G0/G1a/G1b/G1c/G-single/G2 over list-append or rw-register workloads. "Knossos runtimes diverge exponentially with concurrency; Elle is effectively constant." — [Elle README](https://github.com/jepsen-io/elle)
- Quviq/PULSE generates parallel tests from the state-machine model and checks that results can be explained by some serial order of the model, under a randomized scheduler. That combination found the Klarna dets races. — [Chalmers: race conditions with QuickCheck](https://research.chalmers.se/en/publication/?id=150540)
- Dropbox Trinity handles concurrency with a custom executor that reorders and fails events deterministically, not with free-running threads. — [dropbox.tech](https://dropbox.tech/infrastructure/-testing-our-new-sync-engine)

### Inferences
- A stress test that runs N parallel buyers and then asserts `sold <= total` and conservation will catch gross overselling. It will miss interleaving bugs that leave the totals correct but the per-operation results wrong. Examples: a hold reported as successful that was never recorded, or a double release that a later commit happens to cancel. Linearizability against the model catches these.
- Recommended upgrade, cheap and in Python: during the concurrent stress test, record `(client, op, args, invoke_ts, return_ts, result)` per call. Then check the history for linearizability against `StockPool.step()`. Options are a small Wing-Gong / Porcupine-style search written in Python, or exporting the history to Porcupine (Go). Our single-key-per-SKU ops are where Porcupine's P-compositionality partitioning applies. That is my reading of the README's claim; I have not verified it.
- Elle is the wrong tool. Our operations are not multi-key read/write transactions, and Elle checks transaction isolation, not conformance to a custom state machine.
- A full deterministic simulation (FDB/TigerBeetle style) is out of reach here. Postgres and Redis are real external processes whose scheduling we cannot control. ShardStore and Dropbox could do it because they own the whole runtime. History + linearizability check is the realistic equivalent for a system whose state lives in third-party stores.
- Suggested ADR wording: "Sequential conformance via Hypothesis stateful tests (supported by ShardStore precedent). Concurrency via parallel stress tests **whose histories are checked for linearizability against the same StockPool model**, plus end-state invariants."

### Gaps
- I did not find a maintained Python linearizability checker. Writing a small one or calling Porcupine across languages would need prototyping.
- No primary source on Jepsen's analyses of Redis Lua scripts or Postgres SKIP LOCKED specifically. Not searched; adjacent researchers cover the databases.

## Q3 (Decision 6): How do reference systems load-test flash-sale peaks — in production, with synthetic traffic, at what multiple of peak?

### Takeaway
**Verdict for the "one full-scale test" part: mixed.** The large reference systems test at full scale *on production infrastructure*. They do it repeatedly over months, at or above forecast peak (Shopify: 150% of last year's load, final test at the p99 forecast), and they pair it with fault injection. A single few-hour rented-cloud test is a reasonable learning-project stand-in. It gives one data point, though, where those companies rely on repeated rounds.

### Cited Findings
**Shopify**
- BFCM 2025 readiness (Kyle Petroski and Matthew Frail, 2025-11-20): tests run on production infrastructure, simultaneously from three GCP regions. Genghis runs scripted workflows that mimic user behaviour (browse, add to cart, checkout) and ramps traffic to find breaking points. — [shopify.engineering/bfcm-readiness-2025](https://shopify.engineering/bfcm-readiness-2025)
- The team simulated 150% of the previous year's BFCM load. Scale tests used forecast peak p90, and the final test targeted the p99 forecast of 200M requests per minute. Scale Test 4 reached 146M RPM and 80,000+ checkouts per minute. 2024 actual peak was 284M RPM at the edge and 80M RPM at the app servers. — [shopify.engineering/bfcm-readiness-2025](https://shopify.engineering/bfcm-readiness-2025)
- Flash-sale bursts are injected "on top of baseline load." Game Days "simulate production failures at BFCM scale" (cache-busting, latency injection, cache failure). Toxiproxy injects network faults and partitions. — [shopify.engineering/bfcm-readiness-2025](https://shopify.engineering/bfcm-readiness-2025)
- 2023 post (Jordan Neufeld, 2023-01-27): one of five load-test flows is a flash sale that produces "a burst of storefront activity while simulated users purchase a single product." The tool named there is "Cronograma" and it has an abort switch. The post contrasts full-scale tests with scaled-model tests that use a small subset of servers. The stated aim was building confidence, not breaking the platform. — [shopify.engineering/scale-performance-testing](https://shopify.engineering/scale-performance-testing)
- Note: tool names differ across years (Cronograma in the 2023 post, Genghis in the 2025 post). Both are Shopify primary sources.

**Alibaba Double 11**
- Full-link stress tests run in production: "stress tests must be performed in the production environment." Stress traffic is tagged, middleware carries the tag down to the DB layer, and tagged traffic reads and writes shadow tables that mirror production schemas. — [Alibaba Cloud blog, Zhang Chunmei, 2019-11-11](https://www.alibabacloud.com/blog/595531)
- Load is driven in RPS mode (open model), and "the exact target peak traffic at 00:00" is simulated. The rounds are peak pulse, vertical jump, rate-limit/degradation verification, and a destructive test. Testing "should be a repeated operation." — [Alibaba Cloud blog](https://www.alibabacloud.com/blog/595531)
- A related Alibaba post says shadow databases are safer than shadow tables but tie up the production environment. — [Alibaba Cloud blog: failure drills](https://www.alibabacloud.com/blog/exploration-from-failure-drills-to-o%26m-tool-capability-evaluation_601567) (via search summary)

**Amazon / AWS**
- For Prime Day 2025, AWS ran 6,800+ AWS FIS fault-injection experiments, about 8x more than in 2024. — [AWS News Blog: Prime Day 2025](https://aws.amazon.com/blogs/aws/aws-services-scale-to-new-heights-for-prime-day-2025-key-metrics-and-milestones/)
- Amazon Search's resilience team moved from production load tests, used a few times a year, to automated GameDays and FIS-based chaos experiments. — [AWS Builder Center: Amazon Search chaos journey](https://builder.aws.com/content/2gBghy9s00swu4qCxKUf1b8fDiP/amazon-search-chaos-engineering-journey) (search summary; date not confirmed)
- AWS's pattern for combining load testing with chaos: start the load test, then start a controlled FIS experiment while watching dashboards. — [AWS APN blog](https://aws.amazon.com/blogs/apn/improving-system-resilience-and-observability-chaos-engineering-with-aws-fis-and-aws-dlt)

### Inferences
- The industry pattern is: open-model (rate-driven) synthetic traffic, realistic scripted journeys including a dedicated single-product flash-sale flow, at 1.0x to 2.0x forecast peak, repeated over many rounds, with fault injection layered on top. Our Tier B test should copy the *shape*: a flash-sale flow on top of baseline, an open arrival-rate model, and a target of at least 1.5x the 50k req/s (~75k req/s) if budget allows, with at least one fault injected (for example killing a Redis replica or adding latency with Toxiproxy).
- We have no production, so shadow tables and testing in production do not apply. Shopify's split between scaled-model and full-scale tests maps onto our laptop-vs-cloud split.
- Shopify's abort switch and "build confidence, not break it" framing differ from our "break it to measure the fix" workflow. Both are valid. Ours is the scaled-model style of exploratory testing.

### Gaps
- Flipkart Big Billion Days, SeatGeek waiting-room load tests, Ticketmaster and Netflix were not researched because of the tool budget. No verdicts from them.
- No primary source found for the 2021 Shopify numbers (50.7M RPM, flash sale using over 20% of compute). They appeared only in a search summary and are omitted as uncited.

## Q4 (Decision 6): Locust vs k6 vs Gatling vs wrk2 for ~50k req/s, and coordinated omission (open vs closed models)

### Takeaway
k6 (open-model arrival-rate executors, documented up to 300k RPS per instance) or wrk2 (constant throughput, HdrHistogram) fit a coordinated-omission-safe 50k req/s test better than Locust. Locust's default model is closed, and `constant_throughput` only caps the rate; it cannot add users to hold it. If we keep Locust for Python familiarity, it needs many processes and its tail latencies must be cross-checked against an open-model tool.

### Cited Findings
- k6 closed model: "VU iterations start only when the last iteration finishes." The docs name the resulting slowdown of load "coordinated omission." The open model uses `constant-arrival-rate` and `ramping-arrival-rate` executors, where "VUs arrive independently of iteration completion." — [k6 docs: open vs closed](https://grafana.com/docs/k6/latest/using-k6/scenarios/concepts/open-vs-closed/)
- One k6 instance "can run 30,000-40,000 simultaneous users", in some cases up to 300,000 HTTP RPS. Keep at least 20% CPU idle, watch the NIC (1 Gbit/s saturation), and tune sysctl/ulimit. — [k6 docs: running large tests](https://grafana.com/docs/k6/latest/testing-guides/running-large-tests/)
- Locust best case, one process on one core (M1 MacBook Pro 2021, Python 3.11): about 16,000 RPS with FastHttpUser and about 4,000 with HttpUser. Run one process per core. Locust logs a warning when CPU-bound. — [Locust docs: increase performance](https://docs.locust.io/en/stable/increase-performance.html)
- Locust's `constant_throughput` runs a task "at most X times per second". Wait time can only constrain throughput, not launch new Users, and it applies per task, not per request. — [Locust docs: writing a locustfile](https://docs.locust.io/en/latest/writing-a-locustfile.html)
- One practitioner write-up reports that under server slowdown, a Locust/VU pool with pacing ran out of users and "quietly stopped being an open model." — [kindatechnical.com](https://kindatechnical.com/performance-engineering/running-load-tests-with-k6-and-locust.html) (secondary; contradicts a Locust-cloud Medium post that calls adaptive pacing a way to simulate open load: [Medium/locust-cloud](https://medium.com/locust-cloud/locusts-and-honey-badgers-closed-vs-open-workload-models-in-load-testing-9f59abfc6d9f))
- Gatling splits `injectOpen` (arrival rate) from `injectClosed` (concurrent users). The two cannot be mixed for one scenario. Using a closed model on an open system introduces bias. — [Gatling docs: injection](https://docs.gatling.io/reference/script/core/injection) (via search summary)
- wrk (the original) "exhibits a strong Coordinated Omission effect". wrk2 produces "a constant throughput load" and "replaces wrk's individual request sample buffers with HdrHistograms." The author says these issues are "extremely common in load generators and in monitoring code." — [wrk2 README (Gil Tene)](https://github.com/giltene/wrk2)

### Inferences
- A flash sale is an *open* system: arrivals don't slow down because checkout is slow; users retry harder. The arrival-rate model is the correct one, which matches Alibaba's RPS mode.
- Capacity arithmetic for 50k req/s. Locust FastHttpUser best case is ~16k RPS per core, so we need at least 4 cores of pure generation and realistically 8–16 once scripts do real work (JSON, auth tokens, polling). k6 documents up to 300k RPS per instance, so one mid-size VM could suffice. These are vendor best-case figures; measure our own.
- Recommendation: k6 with `ramping-arrival-rate` for Tier B, and wrk2 for raw single-endpoint latency. Locust is acceptable for laptop M0–M5 comparisons if every adapter uses the same closed-model settings, since the comparison is relative. Report throughput at fixed latency SLOs, not "max RPS".
- Note for the 500k waiting users: these are mostly long-lived idle connections or pollers, not 500k concurrent requests. Connection count per generator (file descriptors, ephemeral ports) may bind before RPS does. k6's sysctl/ulimit guidance applies.

### Gaps
- I found no official per-machine RPS figure for Gatling, and no official Gatling doc page on coordinated omission.
- No official Locust doc found that addresses coordinated omission directly.

## Q5 (Decision 6): Is laptop-based relative benchmarking valid practice? Same-host generator pitfalls

### Takeaway
**Verdict: mixed.** Running the same harness on the same hardware is endorsed for *relative* comparisons; consistency is the first rule. But co-locating the generator and the system under test on one box is called the most common benchmarking mistake. The skew is not a constant offset: it varies with how the server handles load, so it can reorder adapters, not just shift them. Laptop comparisons are valid only with mitigations, and absolute numbers from them should not be reported.

### Cited Findings
- Mark Nottingham's HTTP benchmark rules (2011-05-18): "test the same time, every time". Don't benchmark "a server on the same box where the load is generated". Use separate hardware on a closed network. Check that "your client box isn't maxed out on CPU". "Publish your results with all of the context of the test." — [mnot.net](https://mnot.net/blog/2011/http_benchmark_rules)
- In the same rules, Nottingham warns that fast servers make it easy to mistake load-generator limits for server capacity. A commenter in the same discussion says VMs are not enough isolation because they also compete for CPU. — [mnot.net](https://mnot.net/blog/2011/http_benchmark_rules); [dev.to comment thread](https://dev.to/brunoborges/comment/1lonm) (secondary)
- An HP Labs study found the client host's CPU and memory became the bottleneck instead of the web server, which distorted results. — [HPL-2010-163](https://cs.uwaterloo.ca/~brecht/courses/854-Experimental-Performance-Evaluation-2018/readings/new/HPL-2010-163.pdf) (via search summary)
- k6 asks for at least 20% idle CPU on the generator; at 100% CPU, "the test will experience throttling limits." — [k6 docs: running large tests](https://grafana.com/docs/k6/latest/testing-guides/running-large-tests/)
- Shopify separates scaled-model tests (a small subset of servers) from full-scale tests on the production fleet, so scaled-down testing is an accepted tier, not a substitute. — [shopify.engineering/scale-performance-testing](https://shopify.engineering/scale-performance-testing)

### Inferences
- Laptop M0–M5 plan, verdict: **supported for relative ranking with mitigations, contradicted for absolute capacity claims.** Mitigations:
  - pin the generator and the SUT (app, Postgres, Redis) to disjoint CPU sets (`taskset`, or Docker `--cpuset-cpus`);
  - cap generator CPU below about 80% and record it;
  - run each adapter at several fixed arrival rates, not "max";
  - repeat runs and report variance;
  - keep power plugged in with the same thermal state;
  - record full context per Nottingham's "publish it all".
- Adapter differences that are large (for example 5x between guarded UPDATE and Redis Lua) will likely survive the laptop noise. Small differences (under about 20%) should not drive ADR decisions until confirmed on the cloud Tier B setup. This threshold is my judgement, not a sourced figure.
- For the cloud Tier B test, run the generators on separate VMs from the SUT, in the same region/AZ (k6 guidance). Verify the generators are not the bottleneck: check CPU and NIC on generator nodes before trusting a ceiling.

### Gaps
- No primary source found on laptop thermal throttling or noisy-neighbour effects on cloud VMs specifically.
- No source found that quantifies how large a relative difference survives same-host co-location. The threshold above is a judgement call.
