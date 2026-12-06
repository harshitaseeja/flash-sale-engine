"""Admission's public API (ADR-0013, ADR-0014).

Buyer-facing: `join` (with a merchant-vouched buyer token) → a signed queue ticket; `counter` → the
cacheable serving view; `admit` (with the ticket) → a signed admission token once it's their turn.
For Checkout (M4): `verify_admission` and `consume`. For the outbox relay: `on_*` event handlers
(idempotent: delivery is at least once).
"""

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from flashsale.admission.application.ports import Counter, DropSettings, QueueStore
from flashsale.admission.domain.policy import AdmissionState, poll_after_ms
from flashsale.admission.domain.pow import is_solution, subject_of
from flashsale.shared.clock import Clock
from flashsale.shared.signed import InvalidToken, sign, verify

TICKET_TTL_S = 6 * 3600  # a queue ticket outlives any realistic wait
ADMISSION_TTL_S = 120  # time to start checkout once admitted (ADR-0014 §5)
BUYER_TOKEN_MAX_TTL_S = 15 * 60  # ADR-0013

__all__ = [
    "AdmissionFacade",
    "AdmissionPass",
    "AdmissionState",
    "Counter",
    "InvalidToken",
    "NotYourTurn",
    "Paused",
    "PowRequired",
    "SoldOut",
    "TurnExpired",
    "UnknownDrop",
]


class UnknownDrop(LookupError):
    pass


class NotYourTurn(Exception):
    def __init__(self, position: int, serving: int) -> None:
        super().__init__(f"position {position}, now serving {serving}")
        self.position, self.serving = position, serving


class SoldOut(Exception):
    pass


class TurnExpired(Exception):
    """The buyer's invitation lapsed and every remaining unit is spoken for (for now)."""


class Paused(Exception):
    pass


class PowRequired(Exception):
    """Missing or wrong proof-of-work for this drop (ADR-0017). Fetch /challenge and solve."""


@dataclass(frozen=True)
class Challenge:
    seed: str
    bits: int
    expires_in_s: int


@dataclass(frozen=True)
class JoinResult:
    position: int | None  # None: in the pre-queue until the T0 shuffle
    ticket: str | None
    poll_after_ms: int


@dataclass(frozen=True)
class AdmissionGrant:
    token: str
    expires_at_s: int


@dataclass(frozen=True)
class AdmissionPass:
    """What Checkout learns from a valid admission token."""

    drop_id: UUID
    buyer_id: UUID
    max_units: int


def buyer_id_for(merchant_id: UUID, buyer_ref: str) -> UUID:
    """Stable, opaque, per-merchant buyer identity (ADR-0013)."""
    return uuid.uuid5(merchant_id, buyer_ref)


