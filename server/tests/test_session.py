import pytest

from app.contracts import Turn
from app.session import MAX_DEVICES, SessionStore


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(clock) -> SessionStore:
    return SessionStore(max_turns=3, ttl_seconds=60, clock=clock)


def turn(number: int) -> Turn:
    return Turn(user=f"питання {number}", assistant=f"відповідь {number}")


def test_unknown_device_has_no_history(store):
    assert store.history("a") == []


def test_keeps_only_last_turns_in_order(store):
    for number in range(5):
        store.add("a", turn(number))
    assert store.history("a") == [turn(2), turn(3), turn(4)]


def test_zero_turns_keeps_nothing(clock):
    store = SessionStore(max_turns=0, ttl_seconds=60, clock=clock)
    store.add("a", turn(1))
    assert store.history("a") == []


def test_devices_are_separate(store):
    store.add("a", turn(1))
    store.add("b", turn(2))
    assert store.history("a") == [turn(1)]
    assert store.history("b") == [turn(2)]


def test_clear_affects_one_device(store):
    store.add("a", turn(1))
    store.add("b", turn(2))
    store.clear("a")
    store.clear("unknown")
    assert store.history("a") == []
    assert store.history("b") == [turn(2)]


def test_history_is_a_copy(store):
    store.add("a", turn(1))
    store.history("a").clear()
    assert store.history("a") == [turn(1)]


def test_expires_after_ttl(store, clock):
    store.add("a", turn(1))
    clock.now += 60
    assert store.history("a") == []


def test_expired_history_does_not_return_with_new_turn(store, clock):
    store.add("a", turn(1))
    clock.now += 60
    store.add("a", turn(2))
    assert store.history("a") == [turn(2)]


@pytest.mark.parametrize("activity", ["history", "add"])
def test_activity_extends_ttl(store, clock, activity):
    store.add("a", turn(1))
    clock.now += 59
    if activity == "history":
        store.history("a")
    else:
        store.add("a", turn(2))
    clock.now += 59
    assert turn(1) in store.history("a")


def test_oldest_device_evicted(store):
    for number in range(MAX_DEVICES):
        store.add(f"device-{number}", turn(number))
    # Після звернення найдавнішим стає device-1.
    store.history("device-0")
    store.add("extra", turn(1))

    assert store.history("device-1") == []
    assert store.history("device-0") == [turn(0)]
    assert store.history("device-2") == [turn(2)]
    assert store.history("extra") == [turn(1)]
