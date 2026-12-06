"""PaymentGateway over HTTP, translating the mock gateway's answers into our outcomes (the ACL).

Timeouts, connection errors and 5xx answers become UNKNOWN, never DECLINED or FAILED: we don't
know what happened on the other side. 404 on a status query is a definite "never arrived".
The timeout is enforced with asyncio.timeout, so it also applies to in-process transports.
"""

import asyncio
from uuid import UUID

import httpx

from flashsale.payments.application.facade import (
    AuthResult,
    AuthStatus,
    CaptureStatus,
    SettleStatus,
)

_AUTH = {
    "authorized": AuthStatus.AUTHORIZED,
    "captured": AuthStatus.CAPTURED,
    "declined": AuthStatus.DECLINED,
    # Later states still mean "the authorisation succeeded" for the purpose of status queries.
    "failed_capture": AuthStatus.AUTHORIZED,
    "voided": AuthStatus.AUTHORIZED,
    "auto_refund_scheduled": AuthStatus.AUTHORIZED,
    "refunded": AuthStatus.AUTHORIZED,
}


class HttpPaymentGateway:
    def __init__(self, client: httpx.AsyncClient, timeout_s: float = 2.0) -> None:
        self._http = client
        self._timeout = timeout_s

    async def _call(self, method: str, path: str, json: object = None) -> httpx.Response | None:
        try:
            async with asyncio.timeout(self._timeout):
                r = await self._http.request(method, path, json=json)
        except TimeoutError, httpx.TransportError:
            return None
        return None if r.status_code >= 500 else r

    async def authorize(
        self, attempt_id: UUID, amount_minor: int, currency: str, method_token: str
    ) -> AuthResult:
        body = {
            "attempt_id": str(attempt_id),
            "amount_minor": amount_minor,
            "currency": currency,
            "method_token": method_token,
        }
        r = await self._call("POST", "/v1/authorize", body)
        if r is None or r.status_code != 200:
            return AuthResult(AuthStatus.UNKNOWN)
        data = r.json()
        return AuthResult(_AUTH.get(data["status"], AuthStatus.UNKNOWN), data["ref"])

    async def status(self, attempt_id: UUID) -> AuthResult:
        r = await self._call("GET", f"/v1/attempts/{attempt_id}")
        if r is None:
            return AuthResult(AuthStatus.UNKNOWN)
        if r.status_code == 404:
            return AuthResult(AuthStatus.NOT_FOUND)  # not yet, or never: the caller decides
        data = r.json()
        return AuthResult(_AUTH.get(data["status"], AuthStatus.UNKNOWN), data["ref"])

    async def capture(self, ref: str) -> CaptureStatus:
        r = await self._call("POST", f"/v1/payments/{ref}/capture")
        if r is None or r.status_code != 200:
            return CaptureStatus.UNKNOWN
        status = r.json()["status"]
        if status == "captured":
            return CaptureStatus.CAPTURED
        if status == "failed_capture":
            return CaptureStatus.FAILED
        return CaptureStatus.UNKNOWN

    async def _settle(self, ref: str, action: str, done: set[str]) -> SettleStatus:
        r = await self._call("POST", f"/v1/payments/{ref}/{action}")
        if r is None or r.status_code != 200:
            return SettleStatus.UNKNOWN
        return SettleStatus.DONE if r.json()["status"] in done else SettleStatus.UNKNOWN

    async def void(self, ref: str) -> SettleStatus:
        return await self._settle(ref, "void", {"voided", "auto_refund_scheduled", "refunded"})

    async def refund(self, ref: str) -> SettleStatus:
        return await self._settle(ref, "refund", {"refunded"})
