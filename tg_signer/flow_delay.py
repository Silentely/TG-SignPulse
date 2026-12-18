"""线性调试与 PulseFlow 延时节点共用的区间校验和采样。"""

import math
import random

MAX_DEBUG_DELAY_SECONDS = 300


def delay_seconds_bounds(value: float | str) -> tuple[float] | tuple[float, float]:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        if isinstance(value, str):
            bounds = value.split("-")
            if len(bounds) == 2:
                start, end = map(float, bounds)
                if all(math.isfinite(bound) and bound >= 0 for bound in (start, end)):
                    return min(start, end), max(start, end)
        raise ValueError("延时必须是秒数或非负秒数区间") from None
    if not math.isfinite(seconds):
        raise ValueError("延时秒数必须为有限值")
    return (seconds,)


def normalize_delay_seconds(
    value: float | str, *, limits: tuple[float, float] | None = None
) -> float | str:
    bounds = delay_seconds_bounds(value)
    if limits is not None and not (limits[0] <= bounds[0] <= bounds[-1] <= limits[1]):
        raise ValueError(
            f"延时卡片的秒数或区间必须在 {limits[0]} 到 {limits[1]} 秒之间"
        )
    return str(value).strip() if len(bounds) == 2 else bounds[0]


def sample_delay_seconds(value: float | str) -> float:
    bounds = delay_seconds_bounds(value)
    return random.uniform(bounds[0], bounds[1]) if len(bounds) == 2 else bounds[0]
