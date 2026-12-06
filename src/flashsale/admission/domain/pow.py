"""Proof-of-work for joining a queue (ADR-0017): pure functions, no I/O.

A buyer must find a `nonce` such that SHA-256("<seed>:<subject>:<nonce>") starts with `bits`
zero bits. Finding one takes about 2^bits hashes; checking one takes a single hash.
- `seed` rotates every minute (derived from a server secret), so solutions can't be stockpiled
  before a drop opens.
- `subject` is a hash of the buyer's token, so one solution can't be reused across identities:
  the work is per identity, which is exactly the cost a bot running thousands of identities pays.
"""

import hashlib


def leading_zero_bits(digest: bytes) -> int:
    bits = 0
    for byte in digest:
        if byte == 0:
            bits += 8
            continue
        return bits + (8 - byte.bit_length())
    return bits


def subject_of(buyer_token: str) -> str:
    return hashlib.sha256(buyer_token.encode()).hexdigest()[:32]


def is_solution(seed: str, subject: str, nonce: str, bits: int) -> bool:
    if bits <= 0:
        return True
    if len(nonce) > 64:
        return False
    digest = hashlib.sha256(f"{seed}:{subject}:{nonce}".encode()).digest()
    return leading_zero_bits(digest) >= bits


def solve(seed: str, subject: str, bits: int) -> str:
    """What a client does (tests and load tools use it; browsers run the same loop in JS)."""
    n = 0
    while not is_solution(seed, subject, str(n), bits):
        n += 1
    return str(n)
