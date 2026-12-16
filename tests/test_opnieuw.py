# Opnieuw: Retries for humans
# Copyright 2019 Channable
#
# Licensed under the 3-clause BSD license, see the LICENSE file in the repository root.

import asyncio
import random
import time
import unittest
import warnings
from unittest import mock

from opnieuw.clock import DummyClock, MonotonicClock
from opnieuw.retries import BackoffCalculator, retry, retry_async
from opnieuw.test_util import retry_immediately


class TestBackoffCalculator(unittest.TestCase):
    def test_max_calls_is_zero(self) -> None:
        retry_state = BackoffCalculator(
            MonotonicClock(),
            max_calls_total=0,
            retry_window_after_first_call_in_seconds=3,
        )

        # This kind of BackoffCalculator should only return None
        self.assertEqual(None, retry_state.get_backoff(exception=Exception()))


class TestRetryClock(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = DummyClock()

    def test_negative_time_value(self) -> None:
        try:
            self.clock.advance_to(-60.00)
        except Exception as e:
            self.assertIsInstance(e, AssertionError)
            self.assertEqual(self.clock.time, 0.0)

    def test_advanced_to(self) -> None:
        self.clock.advance_to(60.00)
        self.assertEqual(self.clock.time, 60.00)


class TestRetryDecorator(unittest.TestCase):
    counter = 0

    @retry(
        retry_on_exceptions=TypeError,
        max_calls_total=3,
        retry_window_after_first_call_in_seconds=3,
    )
    def foo(self) -> None:
        self.counter += 1
        raise TypeError

    def test_raise_exception(self) -> None:
        try:
            self.foo()
        except Exception as e:
            self.assertTrue(isinstance(e, TypeError))

    def _retry_with_waits(self) -> None:
        self.counter = 0

        try:
            self.foo()
        except TypeError:
            self.assertEqual(self.counter, 3)

    @mock.patch.object(random, "uniform", return_value=0.1)
    def test_retry_with_waits(self, mocked_random) -> None:
        self._retry_with_waits()
        mocked_random.assert_called()

    def test_retry_immediately_global(self) -> None:
        start = time.monotonic()
        self.counter = 0
        with retry_immediately():
            try:
                self.foo()
            except TypeError as e:
                end = time.monotonic()
                runtime_seconds = end - start
                self.assertLess(runtime_seconds, 0.5)
                self.assertEqual(self.counter, 3)

    @retry(
        retry_on_exceptions=ValueError,
        max_calls_total=60,
        retry_window_after_first_call_in_seconds=120,
        namespace="bar_retry",
    )
    def namespaced_retry_foo(self) -> None:
        self.counter += 1
        raise ValueError

    def test_retry_immediately(self) -> None:
        start = time.monotonic()
        self.counter = 0
        with retry_immediately("bar_retry"):
            try:
                self.namespaced_retry_foo()

            except ValueError as e:
                end = time.monotonic()
                runtime_seconds = end - start
                self.assertLess(runtime_seconds, 1)
                self.assertEqual(self.counter, 60)

    @mock.patch.object(random, "uniform", return_value=0.1)
    def test_mixed_states(self, mocked_random) -> None:
        with retry_immediately():
            self._retry_with_waits()
            mocked_random.assert_not_called()
        with retry_immediately("bar_retry"):
            self._retry_with_waits()
            mocked_random.assert_called()


class TestExceptionChaining(unittest.TestCase):
    def setUp(self) -> None:
        self.counter = 0

    @retry(
        retry_on_exceptions=(TypeError, ValueError),
        max_calls_total=3,
        retry_window_after_first_call_in_seconds=1,
    )
    def raise_depending_on_counter(self) -> None:
        self.counter += 1
        if self.counter == 1:
            raise TypeError
        elif self.counter == 2:
            raise ValueError
        else:
            raise IndexError

    def test_exception_chaining(self) -> None:
        with retry_immediately():
            try:
                self.raise_depending_on_counter()
            except IndexError as e:
                self.assertIsInstance(e.__cause__, ValueError)
                assert e.__cause__ is not None
                self.assertIsInstance(e.__cause__.__cause__, TypeError)

    def test_explicit_cause_is_kept(self) -> None:
        attempts: list[tuple[RuntimeError, ValueError]] = []

        def fail() -> None:
            cause = ValueError()
            error = RuntimeError()
            attempts.append((error, cause))
            raise error from cause

        @retry(retry_on_exceptions=RuntimeError, max_calls_total=3)
        def sync_function() -> None:
            fail()

        @retry(retry_on_exceptions=RuntimeError, max_calls_total=3)
        async def async_function() -> None:
            fail()

        for run in (sync_function, lambda: asyncio.run(async_function())):
            attempts.clear()
            with retry_immediately(), self.assertRaises(RuntimeError):
                run()

            # Each attempt is followed by its own cause, the last attempt first.
            chain: list[BaseException] = []
            current: BaseException | None = attempts[-1][0]
            while current is not None:
                chain.append(current)
                current = current.__cause__

            expected = [e for attempt in reversed(attempts) for e in attempt]
            self.assertEqual(len(attempts), 3)
            self.assertEqual(chain, expected)

    def test_shared_exceptions_do_not_create_a_cycle(self) -> None:
        shared = ValueError()

        @retry(retry_on_exceptions=(RuntimeError, ValueError), max_calls_total=3)
        def shared_cause() -> None:
            raise RuntimeError() from shared

        @retry(retry_on_exceptions=(RuntimeError, ValueError), max_calls_total=3)
        def same_exception() -> None:
            raise shared

        for function in (shared_cause, same_exception):
            with retry_immediately(), self.assertRaises((RuntimeError, ValueError)):
                function()

            self.assertIsNone(shared.__cause__)


if __name__ == "__main__":
    unittest.main()
