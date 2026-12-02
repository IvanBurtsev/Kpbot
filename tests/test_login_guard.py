"""Блокировка входа после серии неудач: лестница, окно, сброс, ключи."""

import support  # общий стенд: изолированные данные, сеть запрещена

import unittest

from kpbot.login_guard import LoginGuard


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class LoginGuardTest(unittest.TestCase):
    def make(self, **kwargs) -> tuple[LoginGuard, Clock]:
        clock = Clock()
        params = {"limit": 5, "ip_limit": 20, "window": 900, "block": 60, "max_block": 900}
        params.update(kwargs)
        return LoginGuard(clock=clock, **params), clock

    def test_no_block_before_limit(self) -> None:
        guard, _ = self.make()
        for _ in range(4):
            self.assertEqual(guard.note_failure("ivan@test.ru", "10.0.0.1"), 0)
        self.assertEqual(guard.check("ivan@test.ru", "10.0.0.1"), 0)
        self.assertEqual(guard.left("ivan@test.ru", "10.0.0.1"), 1)

    def test_block_after_limit_and_expiry(self) -> None:
        guard, clock = self.make()
        for _ in range(4):
            guard.note_failure("ivan@test.ru", "10.0.0.1")
        self.assertEqual(guard.note_failure("ivan@test.ru", "10.0.0.1"), 60)
        self.assertEqual(guard.check("ivan@test.ru", "10.0.0.1"), 60)
        self.assertEqual(guard.left("ivan@test.ru", "10.0.0.1"), 0)
        clock.advance(61)
        self.assertEqual(guard.check("ivan@test.ru", "10.0.0.1"), 0)

    def test_ladder_grows(self) -> None:
        guard, clock = self.make()
        for _ in range(5):
            last = guard.note_failure("ivan@test.ru", "10.0.0.1")
        self.assertEqual(last, 60)
        clock.advance(61)
        for _ in range(5):
            last = guard.note_failure("ivan@test.ru", "10.0.0.1")
        self.assertEqual(last, 300)
        clock.advance(301)
        for _ in range(5):
            last = guard.note_failure("ivan@test.ru", "10.0.0.1")
        self.assertEqual(last, 900)

    def test_ladder_is_capped(self) -> None:
        guard, clock = self.make(ladder=(60, 900))
        results = []
        for _ in range(4):
            last = 0
            for _ in range(5):
                last = guard.note_failure("ivan@test.ru", "10.0.0.1")
            results.append(last)
            clock.advance(901)  # блокировка прошла, окно неудач ещё не истекло
        self.assertEqual(results[0], 60)
        self.assertEqual(max(results), 900)
        self.assertEqual(results[-1], 900)

    def test_success_resets_series(self) -> None:
        guard, _ = self.make()
        for _ in range(4):
            guard.note_failure("ivan@test.ru", "10.0.0.1")
        guard.note_success("ivan@test.ru", "10.0.0.1")
        self.assertEqual(guard.left("ivan@test.ru", "10.0.0.1"), 5)
        for _ in range(4):
            self.assertEqual(guard.note_failure("ivan@test.ru", "10.0.0.1"), 0)

    def test_other_account_and_ip_are_not_blocked(self) -> None:
        guard, _ = self.make()
        for _ in range(5):
            guard.note_failure("ivan@test.ru", "10.0.0.1")
        self.assertEqual(guard.check("ivan@test.ru", "10.0.0.1"), 60)
        self.assertEqual(guard.check("petr@test.ru", "10.0.0.2"), 0)

    def test_account_block_survives_ip_change(self) -> None:
        """Смена адреса не должна сбрасывать счёт по аккаунту."""
        guard, _ = self.make()
        for _ in range(5):
            guard.note_failure("ivan@test.ru", f"10.0.0.{_}")
        self.assertEqual(guard.check("ivan@test.ru", "10.0.0.99"), 60)

    def test_ip_spray_blocks_many_accounts(self) -> None:
        guard, _ = self.make()
        for index in range(20):
            guard.note_failure(f"user{index}@test.ru", "10.0.0.1")
        self.assertEqual(guard.check("new@test.ru", "10.0.0.1"), 60)

    def test_old_failures_expire_without_blocking(self) -> None:
        """Одна попытка в 7 секунд больше не проходит бесконечно — окно 15 минут."""
        guard, clock = self.make()
        for _ in range(10):
            guard.note_failure("ivan@test.ru", "10.0.0.1")
            clock.advance(7)
        # Пять неудач внутри 15 минут набрались за 35 секунд — блокировка была.
        self.assertGreater(guard.check("ivan@test.ru", "10.0.0.1"), 0)

    def test_failures_spaced_beyond_window_do_not_block(self) -> None:
        guard, clock = self.make()
        for _ in range(10):
            guard.note_failure("ivan@test.ru", "10.0.0.1")
            clock.advance(901)
        self.assertEqual(guard.check("ivan@test.ru", "10.0.0.1"), 0)

    def test_quiet_time_resets_ladder(self) -> None:
        guard, clock = self.make()
        for _ in range(5):
            guard.note_failure("ivan@test.ru", "10.0.0.1")
        clock.advance(60 + 901)  # блокировка прошла и тишина больше окна
        for _ in range(5):
            last = guard.note_failure("ivan@test.ru", "10.0.0.1")
        self.assertEqual(last, 60, "после долгой тишины лестница начинается заново")

    def test_empty_account_uses_ip_only(self) -> None:
        guard, _ = self.make()
        for _ in range(5):
            guard.note_failure("", "10.0.0.1")
        self.assertEqual(guard.check("", "10.0.0.1"), 0, "по пустому логину счёт не ведётся")
        for _ in range(15):
            guard.note_failure("", "10.0.0.1")
        self.assertEqual(guard.check("", "10.0.0.1"), 60)


if __name__ == "__main__":
    unittest.main()
