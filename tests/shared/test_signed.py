import pytest

from flashsale.shared.signed import InvalidToken, sign, verify

SECRET = b"s" * 32


def test_round_trip() -> None:
    t = sign({"a": 1, "exp": 100}, SECRET)
    assert verify(t, SECRET, now_s=99) == {"a": 1, "exp": 100}


@pytest.mark.parametrize(
    "mutate",
    [
        lambda t: t + "x",
        lambda t: t.replace(".", ""),
        lambda t: "e30." + t.split(".")[1],  # someone else's body with our signature
        lambda t: "",
    ],
)
def test_tampering_is_rejected(mutate: object) -> None:
    t = sign({"a": 1, "exp": 100}, SECRET)
    with pytest.raises(InvalidToken):
        verify(mutate(t), SECRET, now_s=0)  # type: ignore[operator]


def test_wrong_secret_and_expiry_are_rejected() -> None:
    t = sign({"exp": 100}, SECRET)
    with pytest.raises(InvalidToken):
        verify(t, b"other" * 8, now_s=0)
    with pytest.raises(InvalidToken):
        verify(t, SECRET, now_s=100)


def test_tokens_must_expire() -> None:
    with pytest.raises(ValueError, match="expire"):
        sign({"a": 1}, SECRET)
