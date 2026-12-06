"""Chaos, as a property (M6): random buyers, payments (every gateway behaviour), cancellations,
time jumps, sweeps, and random injected faults (lost answers, crashes before/after Inventory
calls), against real Postgres + Redis + the mock gateway.

After EVERY step: Inventory's books balance and nothing is oversold.
At the end of every run, once faults clear and the sweeper settles: reconciliation is clean,
every captured payment has an order and vice versa, and nothing is left authorised.
"""

import asyncio
import contextlib
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule, run_state_machine_as_test
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from flashsale.admission.adapters.redis_client import make_redis
from flashsale.admission.adapters.redis_store import RedisQueueStore
from flashsale.admission.application.facade import AdmissionFacade
from flashsale.checkout.adapters.postgres import PostgresReservationStore
from flashsale.checkout.application.facade import CheckoutFacade
from flashsale.drop.adapters.postgres import PostgresDropStore
from flashsale.drop.application.facade import DropConfig, DropFacade
from flashsale.inventory.adapters.postgres_sharded import ShardedPostgresLedger
from flashsale.inventory.application.facade import InventoryFacade
from flashsale.payments.adapters.http_gateway import HttpPaymentGateway
from flashsale.payments.adapters.mock_gateway_app import create_app as gateway_app
from flashsale.shared.clock import FakeClock
from flashsale.shared.signed import sign
from tests.conftest import truncate_all
from tests.support.faults import FaultyGateway, FaultyLedger, InjectedCrash

pytestmark = pytest.mark.integration

PLATFORM = b"p" * 32
TOTAL = 3
METHODS = ["tok_card", "tok_upi", "tok_bank", "tok_decline", "tok_slow", "tok_capture_fail"]
GATEWAY_FAULTS = ["authorize", "status", "capture", "void", "refund"]
LEDGER_FAULTS = ["commit", "release", "revert"]


