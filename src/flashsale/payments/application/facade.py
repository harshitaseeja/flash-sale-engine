"""Payments: an anti-corruption layer (ADR-0006 depth 4, ADR-0009).

Our model of a payment gateway, in our words. Adapters translate each real gateway (Stripe,
Razorpay, or the mock) into these outcomes; nothing gateway-specific leaks into Checkout. Every
remote call has three outcomes: a definite yes, a definite no, or UNKNOWN (learnings: "three
outcomes of a remote call"). UNKNOWN is never guessed into one of the others.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID


class AuthStatus(StrEnum):
    AUTHORIZED = "authorized"  # capture later (a hold on Stripe cards; a debit on Razorpay)
    CAPTURED = "captured"  # the method has no separate capture: money already moved
    DECLINED = "declined"
    UNKNOWN = "unknown"
    # The gateway has no record of the attempt. NOT the same as declined: the authorisation may
    # still be in flight. Only the caller, knowing how old the attempt is, can conclude "never
    # arrived" (M6 fault injection: treating this as DECLINED orphaned an authorised payment).
    NOT_FOUND = "not_found"


class CaptureStatus(StrEnum):
    CAPTURED = "captured"
    FAILED = "failed"  # definite: e.g. the authorisation expired
    UNKNOWN = "unknown"


class SettleStatus(StrEnum):
    """Outcome of void / refund."""

    DONE = "done"  # voided, refunded, or (Razorpay) left to the fee-free auto-refund
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class AuthResult:
    status: AuthStatus
    ref: str | None = None  # the gateway's payment id, needed to capture/void/refund


class PaymentGateway(Protocol):
    async def authorize(
        self, attempt_id: UUID, amount_minor: int, currency: str, method_token: str
    ) -> AuthResult:
        """Idempotent by attempt_id: a retry never charges twice."""
        ...

    async def status(self, attempt_id: UUID) -> AuthResult:
        """Resolve an UNKNOWN authorisation by asking (ADR-0002 rule 4)."""
        ...

    async def capture(self, ref: str) -> CaptureStatus: ...

    async def void(self, ref: str) -> SettleStatus:
        """Make sure this authorisation never becomes a sale, as cheaply as the gateway allows
        (ADR-0009: Stripe cancel; Razorpay: don't capture, fee-free auto-refund)."""
        ...

    async def refund(self, ref: str) -> SettleStatus: ...
