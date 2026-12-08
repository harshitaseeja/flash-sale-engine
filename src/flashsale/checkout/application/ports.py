"""Checkout's own driven port: where Reservations live (ADR-0015 section 3)."""

from datetime import datetime
from typing import Protocol
from uuid import UUID

from flashsale.checkout.domain.reservation import Reservation


class ActiveReservationExists(Exception):
    """The buyer already has an active reservation for this drop (ADR-0003)."""


class BuyerLimitExceeded(Exception):
    def __init__(self, limit: int, already: int) -> None:
        super().__init__(f"limit {limit} per buyer, already {already}")
        self.limit, self.already = limit, already


class DuplicateRequest(Exception):
    """A reservation for this (buyer, idempotency key) already exists: the request is a retry."""


class ConcurrentUpdate(Exception):
    """Someone else saved this reservation since we loaded it (optimistic version check)."""


class ReservationStore(Protocol):
    async def insert_new(
        self, r: Reservation, idempotency_key: str, buyer_limit: int, now: datetime
    ) -> None:
        """Insert, enforcing the one-active rule and the per-buyer limit in one transaction.
        Raises DuplicateRequest if this (buyer, idempotency key) was already inserted."""
        ...

    async def get(self, reservation_id: UUID) -> Reservation | None: ...

    async def by_request(self, buyer_id: UUID, idempotency_key: str) -> Reservation | None: ...

    async def save(self, r: Reservation, now: datetime) -> None:
        """Save if nobody else has since (version check), publish r.events through the outbox in
        the same transaction, clear them, bump the version. Raises ConcurrentUpdate."""
        ...

    async def due(self, now: datetime, limit: int) -> list[UUID]: ...

    async def for_drop(self, drop_id: UUID) -> list[Reservation]: ...
