"""Історія розмов у пам'яті, окремо для кожного пристрою."""

import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass

from app.contracts import Turn

# X-Device-Id надходить іззовні: без межі вигадані ідентифікатори заповнили б пам'ять.
MAX_DEVICES = 100


@dataclass
class _Session:
    turns: deque[Turn]
    last_active: float


class SessionStore:
    """Без блокувань: викликати лише з циклу подій, а не з інших потоків."""

    def __init__(
        self,
        max_turns: int,
        ttl_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._max_turns = max_turns
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        # Від найдавніше активного до найновішого.
        self._sessions: OrderedDict[str, _Session] = OrderedDict()

    def history(self, device_id: str) -> list[Turn]:
        """Копія історії. Читання теж є активністю: воно означає новий запит користувача."""
        self._drop_expired()
        session = self._sessions.get(device_id)
        if session is None:
            return []
        self._touch(device_id, session)
        return list(session.turns)

    def add(self, device_id: str, turn: Turn) -> None:
        self._drop_expired()
        session = self._sessions.get(device_id)
        if session is None:
            if len(self._sessions) >= MAX_DEVICES:
                self._sessions.popitem(last=False)
            session = _Session(deque(maxlen=self._max_turns), 0.0)
            self._sessions[device_id] = session
        session.turns.append(turn)
        self._touch(device_id, session)

    def clear(self, device_id: str) -> None:
        self._sessions.pop(device_id, None)

    def _touch(self, device_id: str, session: _Session) -> None:
        session.last_active = self._clock()
        self._sessions.move_to_end(device_id)

    def _drop_expired(self) -> None:
        # Прибираємо всі прострочені, а не лише потрібну: інакше розмова пристрою,
        # який більше не звертається, лишалася б у пам'яті.
        now = self._clock()
        while self._sessions:
            oldest = next(iter(self._sessions.values()))
            if now - oldest.last_active < self._ttl_seconds:
                break
            self._sessions.popitem(last=False)
