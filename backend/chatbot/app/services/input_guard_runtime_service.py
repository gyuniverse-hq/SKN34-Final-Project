"""App-owned, default-off Guard composition; no provider calls at startup."""

import json
import math
from hashlib import sha256
from pathlib import Path

from fastapi import Request

from app.clients.input_guard_client import create_input_guard_client, validate_questions
from app.core.config import get_settings
from app.core.errors import ApiError
from app.repositories.chat_session_repository import get_chat_sessions
from app.services.input_guard_gateway_service import InputGuardGateway
from app.services.input_guard_qualification_service import (
    qualification_main_version,
    qualification_questions,
)
from app.services.input_guard_service import InputGuardService

_RESOURCES = Path(__file__).resolve().parents[1] / "resources"
_CONTRACT_HASHES = {
    "input_guard_main.json": "6b2baae3c5de293166b1aad09ca9bf46841ea8885ad4ae666e0007a50357fcb6",
    "input_guard_qualification.json": (
        "6390fa1cf6f7b67a6ceb93806a1d17286297b7b166ce676b2af37234d699c9a7"
    ),
}
POLICY_VERSION = "input-guard-98-99-v3"


def runtime_signature(settings):
    """Private app state only; SecretStr is never sent to models, responses or logs."""
    enabled = getattr(settings, "input_guard_enabled", False)
    if type(enabled) is not bool:
        raise ValueError("Invalid Input Guard activation flag")
    if not enabled:
        return (False,)
    adverse_status_receipt = getattr(settings, "input_guard_adverse_status_receipt_enabled", False)
    if type(adverse_status_receipt) is not bool:
        raise ValueError("Invalid adverse status receipt activation flag")
    return (
        True,
        getattr(settings, "input_guard_api_key", None),
        getattr(settings, "input_guard_provider_timeout_seconds", None),
        getattr(settings, "input_guard_inspection_seconds", None),
        getattr(settings, "input_guard_parent_seconds", None),
        adverse_status_receipt,
    )


def _contracts():
    values = []
    for name, expected in _CONTRACT_HASHES.items():
        raw = (_RESOURCES / name).read_bytes().replace(b"\r\n", b"\n")
        if sha256(raw).hexdigest() != expected:
            raise ValueError("Input Guard question contract changed")
        values.append(json.loads(raw))
    main, candidate = values
    main = validate_questions(main, contract_version=3)
    version = sha256(
        json.dumps(
            main,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    ).hexdigest()
    if qualification_main_version(candidate) != version:
        raise ValueError("Input Guard question versions differ")
    qualification_questions(candidate, ())
    return main, candidate


async def build_input_guard_gateway() -> InputGuardGateway | None:
    client = None
    try:
        signature = runtime_signature(get_settings())
        if signature == (False,):
            return None
        _, secret, provider, inspection, parent, adverse_status_receipt = signature
        if (
            secret is None
            or not len(secret)
            or any(
                type(value) not in (int, float) or not math.isfinite(value) or value <= 0
                for value in (provider, inspection, parent)
            )
            or not provider <= inspection < parent
        ):
            raise ValueError("Explicit bounded Input Guard settings required")
        sessions = get_chat_sessions()
        sessions.available()
        if type(sessions.ttl_seconds) is not int or not parent < sessions.ttl_seconds <= 600:
            raise ValueError("Input Guard parent must fit existing session retention")
        main, candidate = _contracts()
        client = create_input_guard_client(timeout_seconds=provider)
        engine = InputGuardService(
            client,
            main,
            policy_version=POLICY_VERSION,
            contract_version=3,
            adverse_status_receipt_enabled=adverse_status_receipt,
        )
        return InputGuardGateway(
            engine,
            candidate,
            inspection_seconds=inspection,
            parent_seconds=parent,
        )
    except BaseException as exc:
        if client is not None:
            await client.aclose()
        if not isinstance(exc, Exception):
            raise
        raise RuntimeError("Input Guard configuration or runtime unavailable") from None


def get_input_guard_gateway(request: Request) -> InputGuardGateway | None:
    state = request.app.state
    try:
        current = runtime_signature(get_settings())
    except ValueError:
        raise ApiError(
            503,
            "Chat is temporarily unavailable",
            "guard_runtime_unavailable",
        ) from None
    if not getattr(state, "input_guard_initialized", False):
        if current == (False,):
            return None
        raise ApiError(503, "Chat is temporarily unavailable", "guard_runtime_unavailable")
    gateway = getattr(state, "input_guard_gateway", None)
    if (
        current != state.input_guard_signature
        or (current != (False,) and not isinstance(gateway, InputGuardGateway))
        or (current == (False,) and gateway is not None)
    ):
        raise ApiError(503, "Chat is temporarily unavailable", "guard_runtime_unavailable")
    return gateway
