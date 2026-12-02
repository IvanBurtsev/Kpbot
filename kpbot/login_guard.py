"""Блокировка входа после серии неудачных попыток.

Зачем отдельно от `RateLimiter`. Лимит «10 попыток в минуту» — это про скорость,
а не про количество. Если подбирать по одной попытке раз в 7 секунд, окно в
60 секунд никогда не наберёт 10, и подбор идёт сколько угодно: проверено —
11 попыток с паузой 7 секунд дают 11 ответов «неверный пароль» и ни одной
блокировки.

Поэтому здесь считается не скорость, а серия: пять неудач подряд закрывают вход
на минуту, следующая пятёрка — на пять минут, дальше — на пятнадцать. Счётчики
независимы по логину и по адресу:

* логин — чтобы смена IP не сбрасывала счёт (защита конкретного аккаунта);
* адрес — чтобы нельзя было перебрать много логинов с одной машины.

Лимит адреса выше: за одним адресом сидит офис, и три опечатки у каждого
сотрудника не должны закрывать вход всем.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable


@dataclass
class _State:
    failures: deque[float] = field(default_factory=deque)
    blocked_until: float = 0.0
    blocks: int = 0


class LoginGuard:
    """Счётчик серии неудач и временная блокировка.

    Состояние живёт в памяти процесса (как и `RateLimiter`): после перезапуска
    сервиса блокировки снимаются. Для одного процесса этого достаточно, и это
    же даёт владельцу простой способ разблокировать себя.
    """

    def __init__(
        self,
        *,
        limit: int = 5,
        ip_limit: int = 20,
        window: float = 900.0,
        block: int = 60,
        max_block: int = 900,
        ladder: tuple[int, ...] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = max(1, limit)
        self.ip_limit = max(self.limit, ip_limit)
        self.window = float(window)
        self.block = max(1, block)
        self.max_block = max(self.block, max_block)
        self.ladder = ladder or (self.block, min(self.block * 5, self.max_block), self.max_block)
        self.clock = clock
        self._states: dict[str, _State] = {}
        self._lock = threading.Lock()

    # -- публичное ------------------------------------------------------

    def check(self, account: str, ip: str) -> int:
        """Сколько секунд ещё нельзя входить. 0 — можно."""
        now = self.clock()
        with self._lock:
            wait = max(
                self._wait(self._account_key(account), now),
                self._wait(self._ip_key(ip), now),
            )
        return int(wait + 0.999) if wait > 0 else 0

    def left(self, account: str, ip: str) -> int:
        """Сколько неудач осталось до блокировки (меньшее из двух счётчиков)."""
        now = self.clock()
        with self._lock:
            limits = [(self._account_key(account), self.limit)]
            if ip:
                limits.append((self._ip_key(ip), self.ip_limit))
            return min(self._left(key, limit, now) for key, limit in limits)

    def note_failure(self, account: str, ip: str) -> int:
        """Записать неудачу. Возвращает длительность блокировки, если она наступила."""
        now = self.clock()
        blocked = 0
        with self._lock:
            if account:
                blocked = max(blocked, self._fail(self._account_key(account), self.limit, now))
            if ip:
                blocked = max(blocked, self._fail(self._ip_key(ip), self.ip_limit, now))
        return blocked

    def note_success(self, account: str, ip: str) -> None:
        """Удачный вход снимает серию: человек вспомнил пароль."""
        with self._lock:
            if account:
                self._states.pop(self._account_key(account), None)
            if ip:
                self._states.pop(self._ip_key(ip), None)

    def forget(self, account: str = "", ip: str = "") -> None:
        """Снять счётчики вручную (для тестов и будущей команды разблокировки)."""
        with self._lock:
            if account:
                self._states.pop(self._account_key(account), None)
            if ip:
                self._states.pop(self._ip_key(ip), None)

    # -- внутреннее -----------------------------------------------------

    @staticmethod
    def _account_key(account: str) -> str:
        return f"acc:{(account or '').strip().lower()}"

    @staticmethod
    def _ip_key(ip: str) -> str:
        return f"ip:{ip or 'unknown'}"

    def _state(self, key: str) -> _State:
        state = self._states.get(key)
        if state is None:
            state = _State()
            self._states[key] = state
        return state

    def _expire(self, state: _State, now: float) -> None:
        while state.failures and now - state.failures[0] > self.window:
            state.failures.popleft()
        # Долгая тишина обнуляет лестницу: через час молчания человек снова
        # получает полный набор попыток, а не сразу часовую блокировку.
        if state.blocked_until and now > state.blocked_until + self.window:
            state.blocks = 0
            state.blocked_until = 0.0

    def _wait(self, key: str, now: float) -> float:
        state = self._states.get(key)
        if state is None:
            return 0.0
        self._expire(state, now)
        return max(state.blocked_until - now, 0.0)

    def _left(self, key: str, limit: int, now: float) -> int:
        state = self._states.get(key)
        if state is None:
            return limit
        self._expire(state, now)
        if state.blocked_until > now:
            return 0
        return max(limit - len(state.failures), 0)

    def _fail(self, key: str, limit: int, now: float) -> int:
        state = self._state(key)
        self._expire(state, now)
        state.failures.append(now)
        if len(state.failures) < limit:
            self._prune(now)
            return 0
        seconds = self.ladder[min(state.blocks, len(self.ladder) - 1)]
        state.blocked_until = now + seconds
        state.blocks += 1
        state.failures.clear()
        self._prune(now)
        return seconds

    def _prune(self, now: float) -> None:
        if len(self._states) <= 10_000:
            return
        stale = [
            key for key, state in self._states.items()
            if not state.failures and now - state.blocked_until > self.window
        ]
        for key in stale:
            self._states.pop(key, None)
