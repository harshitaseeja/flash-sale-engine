"""A drop's configuration and its rules (depth 3: plain validation, ADR-0006).

Bounds come from ADR-0002 (deadlines X and Y), ADR-0003 (purchase limits) and ADR-0014
(release rate). They're platform limits; each merchant picks values inside them.
"""

from dataclasses import dataclass
from datetime import datetime


class InvalidDrop(ValueError):
    pass


LIMITS = {
    "total_units": (1, 1_000_000),
    "max_units_per_order": (1, 10),
    "max_units_per_buyer": (1, 10),
    "details_minutes": (2, 15),  # X (ADR-0002)
    "payment_minutes": (3, 10),  # Y (ADR-0002): OTP and UPI approval need real time
    "release_rate_per_s": (1, 10_000),
    "unit_price_minor": (1, 10**10),  # paise/cents; up to 100 million major units
    "pow_bits": (0, 22),  # ADR-0017: 0 = off; each +1 doubles the cost per identity
}

CURRENCIES = {"INR", "USD", "EUR", "GBP"}


@dataclass(frozen=True)
class DropConfig:
    name: str
    total_units: int
    starts_at: datetime
    unit_price_minor: int  # the price snapshot (ADR-0015 section 5), in minor units
    currency: str = "INR"
    max_units_per_order: int = 1
    max_units_per_buyer: int | None = None  # defaults to max_units_per_order (ADR-0003)
    details_minutes: int = 5
    payment_minutes: int = 5
    release_rate_per_s: int = 100
    pow_bits: int = 18  # proof-of-work at queue entry (ADR-0017; 18 chosen from M5 data)

    @property
    def buyer_limit(self) -> int:
        return self.max_units_per_buyer or self.max_units_per_order

    def validate(self, now: datetime) -> None:
        problems: list[str] = []
        if not self.name.strip():
            problems.append("name is required")
        if self.starts_at.tzinfo is None:
            problems.append("starts_at must include a timezone")
        elif self.starts_at <= now:
            problems.append("starts_at must be in the future")
        values = {**self.__dict__, "max_units_per_buyer": self.buyer_limit}
        for field, (lo, hi) in LIMITS.items():
            if not lo <= values[field] <= hi:
                problems.append(f"{field} must be within {lo}..{hi}")
        if self.currency not in CURRENCIES:
            problems.append(f"currency must be one of {sorted(CURRENCIES)}")
        if self.buyer_limit < self.max_units_per_order:
            problems.append("max_units_per_buyer must be >= max_units_per_order")
        if problems:
            raise InvalidDrop("; ".join(problems))
