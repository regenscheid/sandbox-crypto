# SPDX-License-Identifier: MIT
"""Checking that work takes time linear in its text, on any machine."""

from __future__ import annotations

import time
import timeit
from collections.abc import Callable
from functools import partial

FACTOR = 64
"""How much longer the longer of the two compared texts is."""


def assert_linear(
    work: Callable[[str], object],
    unit: str,
    opening: str = "",
    closing: str = "",
    *,
    size: int = 65_536,
) -> None:
    """``work`` takes time linear in ``size`` characters of ``unit`` repeated, between
    ``opening`` and ``closing``.

    Its cost is compared with that on a text 64 times shorter, not with a number of seconds,
    which would measure the machine too. Linear work costs about 64 times as much (at most 95
    measured, where a long text leaves the CPU's caches), quadratic work up to 4,096 times;
    four times linear is refused. Quadratic work that is cheap for each character, such as
    slicing, shows only on a long text. The cost is the least CPU time of three tries with
    garbage collection off (``timeit``), so neither waiting for a CPU nor a collection of all
    that a long test run has left, half a second and more, counts.
    """
    short, long = (
        min(
            timeit.repeat(
                partial(work, opening + unit * (length // len(unit)) + closing),
                timer=time.thread_time,
                number=1,
                repeat=3,
            )
        )
        for length in (size // FACTOR, size)
    )
    if long >= 4 * FACTOR * short:
        raise AssertionError(f"{long / short:.0f} times the cost for {FACTOR} times the text")
