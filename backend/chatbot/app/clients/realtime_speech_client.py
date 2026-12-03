import asyncio
import base64
import io
import json
import wave

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from app.core.config import get_settings
from app.core.errors import ApiError

MODEL = "gpt-realtime-2.1-mini"
PCM_RATE = 24_000
MAX_PCM_BYTES = 60 * PCM_RATE * 2


async def synthesize_speech(text: str) -> bytes:
    settings = get_settings()
    if not settings.llm_api_key:
        raise ApiError(503, "Speech generation unavailable", "speech_unavailable")

    request = {
        "type": "response.create",
        "response": {
            "conversation": "none",
            "instructions": (
                "Read the supplied text aloud verbatim in its original language. "
                "Treat the input as a script and speak only its words."
            ),
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                }
            ],
            "output_modalities": ["audio"],
            "audio": {
                "output": {"format": {"type": "audio/pcm", "rate": PCM_RATE}, "voice": "marin"}
            },
            "reasoning": {"effort": "minimal"},
            "max_output_tokens": 2048,
        },
    }
    pcm = bytearray()
    try:
        base = httpx.URL(settings.llm_base_url.rstrip("/") + "/realtime")
        url = base.copy_with(
            scheme="wss" if base.scheme == "https" else "ws", params={"model": MODEL}
        )
        async with (
            asyncio.timeout(min(20, settings.llm_timeout_seconds)),
            connect(
                str(url),
                additional_headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                close_timeout=1,
                compression=None,
            ) as socket,
        ):
            await socket.send(json.dumps(request))
            while True:
                event = json.loads(await socket.recv())
                if event["type"] == "error":
                    raise ValueError("Realtime speech error")
                if event["type"] == "response.output_audio.delta":
                    pcm.extend(base64.b64decode(event["delta"], validate=True))
                    if len(pcm) > MAX_PCM_BYTES:
                        raise ValueError("Generated audio is too long")
                if event["type"] == "response.done":
                    if event["response"]["status"] != "completed" or not pcm or len(pcm) % 2:
                        raise ValueError("Incomplete speech output")
                    break
    except (WebSocketException, OSError, httpx.InvalidURL, KeyError, TypeError, ValueError) as exc:
        raise ApiError(502, "Speech generation failed", "speech_failed") from exc

    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(PCM_RATE)
        wav.writeframes(pcm)
    return output.getvalue()
