from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

TrafficKind = Literal["regular", "smoke"]


class TrafficTotals(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    requests: int = Field(ge=0)
    server_errors: int = Field(ge=0)
    average_latency_ms: float | None = Field(default=None, ge=0)


class ChatTraffic(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    window_hours: Literal[24] = 24
    regular: TrafficTotals
    smoke: TrafficTotals


class ModelUsage(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    calls: int = Field(ge=0)
    tokens: int | None = Field(default=None, ge=0)
    cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
