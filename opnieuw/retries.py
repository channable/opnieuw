# Opnieuw: Retries for humans
# Copyright 2019 Channable
#
# Licensed under the 3-clause BSD license, see the LICENSE file in the repository root.

# pylint: disable=raising-bad-type

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import random
import sys
import time
import warnings
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Awaitable, ParamSpec, TypeVar, cast, overload

if sys.version_info < (3, 13):
    from typing_extensions import deprecated
else:
    from warnings import deprecated

from .clock import Clock, MonotonicClock

logger = logging.getLogger(__name__)

R = TypeVar("R")
P = ParamSpec("P")


def calculate_exponential_multiplier(
    max_calls_total: int, retry_window_after_first_call_in_seconds: int
) -> float:
    r"""
    Solve the following equation for `m`:
        \sum_{k=0}^{n} m 2^k = <retry_window_after_first_call_in_seconds>

    where `n` is the number of attempts. Since we start at `k=0`, then
    `n = max_calls_total - 2`.

    An example:
        Let `max_calls_total = 4` and `retry_window_after_first_call_in_seconds = 120`,
        then we have:
            \sum_{k=0}^{4 - 2} m 2^k = 120

        which expands into:
            m * 2^0 + m * 2^1 + m * 2^2 = 120
            m + 2m + 4m = 120
            7m = 120
            m = 120 / 7

    If we take a partial sum of this geometric sequence, we can simplify the equation:
        \sum_{k=0}^{n-1} 2^k ≈ 2^{max_calls_total - 1} - 1

    Using the example from above, we have:
        2^{4 - 1} -1 = 7

        ∴ 7m = 120 => m = 120 / 7
    """

    count = 2.0 ** (max_calls_total - 1) - 1
    multiplier = retry_window_after_first_call_in_seconds / max(count, 1)

    return multiplier


class BackoffCalculator:
    """
    Class responsible for calculating backoff periods.

    Will consider the maximum amount of backoffs and a maximum backoff window.
    """

    def __init__(
        self,
        clock: Clock,
        max_calls_total: int,
        retry_window_after_first_call_in_seconds: int,
    ) -> None:
        self.clock = clock
        self.max_calls_total = max_calls_total
        self.deadline_second = (
            self.clock.seconds_since_epoch() + retry_window_after_first_call_in_seconds
        )
        self.base_in_seconds = calculate_exponential_multiplier(
            max_calls_total, retry_window_after_first_call_in_seconds
        )
        self.backoffs = 0

    def get_backoff(self, exception: Exception | None = None) -> float | None:
        """
        Return the amount of seconds to backoff.

        None indicates that there should be no more backoffs. The retry decorators
        are responsible for raising the last exception if None is returned.
        The exception parameter is provided to allow for logging of the exception type
        that caused the backoff, which can be useful for debugging purposes.
        """
        backoff_seconds = self.base_in_seconds * 2**self.backoffs
        jittered_backoff = random.uniform(0.0, backoff_seconds)

        exception_name = type(exception).__name__ if exception is not None else "N/A"

        self.backoffs += 1
        if self.backoffs >= self.max_calls_total:
            logger.debug(
                f"Used up all {self.backoffs} retries. "
                f"Would have retried due to exception type: {exception_name}."
            )
            return None

        remaining_window = self.deadline_second - self.clock.seconds_since_epoch()
        if jittered_backoff > remaining_window:
            logger.debug(
                f"Next attempt would be after retry deadline (remaining window: {remaining_window:.3f}s), not retrying. "
                f"Would have retried due to exception type: {exception_name}."
            )
            return None

        logger.debug(
            f"Backoff for {jittered_backoff:.3f} seconds after attempt {self.backoffs}/{self.max_calls_total} "
            f"(remaining window: {remaining_window:.3f}s). "
            f"Will retry due to exception type: {exception_name}."
        )

        return jittered_backoff


def _cause_chain(exception: BaseException) -> list[BaseException]:
    """Return the exception followed by its explicit causes."""
    chain: list[BaseException] = []
    current: BaseException | None = exception
    while current is not None and not any(current is seen for seen in chain):
        chain.append(current)
        current = current.__cause__
    return chain


