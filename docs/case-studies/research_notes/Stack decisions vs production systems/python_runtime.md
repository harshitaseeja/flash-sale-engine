# Async Python runtime for a ~50k req/s waiting-room backend

Scope: whether FastAPI on uvicorn, SQLAlchemy 2.0 Core with asyncpg, and redis-py asyncio is a sound runtime for a flash-sale or waiting-room backend at about 50k req/s peak. Most of that traffic is trivial queue-status polls that read Redis. A small number of requests are correctness-critical DB writes. Research date: 2026-12-06.

**Overall verdict: MIXED, leaning SUPPORTED** for this workload at this scale.
- The reference systems do not put the polling hot path in Python. Most of them do not put it in any application language at all. It lives at the edge (Nginx/Lua, Workers, Fastly Compute) or in serverless functions.
- 50k trivial req/s is within reach of horizontally scaled async Python: roughly 10 to 25 worker processes, by inference from the benchmarks below.
- Python becomes the hard blocker only under the conditions listed in the inferences of section 3 and section 4.

## 1. What runtimes do the reference systems use for their hot paths?

### Takeaway
None of the reference waiting rooms or flash-sale systems runs its queue hot path on a Python app server.
- Shopify, Cloudflare and SeatGeek push queueing to the edge or CDN layer.
- AWS uses serverless functions.
- Alibaba is Java.

The common thread is "move the hot path off the origin app", not "pick a faster language".

