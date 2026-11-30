from redis.asyncio import Redis

from app.schemas.chat_ops import ChatTraffic, TrafficKind, TrafficTotals

_MINUTES_PER_HOUR = 60
_WINDOW_MINUTES = 24 * _MINUTES_PER_HOUR
_METRICS = ("requests", "server_errors", "latency_ms")


def _hour_key(minute: int) -> str:
    return f"vishue:chat:ops:v1:{minute // _MINUTES_PER_HOUR}"


async def record_chat_request(
    redis: Redis, *, minute: int, kind: TrafficKind, status: int, latency_ms: int
) -> None:
    key = _hour_key(minute)
    prefix = f"{kind}:{minute % _MINUTES_PER_HOUR}"
    hour_end = (minute // _MINUTES_PER_HOUR + 1) * _MINUTES_PER_HOUR
    async with redis.pipeline(transaction=True) as pipe:
        pipe.hincrby(key, f"{prefix}:requests", 1)
        if 500 <= status < 600:
            pipe.hincrby(key, f"{prefix}:server_errors", 1)
        pipe.hincrby(key, f"{prefix}:latency_ms", latency_ms)
        pipe.expireat(key, (hour_end + _WINDOW_MINUTES) * 60)
        await pipe.execute()


async def read_chat_traffic(redis: Redis, *, minute: int) -> ChatTraffic:
    first = minute - _WINDOW_MINUTES + 1
    hours = range(first // _MINUTES_PER_HOUR, minute // _MINUTES_PER_HOUR + 1)
    async with redis.pipeline(transaction=False) as pipe:
        for hour in hours:
            pipe.hgetall(_hour_key(hour * _MINUTES_PER_HOUR))
        rows = await pipe.execute()
    counts = {kind: dict.fromkeys(_METRICS, 0) for kind in ("regular", "smoke")}
    for hour, row in zip(hours, rows, strict=True):
        for field, value in row.items():
            kind, offset, metric = field.split(":")
            sample = hour * _MINUTES_PER_HOUR + int(offset)
            if first <= sample <= minute:
                counts[kind][metric] += int(value)

    def totals(values: dict[str, int]) -> TrafficTotals:
        requests = values["requests"]
        return TrafficTotals(
            requests=requests,
            server_errors=values["server_errors"],
            average_latency_ms=round(values["latency_ms"] / requests, 1) if requests else None,
        )

    return ChatTraffic(regular=totals(counts["regular"]), smoke=totals(counts["smoke"]))
