from app.clients.member_access_client import has_active_subscription
from app.clients.realtime_speech_client import synthesize_speech


async def synthesize_ar_reply(text: str, authorization: str) -> bytes | None:
    if not await has_active_subscription(authorization):
        return None
    return await synthesize_speech(text)