### Cited Findings
- **Shopify (app in Ruby, queue at the edge):**
  - Shopify built its checkout throttle and queue page in Nginx with OpenResty's Lua module at the load-balancer tier, not in the Ruby app. Queue position is computed statelessly by each load balancer from a timestamp in a signed cookie. — [Shopify Engineering, "Surviving Flashes of High-Write Traffic Using Scriptable Load Balancers" Part I](https://shopify.engineering/surviving-flashes-of-high-write-traffic-using-scriptable-load-balancers-part-i), [Part II](https://shopify.engineering/surviving-flashes-of-high-write-traffic-using-scriptable-load-balancers-part-ii)
  - The first version polled checkout at random and produced waits of up to about 40 minutes. The stateless fair-queue version fixed this. — same Shopify posts (via search summary)
  - Stated rationale for doing it at the LB tier: it was not financially sound to keep peak capacity permanently provisioned. — [Emil Stolarsky, SREcon16 Europe](https://usenix.org/conference/srecon16europe/program/presentation/stolarsky); [SREcon17 Europe](https://www.usenix.org/conference/srecon17europe/program/presentation/stolarsky)
- **Cloudflare Waiting Room (Workers and Durable Objects):**
  - Built on Workers. The post says it "runs on every server in Cloudflare's network." State aggregation and admission counters use Durable Objects.
  - Rationale: decisions at the edge add no significant latency, while central state "can add significant latency to each request."
  - In-datacenter counter calls take under 10 ms. Global "Anywhere" counter calls take about 60 to 70 ms.
  - Post dated 2023-09-20. No req/s figures are published. — [Cloudflare blog, "How Waiting Room queues"](https://blog.cloudflare.com/how-waiting-room-queues/)
- **SeatGeek ("Vroom"):**
  - The first gatekeeper ran on Fastly Compute@Edge. The backend runs on AWS Lambda and DynamoDB, replacing a third-party product that lacked customization. — [AWS Architecture Blog, "Build a Virtual Waiting Room with Amazon DynamoDB and AWS Lambda at SeatGeek" (2021-07)](https://aws.amazon.com/blogs/architecture/build-a-virtual-waiting-room-with-amazon-dynamodb-and-aws-lambda-at-seatgeek/)
  - QCon London slides use "Vroom" and describe Blockade and Throttle states. — [QCon London slides](https://archive.qconlondon.com/system/files/presentation-slides/qcon_london_seatgeek.pdf)
  - I found no source naming SeatGeek's Lambda language.
- **AWS Virtual Waiting Room on AWS (solution):**
  - The repo's build prerequisites are Python 3.x, Poetry and requirements.txt, so Python Lambdas are likely.
  - The repo is now archived and deprecated ("will not be receiving any additional features or updates").
  - The README states no throughput numbers. — [GitHub aws-solutions/virtual-waiting-room-on-aws](https://github.com/aws-solutions/virtual-waiting-room-on-aws)
- **Alibaba 11.11 (Java):**
  - The trading platform is built on Java SPI extension points, with more than 500 SPIs. Reported peak: 325,000 transactions/s in 2017. — [Alibaba, "Developing a Trading Platform that Processes 325,000 Transactions per Second"](https://102.alibaba.com/detail?id=62)
  - Middleware HSF, Notify and TDDL. MetaQ is a Java queue. — [Aliyun developer article](https://developer.aliyun.com/article/159566)
  - Peak was 583,000 order creations/s in 2020. — [Alibaba Cloud Double 11 page](https://intl.aliyun.com/customers/double-11)
- **Flipkart Big Billion Days:**
  - Flipkart says it handles 1.5M req/s at sale open. — [Flipkart Stories Q&A with Jeyandran Venugopal](https://stories.flipkart.com/innovation-customer-first-qna-jeyandran-venugopal)
  - Moving the Connekt platform to Akka (JVM) raised per-instance throughput from 500 to 10,000 req/s. — [Lightbend case study](https://www.lightbend.com/case-studies/flipkart-reduces-infrastructure-by-75-percent-and-conneckts-with-70-million-shoppers-using-reactive-microservices) (vendor source)
  - The Aerospike figure of about 90M QPS is a DB-layer number, not HTTP. — [Aerospike blog](https://aerospike.com/blog/flipkart-journey-90-million-qps)

### Inferences
- The industry pattern for the "trivial poll at massive QPS" path is to answer it from the edge or a cache using signed tokens or cookies, so origin language matters little.
- At our 50k req/s target the origin can plausibly serve polls directly. If it couldn't, the industry-standard escape hatch is architectural: edge or CDN caching, signed-cookie queue positions, and longer poll intervals. A language rewrite is not the usual fix.
- Alibaba's and Flipkart's JVM stacks reflect their 10x to 1000x larger scale and their 2010s-era organizational history. They say nothing direct about Python's suitability at 50k req/s.

### Gaps
- No primary source found for:
  - Ticketmaster's waiting-room or Verified Fan runtime language.
  - Queue-it's implementation language.
  - SeatGeek's Lambda language.
  - Flipkart's official backend language breakdown. The DEV Community claim of "Java/Spring Boot, Node.js, Python" is unverified.
- No explicit "why we chose language X for the queue" rationale was found in any reference system. The rationales are about tier (edge vs origin), not language.

## 2. High-traffic Python shops, and who moved hot paths off Python

### Takeaway
Large Python shops (Instagram/Meta, Dropbox, Reddit) scaled Python horizontally for years. Several later moved specific performance-critical or reliability-critical services to Go. The usual stated reasons are concurrency and execution speed (Dropbox) or reliability and ownership of a legacy service (Reddit). Python remains common for ML and API services at Microsoft, Uber and Netflix via FastAPI, but those are not flash-sale hot paths.

### Cited Findings
- **Dropbox (2014-07-01):** Dropbox moved "performance-critical backends from Python to Go" "to leverage better concurrency support and faster execution speed." The post also credits Python for fast iteration. — [dropbox.tech, "Open sourcing our Go libraries"](https://dropbox.tech/infrastructure/open-sourcing-our-go-libraries)
- **Dropbox, Pyston (2017):** Dropbox dropped Pyston, its JIT Python project. Coverage says it was shifting performance-sensitive code to languages like Go. — [InfoWorld](https://www.infoworld.com/article/3162800/dropbox-pulls-the-plug-on-faster-python-project.html)
- **Reddit (2024 to 2025):**
  - Reddit migrated its comments backend from a legacy Python service to a Go microservice to improve performance and reliability. — [InfoQ, Nov 2025](https://www.infoq.com/news/2025/11/reddit-comments-go-migration)
  - Secondary summary: the legacy service had recurring reliability and performance issues and fragmented ownership. — [ByteByteGo](https://blog.bytebytego.com/p/how-reddit-migrated-comments-functionality)
  - Notable lesson: the Python ORM had hidden query optimizations, so the naive Go port put unexpected load on Postgres. — same ByteByteGo summary
  - The "latency cut in half" headline is from a secondary aggregator. Unverified.
- **Instagram (Django):**
  - Instagram scaled Django/Python with uwsgi tuning, efficiency tooling and CPU-instruction metrics. — [Instagram Engineering, "Web Service Efficiency at Instagram with Python"](https://instagram-engineering.com/web-service-efficiency-at-instagram-with-python-4976d078e366); [QCon SF 2016 slides](https://qconsf.com/sf2016/system/files/presentation-slides/scaling_instagram_infrastructure_-_qcon_sf_2016.pdf)
  - Meta built Cinder, a performance fork of CPython with a JIT, inline caching and eager coroutine evaluation. Results were mixed: 4x on richards, worse on some other benchmarks. — [Python Language Summit 2021 writeup](https://pyfound.blogspot.com/2021/05/the-2021-python-language-summit-cpython.html); [PyCon 2021 talk](https://pycon-archive.python.org/2021/schedule/presentation/76/)
- **FastAPI in industry:** the FastAPI README carries these testimonials. — [FastAPI README](https://github.com/fastapi/fastapi)
  - Microsoft: Kabir Khan said "I'm using FastAPI a ton these days", for ML services.
  - Uber: FastAPI is used for a prediction REST server.
  - Netflix: the Dispatch crisis-management framework is built on FastAPI.

### Inferences
- The migrations share a pattern: companies used Python at scale for years and migrated selectively once a specific service's CPU cost or reliability became the bottleneck. They did not abandon Python wholesale. That fits CLAUDE.md's "build naive, measure, fix" approach.
- The Reddit ORM lesson cuts the other way too. Our correctness-critical writes should use explicit SQL (SQLAlchemy Core), so the query plan is visible and portable.
- I found no case where a flash-sale or waiting-room system was moved off Python specifically. The evidence is general-purpose.

### Gaps
- Not researched due to budget: Uber's early Python-to-Go move, Bloomberg's Python services, and Netflix's broader Python use. I found no primary source with req/s figures for any Python production service.
- Reddit's original engineering post (with numbers) was not located. Only InfoQ and ByteByteGo summaries were found.

## 3. Throughput per core for trivial endpoints (uvicorn, Granian, FastAPI, Starlette, Litestar)

### Takeaway
On a raw ASGI hello-world-class endpoint, a single uvicorn+httptools worker does about 50k req/s, and Granian about 125k req/s. That is the server ceiling with no framework or Redis call. Once a handler does around 1 ms of real Python work, all servers converge at about 4 to 5k req/s per worker. Framework overhead, JSON serialization, middleware and the Redis round-trip dominate, not the server.

### Cited Findings
- **Granian maintainers' benchmark** (run 2026-08-05; AMD Ryzen 7 5700X, 16 CPUs; Python 3.13; 1 worker; raw ASGI app, no framework):

  10KB GET at 128 connections:

  | Server | req/s | Avg latency | Max latency |
  |---|---|---|---|
  | Granian ASGI | 125,539 | 1.0 ms | 59 ms |
  | Uvicorn httptools | 51,051 | 2.5 ms | 124 ms |
  | Gunicorn ASGI | 34,532 | — | — |
  | Uvicorn h11 | 14,501 | — | — |
  | Hypercorn | 9,318 | — | — |

  Streamed POST echo: Granian 63,181 vs uvicorn-httptools 50,665 req/s.

  Source: [Granian benchmarks/vs.md](https://github.com/emmett-framework/granian/blob/master/benchmarks/vs.md)
- **Earlier Granian run** (July 2024, GitHub Actions, 4 CPUs): Granian 43.3k vs uvicorn-httptools 37.1k req/s, so the gap depends on hardware and version. — [Granian vs.md history, via search summary](https://github.com/emmett-framework/granian/blob/master/benchmarks/vs.md)
- **Third-party test** with about 1 ms of Python work per request: Granian, uvicorn and Hypercorn all land at 4,000 to 4,700 req/s. Granian's advantage is mainly memory on free-threaded Python. — [Python in Plain English (member article, third-party)](https://python.plainenglish.io/granian-hits-65-mib-on-free-threaded-python-3-15-while-uvicorn-and-hypercorn-fork-10-processes-5b76ee6a4eb8)
- **TechEmpower:**
  - Round 23 was published around 2025-02/03. Results: [tfb-status Round 23](https://tfb-status.techempower.com/results/91a66052-9d86-446c-b31a-eadbd669ed08). [TechEmpower Round 23 tag](https://www.techempower.com/blog/tag/round-23/)
  - Round 23 numbers are not directly comparable to earlier rounds after a hardware change. — same tag page and [GitHub issue #9589](https://github.com/TechEmpower/FrameworkBenchmarks/issues/9589)
  - A third-party compilation puts Django at about 32.6k RPS on Fortunes. — [DEV Community](https://dev.to/tuananhpham/popular-backend-frameworks-performance-benchmark-1bkh)
- **FastAPI's own claim:** the README calls it "on par with NodeJS and Go" and cites TechEmpower, where FastAPI sits below only Starlette and Uvicorn among Python entries. This is marketing language. TechEmpower's top Go and Rust entries are far ahead. — [FastAPI README](https://github.com/fastapi/fastapi)

### Inferences
These are back-of-envelope estimates and must be validated by our own load test.
- **Polls:** a FastAPI handler doing one Redis GET plus Pydantic serialization is likely in the low thousands to about 10k req/s per worker process. That is well under uvicorn's 51k raw ceiling, which already includes HTTP parsing. At that rate 50k req/s needs about 5 to 25 worker processes, so 1 to 3 modest multi-core VMs or pods. This is horizontally trivial, but expect a CPU and cost bill several times higher than Go or Rust.
- **Cheaper alternatives:** dropping FastAPI's validation layer for the poll endpoint (plain Starlette response, orjson) or switching the server to Granian are cheap, measurable optimizations. Neither requires changing language.
- **Hard blocker condition 1:** if the measured cost per req/s on Python is more than about 5 to 10x a Go prototype and infrastructure cost matters at our scale, the poll endpoint is the place to rewrite. The same goes for pushing polls to the edge. The transactional write path has low volume and does not need a rewrite.
- **Caveat:** most of the numbers above come from Granian's maintainers or single blog authors. Hardware, Python version and concurrency differ across runs. Treat them as orders of magnitude.

### Gaps
- No maintainer-published per-core numbers were found for FastAPI, Starlette or Litestar specifically on the 2026 stack. Litestar's benchmark page was not fetched.
- I did not extract exact TechEmpower Round 23 plaintext or JSON numbers for FastAPI or uvicorn. The results page is JS-rendered and was not fetched.

## 4. Async Python pitfalls in production

### Takeaway
The dominant failure mode is a single blocking call that freezes the whole event loop. Examples: a sync driver, logging handler, `time.sleep`, or CPU-heavy work such as JSON or crypto on large payloads. The symptom is latency exploding while concurrency stays flat. Published material is mostly first-person blog accounts, not formal company postmortems.

### Cited Findings
- **`time.sleep` in an async FastAPI handler:** it stalled checkout for 11 minutes, and the health endpoint on the same pod died too. — [Python in Plain English](https://python.plainenglish.io/python-time-sleep-in-an-async-fastapi-handler-froze-checkout-for-11-minutes-25ef9f168e95) (anecdotal)
- **Hidden sync libraries:** a supposedly async DB driver, a logging library, a metrics client and an auth library all blocked the loop. — [Python in Plain English, "Async Python Almost Destroyed Our API"](https://python.plainenglish.io/async-python-almost-destroyed-our-api-heres-what-we-learned-c0087d564f7c) (anecdotal)
- **`def` vs `async def`:** one blocking call inside an `async def` FastAPI route freezes every request on that worker. A sync `def` route runs in the threadpool instead. — [DEV Community](https://dev.to/r9v/one-blocking-call-freezes-every-request-fastapis-def-vs-async-def-52lh)
- **Detection:** measure event-loop lag with a watchdog coroutine and alert on sustained lag. Mergify describes this approach in production. — [Mergify blog](https://mergify.com/blog/detecting-blocking-tasks-in-asyncio-by-measuring-event-loop-latency)
  - New Relic's Python agent has built-in event-loop diagnostics. — [New Relic docs](https://docs.newrelic.com/docs/apm/agents/python-agent/supported-features/python-event-loop-diagnostics.md)
  - Another technique is runtime detection with stack traces. — [deepankarm.github.io](https://deepankarm.github.io/posts/detecting-event-loop-blocking-in-asyncio)
- **CPU-bound code** in async web apps degrades all concurrent requests. — [Medium, Dor Indivo](https://medium.com/@DorIndivo/overcoming-performance-bottlenecks-with-async-python-a-deep-dive-into-cpu-bound-code-b604a400255a)
- **Healthy p99 hiding collapse:** p99 can look healthy while the async runtime is saturating. — [DEV Community](https://dev.to/priyanshu-systems/why-healthy-p99-latency-can-hide-async-runtime-collapse-in-python-1ibm)

### Inferences
- For our design, implied mitigations are:
  - asyncio debug or slow-callback logging in tests.
  - An event-loop-lag metric exported to Grafana.
  - A lint or review rule against sync I/O in `async def`.
  - Strict timeouts on Redis and asyncpg calls.
  - Bounded pools, with pool exhaustion surfacing as fast 503s rather than hangs.
- Pool sizing itself is out of scope (another researcher covers it).
- The GIL matters only for CPU work. The poll path is I/O-bound, so multi-process workers (uvicorn `--workers` or Granian workers) are the standard scaling model. The GIL is not a blocker at 50k req/s if we scale out processes.
- **Hard blocker condition 2:** if the hot path ever needs meaningful per-request CPU, Python's per-core cost and loop-blocking risk become a real liability. Examples: signing or verifying JWT or HMAC on every poll at high rates, or heavy JSON work. Signed-token verification is exactly what Shopify and Cloudflare do on every request. Measure crypto cost per poll early.

### Gaps
- I found no formal, company-published postmortem (with timeline and root cause) about asyncio event-loop blocking at a well-known company. The evidence is practitioner blogs.

## 5. Python version status (late 2026) and free-threading

### Takeaway
- **Python 3.14** (released 2025-10-07) has had more than a year of patch releases and is the mature choice.
- **Python 3.15** final shipped 2026-10-09, and every library in our stack already ships cp315 wheels. 3.15 is viable but only about 2 months old.
- **Free-threading** became officially supported (still optional) in 3.14 via PEP 779. It is largely irrelevant to an I/O-bound asyncio service scaled with processes.

### Cited Findings
- **Python 3.14:**
  - 3.14.0 shipped 2025-10-07, with "PEP 779: Free-threaded Python is officially supported" as a release highlight. — [@IT (ITmedia) article](https://atmarkit.itmedia.co.jp/ait/articles/2510/09/news014.html)
  - The Steering Council approved PEP 779, removing the "experimental" tag. Phase II means supported but optional. Phase III (default build) is undecided and depends on ecosystem readiness. — [PEP 779](https://peps.python.org/pep-0779/); [discuss.python.org thread](https://discuss.python.org/t/pep-779-criteria-for-supported-status-for-free-threaded-python/84319)
- **Python 3.15:**
  - 3.15.0 final was released 2026-10-09. PEP 790 had scheduled 2026-10-01, and the release slipped over lazy-import release blockers.
  - Headline features: PEP 810 (explicit lazy imports), PEP 814 (frozendict), and an experimental JIT.
  - Sources: [python.org 3.15.0 release page](https://python.org/downloads/release/python-3150/); [What's New in 3.15](https://docs.python.org/3.15/whatsnew/3.15.html); [PEP 790](https://peps.python.org/pep-0790/); [discuss.python.org announcement](https://discuss.python.org/t/python-3-15-0-final-is-here/109415); [Phoronix](https://phoronix.com/news/Python-3.15-Released)
- **Wheel support, from the PyPI JSON API queried 2026-12-06:** every package ships 3.14 and 3.15 support. Sources: [pypi.org/pypi/&lt;pkg&gt;/json](https://pypi.org/pypi/asyncpg/json)

  | Package | Latest version | Uploaded | 3.14 / 3.15 support |
  |---|---|---|---|
  | uvloop | 0.23.0 | 2026-10-01 | cp313, cp314, cp315 wheels |
  | asyncpg | 0.32.0 | 2026-10-06 | cp313, cp314, cp315 wheels |
  | pydantic-core | 2.50.5 | 2026-11-19 | cp313, cp314, cp315 wheels |
  | httptools | 0.9.0 | 2026-10-09 | cp313, cp314, cp315 wheels |
  | SQLAlchemy | 2.1.10 | 2026-12-04 | cp313, cp314, cp315 wheels plus a pure wheel |
  | granian | 2.8.10 | 2026-12-03 | cp313, cp314, cp315 wheels |
  | redis-py | 8.2.0 | 2026-11-23 | pure-Python py3 wheel, classifiers list 3.14 and 3.15 |
  | uvicorn | 0.55.0 | 2026-11-28 | pure-Python py3 wheel, classifiers list 3.14 and 3.15 |

  Notes on the table:
  - uvloop's classifiers list only up to 3.13, but the wheels exist.
  - asyncpg's classifiers say "Free Threading :: 2 - Beta". So does Granian's.
- **asyncpg** added Python 3.14 support plus experimental subinterpreter and free-threading support in PR #1279 (merged 2025-10-21, shipped in v0.31.0). — [asyncpg PR #1279](https://github.com/MagicStack/asyncpg/pull/1279)
- **Ecosystem readiness for free-threading:** at one point, only 128 of 360 top packages with C extensions shipped free-threaded wheels. — [psutil blog](https://psutil.readthedocs.io/latest/blog/2025/wheels-for-free-threaded-python.html)

### Inferences
- **Recommendation:** pin 3.14 (latest patch) as the production target for reproducibility and the widest battle-testing. Run CI on 3.15 as well. Moving to 3.15 is low-risk once a couple of point releases land, since all the deps already ship cp315 wheels.
- **Free-threaded build:**
  - It doesn't help this design. asyncio concurrency is single-threaded per loop, and we scale with processes.
  - Its main win for us would be memory: threads instead of forked processes, as in the Granian free-threaded memory result.
  - Ecosystem support is still "beta" for asyncpg, so it isn't worth the risk for the correctness-critical path.
  - It is not a reason to choose or reject Python.
- The uvloop classifier lag is cosmetic, but verify `uvloop` actually installs from wheels in our container build.

### Gaps
- I did not verify which of these packages publish cp314t or cp315t (free-threaded) wheels specifically. My tag extraction collapsed "t" variants into the base tag.
- I did not fetch the latest 3.14.x patch number or the PEP 745 page.
