"""In-process fault injection (ADR-0005 rule 2: facades behave as if remote, so tests can make
them fail like remote calls do). Wrap a real adapter; flip a switch to make a call UNKNOWN or
raise, then flip it back and let the sweeper recover."""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from flashsale.payments.application.facade import (
    AuthResult,
    AuthStatus,
    CaptureStatus,
    PaymentGateway,
    SettleStatus,
)


class InjectedCrash(RuntimeError):
    """Stands in for the process dying at this exact point."""


@dataclass
class FaultyGateway:
    inner: PaymentGateway
    unknown: set[str] = field(default_factory=set)  # method names answering UNKNOWN
    crash: set[str] = field(default_factory=set)  # method names raising InjectedCrash
    calls: list[str] = field(default_factory=list)

    def _check(self, name: str) -> bool:
        self.calls.append(name)
        if name in self.crash:
            raise InjectedCrash(name)
        return name in self.unknown

    async def authorize(
        self, attempt_id: UUID, amount_minor: int, currency: str, method_token: str
    ) -> AuthResult:
        if self._check("authorize"):
            # The request may still have reached the gateway: send it, then "lose" the answer.
            await self.inner.authorize(attempt_id, amount_minor, currency, method_token)
            return AuthResult(AuthStatus.UNKNOWN)
        return await self.inner.authorize(attempt_id, amount_minor, currency, method_token)

    async def status(self, attempt_id: UUID) -> AuthResult:
        if self._check("status"):
            return AuthResult(AuthStatus.UNKNOWN)
        return await self.inner.status(attempt_id)

    async def capture(self, ref: str) -> CaptureStatus:
        if self._check("capture"):
            await self.inner.capture(ref)  # reached the gateway, answer lost
            return CaptureStatus.UNKNOWN
        return await self.inner.capture(ref)

    async def void(self, ref: str) -> SettleStatus:
        if self._check("void"):
            return SettleStatus.UNKNOWN
        return await self.inner.void(ref)

    async def refund(self, ref: str) -> SettleStatus:
        if self._check("refund"):
            return SettleStatus.UNKNOWN
        return await self.inner.refund(ref)


@dataclass
class FaultyLedger:
    """Wraps a StockLedger. `crash` names methods that raise InjectedCrash *before* reaching the
    store (the process died first); `crash_after` names methods that reach the store and then
    raise (the work happened, but the caller never learned it)."""

    inner: Any
    crash: set[str] = field(default_factory=set)
    crash_after: set[str] = field(default_factory=set)

    def __getattr__(self, name: str) -> Any:
        target = getattr(self.inner, name)
        if not callable(target):
            return target

        async def call(*args: Any, **kwargs: Any) -> Any:
            if name in self.crash:
                raise InjectedCrash(f"before {name}")
            result = await target(*args, **kwargs)
            if name in self.crash_after:
                raise InjectedCrash(f"after {name}")
            return result

        return call