def _chain_previous_attempt(
    exception: BaseException, previous_attempt: BaseException
) -> None:
    """
    Add the exception of the previous attempt to the end of the cause chain of `exception`.

    This keeps the cause of an exception that was raised with `raise ... from ...`.
    Nothing is added when both attempts share an exception, as that would create a cycle.
    """
    chain = _cause_chain(exception)
    previous_chain = _cause_chain(previous_attempt)
    if not any(a is b for a in chain for b in previous_chain):
        chain[-1].__cause__ = previous_attempt


__backoff_namespaces: dict[
    str | None, ContextVar[type[BackoffCalculator]]
] = defaultdict(
    lambda: ContextVar("opnieuw_default_backoff_state", default=BackoffCalculator)
)


def _get_backoff_calculator_class(namespace: str | None) -> type[BackoffCalculator]:
    return __backoff_namespaces[namespace].get()


@contextmanager
def replace_backoff_calculator(
    state: type[BackoffCalculator], *, namespace: str | None = None
) -> Iterator[None]:
    """
    A context manager that replaces calculator of the specified namespace with the
    given `BackoffCalculator`.
    This can be useful to customize the retry behavior, such as disabling the sleep
    interval during tests (see `opnieuw.test_util.retry_immediately`).

    Note: the backoff calculator is context-local, meaning that changing the calculator
    in a thread or asyncio task will not bleed to other threads or asyncio tasks.
    See https://docs.python.org/3/library/contextvars.html for more details.
    """
    token = __backoff_namespaces[namespace].set(state)
    try:
        yield
    finally:
        __backoff_namespaces[namespace].reset(token)


