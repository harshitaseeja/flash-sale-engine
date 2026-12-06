import pytest

from flashsale.admission.domain.policy import (
    AdmissionState,
    StockView,
    next_step,
    poll_after_ms,
    stock_room,
)

PLENTY = StockView(available=1_000, held=0, sold=0)


def step(**kw: object):  # type: ignore[no-untyped-def]
    base: dict[str, object] = {
        "serving": 0,
        "waiting_max_position": 10_000,
        "rate_per_s": 100.0,
        "dt_s": 0.1,
        "credit": 0.0,
        "stock": PLENTY,
        "outstanding": 0,
        "started": True,
        "paused": False,
    }
    return next_step(**(base | kw))  # type: ignore[arg-type]


def test_releases_rate_times_dt() -> None:
    s = step()
    assert (s.serving, s.state) == (10, AdmissionState.OPEN)


def test_fractions_carry_over_so_low_rates_still_release() -> None:
    serving, credit = 0, 0.0
    for _ in range(10):  # 3/s for 1 s in 0.1 s passes
        s = step(serving=serving, credit=credit, rate_per_s=3.0)
        serving, credit = s.serving, s.credit
    assert serving == 3


def test_stock_caps_admission() -> None:
    s = step(stock=StockView(available=5, held=0, sold=95), outstanding=3)
    assert s.serving == 2  # only 5 - 3 units are unclaimed


def test_never_admits_past_the_last_waiter() -> None:
    assert step(waiting_max_position=4).serving == 4


def test_no_backlog_is_banked_while_capped() -> None:
    s = step(stock=StockView(available=0, held=5, sold=95), credit=0.5)
    assert (s.serving, s.credit) == (0, 0.0)


@pytest.mark.parametrize(
    ("kw", "state"),
    [
        ({"stock": StockView(0, 0, 100)}, AdmissionState.SOLD_OUT),
        ({"started": False}, AdmissionState.PREQUEUE),
        ({"paused": True}, AdmissionState.PAUSED),
        ({"stock": StockView(0, 3, 97)}, AdmissionState.OPEN),  # held units may come back
    ],
)
def test_states(kw: dict[str, object], state: AdmissionState) -> None:
    assert step(**kw).state is state


def test_sold_out_wins_over_everything() -> None:
    assert step(stock=StockView(0, 0, 100), paused=True, started=False).state is (
        AdmissionState.SOLD_OUT
    )


def test_stock_room_is_never_negative() -> None:
    assert stock_room(StockView(2, 0, 0), outstanding=5) == 0


def test_poll_interval_scales_with_distance() -> None:
    assert poll_after_ms(position=10, serving=9, rate_per_s=100) == 1_000
    assert poll_after_ms(position=10_000, serving=0, rate_per_s=100) == 20_000
    assert poll_after_ms(position=2_000, serving=0, rate_per_s=100) == 5_000
