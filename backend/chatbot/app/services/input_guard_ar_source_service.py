"""Register a Catalog-bound client report, without a model or renderer claim."""

import asyncio
import json
import math
from hashlib import sha256
from uuid import uuid4

from app.clients.catalog_client import get_catalog_client
from app.core.errors import ApiError, UpstreamError
from app.repositories.chat_session_repository import get_chat_sessions
from app.repositories.owner_deletion_repository import legacy_owner_access
from app.repositories.session_input_guard_repository import SessionInputGuardRepository
from app.schemas.input_guard_ar_source import (
    AR_SELECTION_ZONES,
    GuardArCatalogSelection,
    GuardArRegistration,
    registered_selection,
)


class InputGuardArSourceService:
    def __init__(self, repo, catalog, *, owner_access=legacy_owner_access):
        self.repo, self.catalog, self.owner_access = repo, catalog, owner_access

    async def register(self, owner, registration, *, deadline=None):
        if deadline is None:
            # Bound the whole registration to the Catalog client's existing 15s default.
            deadline = asyncio.get_running_loop().time() + 15
        if (
            not isinstance(owner, str)
            or not owner.startswith(("guest:", "user:"))
            or type(deadline) not in (int, float)
            or not math.isfinite(deadline)
        ):
            raise ValueError("AR registration requires a bounded server principal")
        owner_id = owner.removeprefix("user:") if owner.startswith("user:") else None
        request_id = uuid4()
        try:
            registration = GuardArRegistration.model_validate(registration.model_dump(mode="json"))
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError
            async with asyncio.timeout_at(deadline) as timeout:
                async with self.owner_access(owner_id):
                    await self.repo.read_scope(owner, registration.guard_context, request_id)
                products, selections = {}, []
                for zone in AR_SELECTION_ZONES:
                    selection = registered_selection(registration.ar_context, zone)
                    if selection is None:
                        continue
                    if self.catalog is None:
                        raise ApiError(503, "Catalog unavailable", "catalog_unavailable")
                    if selection.product_id not in products:
                        products[selection.product_id] = await self.catalog.get_product(
                            selection.product_id,
                        )
                    product = products[selection.product_id]
                    if (
                        product is None
                        or product.id != selection.product_id
                        or sum(s.id == selection.shade_id for s in product.shades) != 1
                    ):
                        raise ApiError(409, "AR selection unavailable", "ar_source_conflict")
                    selections.append(
                        GuardArCatalogSelection(
                            zone=zone,
                            product_id=product.id,
                            shade_id=selection.shade_id,
                            label=product.name,
                            catalog_fingerprint=sha256(
                                json.dumps(
                                    product.model_dump(mode="json"),
                                    sort_keys=True,
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                    allow_nan=False,
                                ).encode()
                            ).hexdigest(),
                        )
                    )
                # Do not hold the owner PG transaction during Catalog HTTP.
                async with self.owner_access(owner_id):
                    if timeout.expired() or asyncio.get_running_loop().time() >= deadline:
                        raise TimeoutError
                    reference = await self.repo.register_ar_state(
                        owner,
                        registration.guard_context,
                        registration.ar_session_id,
                        registration.ar_context,
                        selections,
                    )
                    if timeout.expired() or asyncio.get_running_loop().time() >= deadline:
                        raise TimeoutError
                    return reference
        except TimeoutError as exc:
            raise ApiError(503, "AR registration timed out", "guard_context_unavailable") from exc
        except (UpstreamError, ValueError, TypeError) as exc:
            raise ApiError(503, "AR registration unavailable", "guard_context_unavailable") from exc


def get_guard_ar_source_service():
    sessions = get_chat_sessions()
    sessions.available()
    return InputGuardArSourceService(
        SessionInputGuardRepository(sessions.client, sessions.ttl_seconds),
        get_catalog_client(),
    )
