"""Reproducible landing scenarios, independent of feed and of order iteration."""
from collections import defaultdict, deque
from dataclasses import dataclass
import math
import random

PROFILES = {"mainnet": (162, 1055), "netticode": (139, 480)}


@dataclass(frozen=True)
class Timing:
    profile: str = "fixed"
    fill: str = "next"
    seed: int = 42
    overhead_ms: int = 0

    def __post_init__(self):
        if self.profile not in (*PROFILES, "fixed") or self.fill not in ("next", "deadline"):
            raise ValueError("Неизвестная модель задержки")
        if type(self.seed) is not int or type(self.overhead_ms) is not int or self.overhead_ms < 0:
            raise ValueError("Некорректный seed или overhead-ms")

    def delay(self, event, side, fixed):
        if self.profile == "fixed":
            return fixed + self.overhead_ms
        median, p95 = PROFILES[self.profile]
        sigma = math.log(p95 / median) / 1.6448536269514722
        # Both profiles share the same quantile for a given decision and seed.
        key = (self.seed, event.mint, event.slot, event.index, side)
        z = random.Random(str(key)).normalvariate(0, 1)
        return self.overhead_ms + max(1, round(median * math.exp(sigma*z)))


def percentiles(seq):
    x = sorted(seq)
    if not x:
        return {"n": 0}
    return dict(n=len(x), **{f"p{p}": round(x[math.ceil(p*len(x)/100)-1], 3)
                            for p in (50, 95, 99)})


class Metrics:
    def __init__(self):
        self.samples = defaultdict(lambda: deque(maxlen=4096))

    def observe(self, key, ms):
        self.samples[key].append(ms)

    def report(self):
        return {key: percentiles(vals) for key, vals in self.samples.items()}
