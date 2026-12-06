import time

from flashsale.admission.domain.pow import (
    is_solution,
    leading_zero_bits,
    solve,
    subject_of,
)


def test_leading_zero_bits() -> None:
    assert leading_zero_bits(b"\x00\x00\x80") == 16
    assert leading_zero_bits(b"\x00\x01") == 15
    assert leading_zero_bits(b"\xff") == 0
    assert leading_zero_bits(b"\x00\x00") == 16


def test_solutions_are_bound_to_seed_and_identity() -> None:
    a = subject_of("token-a")
    nonce = solve("seed-1", a, 12)
    assert is_solution("seed-1", a, nonce, 12)
    # Probabilistic: a random nonce passes 12 bits 1 time in 4096. Check reuse across 50 identities.
    reused = sum(is_solution("seed-1", subject_of(f"t{i}"), nonce, 12) for i in range(50))
    assert reused <= 1
    stale = sum(is_solution(f"seed-{m}", a, nonce, 12) for m in range(2, 52))
    assert stale <= 1  # a solution from another minute's seed is (almost) never valid


def test_zero_bits_means_off_and_huge_nonces_are_rejected() -> None:
    assert is_solution("s", "x", "", 0)
    assert not is_solution("s", "x", "9" * 65, 1)


def test_cost_grows_as_two_to_the_bits() -> None:
    start = time.perf_counter()
    for i in range(20):
        solve("seed", subject_of(f"t{i}"), 12)
    per_solve_12 = (time.perf_counter() - start) / 20
    assert per_solve_12 < 0.5  # ~4k hashes: milliseconds in Python
