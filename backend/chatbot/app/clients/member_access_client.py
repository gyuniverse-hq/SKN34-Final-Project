import httpx

from app.core.config import get_settings
from app.core.errors import ApiError


async def has_active_subscription(authorization: str) -> bool:
    base_url = get_settings().catalog_api_url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(
                f"{base_url}/api/me/skin-access", headers={"Authorization": authorization}
            )
            response.raise_for_status()
            subscribed = response.json()["subscribed"]
            if not isinstance(subscribed, bool):
                raise ValueError("Invalid subscription status")
            return subscribed
    except (httpx.HTTPError, httpx.InvalidURL, KeyError, TypeError, ValueError) as exc:
        raise ApiError(503, "Membership status unavailable", "membership_unavailable") from exc