@dataclass(frozen=True)
class AdmissionFacade:
    store: QueueStore
    clock: Clock
    platform_secret: bytes

    def _now_s(self) -> float:
        return self.clock.now().timestamp()

    def _now_ms(self) -> int:
        return int(self._now_s() * 1000)

    # --- buyer-facing ----------------------------------------------------------------------

    def _seed(self, drop_id: UUID, minute: int) -> str:
        msg = f"pow:{drop_id}:{minute}".encode()
        return hmac.new(self.platform_secret, msg, hashlib.sha256).hexdigest()[:32]

    async def challenge(self, drop_id: UUID) -> Challenge:
        """The current proof-of-work seed for a drop (rotates every minute; ADR-0017)."""
        settings = await self.store.settings(drop_id)
        if settings is None:
            raise UnknownDrop(drop_id)
        now = self._now_s()
        minute = int(now // 60)
        return Challenge(self._seed(drop_id, minute), settings.pow_bits, 60 - int(now % 60))

    def _pow_ok(self, drop_id: UUID, buyer_token: str, nonce: str | None, bits: int) -> bool:
        if bits <= 0:
            return True
        if nonce is None:
            return False
        minute = int(self._now_s() // 60)
        subject = subject_of(buyer_token)
        # Accept this minute's seed and the previous one: a solve may straddle the rotation.
        return any(
            is_solution(self._seed(drop_id, m), subject, nonce, bits) for m in (minute, minute - 1)
        )

    async def join(
        self, drop_id: UUID, buyer_token: str, pow_nonce: str | None = None
    ) -> JoinResult:
        settings = await self.store.settings(drop_id)
        if settings is None:
            raise UnknownDrop(drop_id)
        if not self._pow_ok(drop_id, buyer_token, pow_nonce, settings.pow_bits):
            raise PowRequired
        secret = await self.store.merchant_secret(settings.merchant_id)
        if secret is None:
            raise InvalidToken
        claims = verify(buyer_token, secret, self._now_s())
        if (
            claims.get("m") != str(settings.merchant_id)
            or not isinstance(claims.get("b"), str)
            or claims["exp"] - self._now_s() > BUYER_TOKEN_MAX_TTL_S
        ):
            raise InvalidToken
        buyer_id = buyer_id_for(settings.merchant_id, claims["b"])
        # The random draw that makes the pre-queue a fair lottery happens here, server-side, with
        # an unpredictable source; 52 bits fit a Redis score (a double) exactly.
        joined = await self.store.join(drop_id, buyer_id, secrets.randbits(52))
        if joined is None:
            raise UnknownDrop(drop_id)
        if joined.position is None:
            wait_ms = max(1_000, settings.starts_at_ms - self._now_ms())
            return JoinResult(None, None, min(wait_ms, 20_000))
        ticket = sign(
            {
                "d": str(drop_id),
                "b": str(buyer_id),
                "pos": joined.position,
                "exp": int(self._now_s()) + TICKET_TTL_S,
            },
            self.platform_secret,
        )
        counter = await self.store.counter(drop_id)
        serving = counter.serving if counter else 0
        rate = settings.release_rate_per_s
        return JoinResult(joined.position, ticket, poll_after_ms(joined.position, serving, rate))

    async def counter(self, drop_id: UUID) -> Counter:
        if (c := await self.store.counter(drop_id)) is None:
            raise UnknownDrop(drop_id)
        return c

    async def admit(self, drop_id: UUID, ticket: str) -> AdmissionGrant:
        claims = verify(ticket, self.platform_secret, self._now_s())
        if claims.get("d") != str(drop_id):
            raise InvalidToken
        buyer_id, position = UUID(claims["b"]), int(claims["pos"])
        settings = await self.store.settings(drop_id)
        counter = await self.store.counter(drop_id)
        if settings is None or counter is None:
            raise UnknownDrop(drop_id)
        # The browser's own comparison is only a hint; this is the real check (ADR-0014 §6).
        if counter.state is AdmissionState.SOLD_OUT:
            raise SoldOut
        if counter.state is AdmissionState.PAUSED or await self.store.paused_everywhere():
            raise Paused  # the abort switch takes effect at once, not on the next tick
        now_ms = self._now_ms()
        expires_ms = await self.store.admit(
            drop_id, buyer_id, position, now_ms + ADMISSION_TTL_S * 1000, now_ms
        )
        if expires_ms == -1:
            raise NotYourTurn(position, counter.serving)
        if expires_ms == -2:
            raise TurnExpired
        expires_s = expires_ms // 1000
        token = sign(
            {
                "d": str(drop_id),
                "b": str(buyer_id),
                "u": settings.max_units_per_order,
                "exp": expires_s,
            },
            self.platform_secret,
        )  # same claims → same token on a repeated admit (idempotent)
        return AdmissionGrant(token, expires_s)

    # --- operations -------------------------------------------------------------------------

    async def abort_all(self, paused: bool) -> None:
        """Pause (or resume) admission for EVERY drop. Buyers keep their positions; checkouts
        already under way finish (their holds are leased). Used from the admin CLI."""
        await self.store.set_paused_everywhere(paused)

    async def aborted(self) -> bool:
        return await self.store.paused_everywhere()

    # --- for Checkout (M4) -----------------------------------------------------------------

    def verify_admission(self, token: str) -> AdmissionPass:
        """Offline: no Redis call. Eligibility was decided at issue (case-study convergence #3)."""
        c = verify(token, self.platform_secret, self._now_s())
        return AdmissionPass(UUID(c["d"]), UUID(c["b"]), int(c["u"]))

    async def consume(self, drop_id: UUID, buyer_id: UUID) -> None:
        """The buyer started checkout: their admission no longer counts as outstanding."""
        await self.store.consume(drop_id, buyer_id)

    # --- outbox handlers (idempotent) ------------------------------------------------------

    async def on_merchant_registered(self, e: dict[str, Any]) -> None:
        await self.store.register_merchant(
            UUID(e["merchant_id"]), bytes.fromhex(e["buyer_token_secret"])
        )

    async def on_drop_scheduled(self, e: dict[str, Any]) -> None:
        await self.store.open_drop(
            DropSettings(
                drop_id=UUID(e["drop_id"]),
                merchant_id=UUID(e["merchant_id"]),
                starts_at_ms=int(datetime.fromisoformat(e["starts_at"]).timestamp() * 1000),
                total_units=int(e["total_units"]),
                max_units_per_order=int(e["max_units_per_order"]),
                release_rate_per_s=int(e["release_rate_per_s"]),
                paused=bool(e["paused"]),
                pow_bits=int(e.get("pow_bits", 0)),
            )
        )

    async def on_drop_updated(self, e: dict[str, Any]) -> None:
        await self.store.update_drop(
            UUID(e["drop_id"]), int(e["release_rate_per_s"]), bool(e["paused"])
        )
