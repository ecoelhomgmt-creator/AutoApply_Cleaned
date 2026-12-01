"""
Internal interaction timing.
"""
import random
import time


def wait(lo: float = 0.25, hi: float = 0.9) -> None:
    time.sleep(random.uniform(lo, hi))