def retry(
    *,
    retry_on_exceptions: type[Exception] | tuple[type[Exception], ...],
    max_calls_total: int = 3,
    retry_window_after_first_call_in_seconds: int = 60,
    namespace: str | None = None,
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """
    Retry a function using a Full Jitter exponential backoff.

    This function exposes four settings:

     - `retry_on_exceptions` - A tuple of exception types to retry on.
     - `max_calls_total` - The maximum number of calls of the decorated
       function, in total. Includes the initial call and all retries.
     - `retry_window_after_first_call_in_seconds` - The number of seconds to
       spread out the retries over after the first call.
     - `namespace` - A name with which the wait behavior can be controlled
       using the `opnieuw.test_util.retry_immediately` contextmanager.

    This function will:

     - Calculate how to fit `max_calls_total` executions of function in the
       retry window with exponential backoff and jitter.
     - Call the decorated function until it either succeeds or the retry window
       is over.

    This function will NOT:

     - Time the execution of the decorated function. It assumes its execution
       is instant.
     - Interrupt execution of the decorated function once the retry window is
       over.
     - Guarantee that `max_calls_total` is actually reached. Once the retry
       window is over, no new calls will be made. Once the function executes
       successfully, no new calls will be made.
     - Guarantee that `retry_window_after_first_call_seconds` have passed after
       `max_calls_total` have been made. The expected time is after `0.5 *
       retry_window_after_first_call`. The actual wait time is sampled
       uniformly from [0, base_delay * 2 ^ i], which has an expected value of
       half the size of the interval.

    You can read this code as:

        @retry(
            retry_on_exceptions=(FooError, SomeOtherError),
            max_calls_total=3,
            retry_window_after_first_call_in_seconds=60,
        )
        def foo() -> None:
            pass

    Call `foo()` at most 3 times. If `foo()` raises either `FooError`, or
    `SomeOtherError` attempt 2 more times over a period of 60 seconds. If 60
    seconds have elapsed after the first retry, the second retry is not
    scheduled.

    This decorator can wrap both sync and async Python functions.

    Opnieuw is based on a retry algorithm off of:
        https://aws.amazon.com/blogs/architecture/exponential-backoff-and-jitter/
    """

    if retry_window_after_first_call_in_seconds < 0:
        warnings.warn(
            f"`retry_window_after_first_call_in_seconds` must be non-negative, got {retry_window_after_first_call_in_seconds}",
            UserWarning,
            stacklevel=2,
        )

    if max_calls_total < 2:
        warnings.warn(
            "`max_calls_total` should at least be 2 for `opnieuw` to retry. "
            f"It is set to '{max_calls_total}'. If you want to retry without delay "
            "consider using `opnieuw.test_util.retry_immediately`. If you do not "
            "want any retries consider using `opnieuw.util.no_retries`.",
            UserWarning,
            stacklevel=2,
        )

    @overload
    def decorator(f: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]: ...


    @overload
    def decorator(f: Callable[P, R]) -> Callable[P, R]: ...


    def decorator(f: Callable[P, R]) -> Callable[P, R] | Callable[P, Awaitable[R]]:
        if inspect.iscoroutinefunction(f):
            async def async_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
                backoff_calculator = _get_backoff_calculator_class(namespace)(
                    MonotonicClock(),
                    max_calls_total=max_calls_total,
                    retry_window_after_first_call_in_seconds=retry_window_after_first_call_in_seconds,
                )

                last_exception = None
                while True:
                    try:
                        # Mypy currently does not propagate type-narrowing info from outside this asyc def
                        # to its body.
                        # Therefore, the following cast is necessary.
                        # You can find a longer writeup on StackOverflow: https://stackoverflow.com/a/75439065/1067339
                        # The linked-to issue (https://github.com/python/mypy/issues/2608) is nowadays closed;
                        # MyPy accepts the following in non-strict mode but the cast is still necessary in strict mode.
                        #
                        # This cast is sound because of the `inspect.iscoroutinefunction(f)` above.
                        return await cast(Awaitable[R], f(*args, **kwargs))
                    except Exception as e:
                        if last_exception is not None:
                            _chain_previous_attempt(e, last_exception)

                        last_exception = e
                        if not isinstance(e, retry_on_exceptions):
                            raise

                        if (sleep_seconds := backoff_calculator.get_backoff(e)) is None:
                            raise

                        await asyncio.sleep(sleep_seconds)
            return functools.wraps(f)(async_wrapper)
        else:
            def sync_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
                backoff_calculator = _get_backoff_calculator_class(namespace)(
                    MonotonicClock(),
                    max_calls_total=max_calls_total,
                    retry_window_after_first_call_in_seconds=retry_window_after_first_call_in_seconds,
                )

                last_exception = None
                while True:
                    try:
                        return f(*args, **kwargs)
                    except Exception as e:
                        if last_exception is not None:
                            _chain_previous_attempt(e, last_exception)

                        last_exception = e
                        if not isinstance(e, retry_on_exceptions):
                            raise

                        if (sleep_seconds := backoff_calculator.get_backoff(e)) is None:
                            raise

                        time.sleep(sleep_seconds)
            return functools.wraps(f)(sync_wrapper)
    return decorator

# We expose `retry_async` for backwards-compatibility.
# However, nowadays the main `retry` decorator is able
# to accept both sync and async functions directly.
@deprecated("Use the normal `retry` instead, as works for both sync and async functions", category=None)
def retry_async(
    *,
    retry_on_exceptions: type[Exception] | tuple[type[Exception], ...],
    max_calls_total: int = 3,
    retry_window_after_first_call_in_seconds: int = 60,
    namespace: str | None = None,
) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    """
    Functionally the same as `retry`.

    In the past, async functions required using `retry_async`,
    but nowadays the main `retry` decorator can be used
    for both sync and async functions.
    """
    if retry_window_after_first_call_in_seconds < 0:
        warnings.warn(
            f"`retry_window_after_first_call_in_seconds` must be non-negative, got {retry_window_after_first_call_in_seconds}",
            UserWarning,
            stacklevel=2,
        )

    if max_calls_total < 2:
        warnings.warn(
            "`max_calls_total` should at least be 2 for `opnieuw` to retry. "
            f"It is set to '{max_calls_total}'. If you want to retry without delay "
            "consider using `opnieuw.test_util.retry_immediately`. If you do not "
            "want any retries consider using `opnieuw.util.no_retries`.",
            UserWarning,
            stacklevel=2,
        )

    return retry(
        retry_on_exceptions=retry_on_exceptions,
        max_calls_total=max_calls_total,
        retry_window_after_first_call_in_seconds=retry_window_after_first_call_in_seconds,
        namespace=namespace
    )