def test_checkout_survives_random_faults(pg_url: str, redis_url: str) -> None:
    with asyncio.Runner() as runner:

        def run[T](coro: Coroutine[Any, Any, T]) -> T:
            return runner.run(coro)

        engine = create_async_engine(pg_url, pool_size=4, max_overflow=0)
        redis = make_redis(redis_url, 10)

        class Chaos(RuleBasedStateMachine):
            def __init__(self) -> None:
                super().__init__()
                run(truncate_all(engine))
                # A fresh gateway per example, so each run's money check sees only its payments.
                self.gateway_http = httpx.AsyncClient(
                    transport=httpx.ASGITransport(gateway_app()), base_url="http://gw"
                )
                self.clock = FakeClock(datetime.now(UTC).replace(microsecond=0))
                self.ledger = FaultyLedger(ShardedPostgresLedger(engine, self.clock, shards=2))
                self.inventory = InventoryFacade(self.ledger)
                self.gateway = FaultyGateway(HttpPaymentGateway(self.gateway_http, timeout_s=0.2))
                drops = DropFacade(PostgresDropStore(engine), self.clock)
                drop = run(
                    drops.create(
                        uuid4(),
                        DropConfig(
                            name="d",
                            total_units=TOTAL,
                            starts_at=self.clock.now() + timedelta(minutes=1),
                            unit_price_minor=100_00,
                            max_units_per_order=2,
                            max_units_per_buyer=2,
                            details_minutes=2,
                            payment_minutes=3,
                            pow_bits=0,
                        ),
                    )
                )
                self.drop_id = drop.drop_id
                run(self.inventory.create_pool(self.drop_id, TOTAL))
                self.checkout = CheckoutFacade(
                    PostgresReservationStore(engine),
                    self.inventory,
                    AdmissionFacade(RedisQueueStore(redis), self.clock, PLATFORM),
                    drops,
                    self.gateway,
                    self.clock,
                )
                self.buyers = [uuid4() for _ in range(5)]
                self.reservations: list[tuple[UUID, UUID]] = []

            def _calm(self, coro: Coroutine[Any, Any, object]) -> None:
                """Run a call; an injected crash means "the process died here", nothing more."""
                with contextlib.suppress(InjectedCrash):
                    run(coro)

            @rule(buyer=st.integers(0, 4), qty=st.integers(1, 2))
            def start(self, buyer: int, qty: int) -> None:
                b = self.buyers[buyer]
                exp = int(self.clock.now().timestamp()) + 120
                token = sign({"d": str(self.drop_id), "b": str(b), "u": 2, "exp": exp}, PLATFORM)
                try:
                    r = run(self.checkout.start(token, qty, f"k-{uuid4()}"))
                    self.reservations.append((r.reservation_id, b))
                except InjectedCrash:
                    pass
                except Exception as e:  # business answers, not failures
                    assert type(e).__name__ in {
                        "SoldOut",
                        "ActiveReservationExists",
                        "BuyerLimitExceeded",
                    }, repr(e)

            @rule(data=st.data(), method=st.sampled_from(METHODS))
            def pay(self, data: st.DataObject, method: str) -> None:
                if not self.reservations:
                    return
                rid, b = data.draw(st.sampled_from(self.reservations))
                try:
                    run(self.checkout.pay(rid, b, method, f"p-{uuid4()}"))
                except InjectedCrash:
                    pass
                except Exception as e:  # e.g. paying a released reservation
                    assert type(e).__name__ in {"IllegalTransition", "ConcurrentUpdate"}, repr(e)

            @rule(data=st.data())
            def cancel(self, data: st.DataObject) -> None:
                if not self.reservations:
                    return
                rid, b = data.draw(st.sampled_from(self.reservations))
                try:
                    run(self.checkout.cancel(rid, b))
                except InjectedCrash:
                    pass
                except Exception as e:
                    assert type(e).__name__ == "IllegalTransition", repr(e)

            @rule(data=st.data(), method=st.sampled_from(["tok_card", "tok_upi", "tok_bank"]))
            def pay_but_lose_the_answer(self, data: st.DataObject, method: str) -> None:
                """The payment succeeds at the gateway, but neither the answer nor a status query
                gets through: the path to late successes, lost holds and voids. (A first version
                of this test without this rule PASSED with voids deliberately disabled.)"""
                if not self.reservations:
                    return
                rid, b = data.draw(st.sampled_from(self.reservations))
                saved = self.gateway.unknown
                self.gateway.unknown = {"authorize", "status"}
                try:
                    run(self.checkout.pay(rid, b, method, f"p-{uuid4()}"))
                except InjectedCrash:
                    pass
                except Exception as e:
                    assert type(e).__name__ in {"IllegalTransition", "ConcurrentUpdate"}, repr(e)
                finally:
                    self.gateway.unknown = saved

            @rule(seconds=st.integers(1, 900))  # up to past a whole lease (X + Y + grace = 7 min)
            def time_passes(self, seconds: int) -> None:
                self.clock.advance(timedelta(seconds=seconds))

            @rule()
            def sweep(self) -> None:
                self._calm(self.checkout.sweep_once())

            @rule(
                g=st.sets(st.sampled_from(GATEWAY_FAULTS)),
                c=st.sets(st.sampled_from(LEDGER_FAULTS)),
                after=st.booleans(),
            )
            def faults(self, g: set[str], c: set[str], after: bool) -> None:
                self.gateway.unknown = g
                self.ledger.crash, self.ledger.crash_after = (set(), c) if after else (c, set())

            @invariant()
            def books_balance(self) -> None:
                audit = run(self.inventory.audit(self.drop_id))
                assert audit.problems == [], audit.problems
                assert audit.oversold_by == 0

            def teardown(self) -> None:
                # Faults clear; every deadline and lease passes; the sweeper settles.
                self.gateway.unknown = set()
                self.ledger.crash = self.ledger.crash_after = set()
                self.clock.advance(timedelta(minutes=15))
                for _ in range(4):
                    run(self.checkout.sweep_once())
                assert run(self.checkout.reconcile(self.drop_id)) == []
                payments = run(self.gateway_http.get("/v1/payments")).json()
                captured = sum(p["status"] == "captured" for p in payments)
                orders = run(self._orders())
                run(self.gateway_http.aclose())
                assert captured == orders, (captured, orders, payments)
                assert not [p for p in payments if p["status"] == "authorized"], payments

            async def _orders(self) -> int:
                async with engine.connect() as conn:
                    return int(
                        await conn.scalar(
                            text(
                                "SELECT count(*) FROM checkout.reservations WHERE drop_id = :d"
                                " AND state = 'confirmed'"
                            ),
                            {"d": self.drop_id},
                        )
                    )

        try:
            run_state_machine_as_test(
                Chaos,
                settings=settings(
                    max_examples=60,
                    stateful_step_count=40,
                    deadline=None,
                    suppress_health_check=[HealthCheck.too_slow],
                ),
            )
        finally:
            run(redis.aclose())
            run(engine.dispose())
