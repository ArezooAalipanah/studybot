from __future__ import annotations

import base64
import io
import json
import logging
import os
from typing import Any, Awaitable, Callable

from openai import AsyncOpenAI

from config import Config

log = logging.getLogger("remy.llm")

ToolExecutor = Callable[[str, dict[str, Any]], Awaitable[str]]


class LLMClient:
    """Thin, provider-agnostic LLM client.

    Defaults to OpenAI, supports any OpenAI-compatible endpoint (Gemini OpenAI-compat,
    OpenRouter, local models) via LLM_BASE_URL, and can swap to Anthropic cleanly.
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._client: AsyncOpenAI | None = None
        self._audio_client: AsyncOpenAI | None = None

    @property
    def client(self) -> AsyncOpenAI:
        if self._client is None:
            kwargs: dict[str, Any] = {}
            if self.cfg.llm_api_key:
                kwargs["api_key"] = self.cfg.llm_api_key
            if self.cfg.llm_base_url:
                kwargs["base_url"] = self.cfg.llm_base_url
            self._client = AsyncOpenAI(**kwargs)
        return self._client

    @property
    def audio_client(self) -> AsyncOpenAI:
        if self._audio_client is None:
            if self.cfg.llm_base_url and os.environ.get("OPENAI_API_KEY", "").strip():
                self._audio_client = AsyncOpenAI()
            else:
                self._audio_client = self.client
        return self._audio_client

    def pick_model(self, tier: str = "smart") -> str:
        if tier == "fast" and self.cfg.fast_model:
            return self.cfg.fast_model
        return self.cfg.model

    async def run_chat(
        self,
        system: str,
        history: list[dict[str, str]],
        user_text: str,
        tools: list[dict[str, Any]],
        execute_tool: ToolExecutor,
        *,
        image_bytes: bytes | None = None,
        image_mime: str = "image/jpeg",
        tier: str = "smart",
        max_rounds: int = 10,
    ) -> str:
        user_content: Any = user_text
        if image_bytes:
            b64 = base64.b64encode(image_bytes).decode("ascii")
            user_content = [
                {"type": "text", "text": user_text or "Analyze this image and use your tools as appropriate."},
                {"type": "image_url", "image_url": {"url": f"data:{image_mime};base64,{b64}"}},
            ]

        msgs: list[Any] = (
            [{"role": "system", "content": system}]
            + history
            + [{"role": "user", "content": user_content}]
        )
        model = self.pick_model(tier)
        reply = ""

        for _ in range(max_rounds):
            req: dict[str, Any] = {"model": model, "messages": msgs}
            if tools:
                req["tools"] = tools
                # OpenAI gpt-6-* / luna models require reasoning_effort="none" for function tools on /v1/chat/completions
                if "luna" in model.lower() or model.lower().startswith("gpt-6"):
                    req["reasoning_effort"] = "none"
            resp = await self.client.chat.completions.create(**req)
            msg = resp.choices[0].message
            if not msg.tool_calls:
                reply = msg.content or ""
                break
            # Serialize assistant tool-call turn as a clean plain dict (avoids LiteLLM/Claude/vLLM proxy quirks)
            msgs.append(
                {
                    "role": "assistant",
                    "content": msg.content or "",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments or "{}",
                            },
                        }
                        for tc in msg.tool_calls
                    ],
                }
            )
            for tc in msg.tool_calls:
                try:
                    raw_args = tc.function.arguments or "{}"
                    parsed = json.loads(raw_args)
                    out = await execute_tool(tc.function.name, parsed)
                except Exception as ex:
                    log.exception("tool %s failed", tc.function.name)
                    out = f"Error: {ex}"
                msgs.append({"role": "tool", "tool_call_id": tc.id, "content": str(out)})
        return reply

    async def transcribe_audio(self, audio_bytes: bytes, filename: str = "voice.ogg") -> str:
        """Transcribe a Telegram voice note or audio file to text."""
        bio = io.BytesIO(audio_bytes)
        bio.name = filename
        for model in (self.cfg.transcribe_model, "whisper-1"):
            try:
                bio.seek(0)
                resp = await self.audio_client.audio.transcriptions.create(model=model, file=bio)
                text = getattr(resp, "text", "") or ""
                if text.strip():
                    return text.strip()
            except Exception as ex:
                log.warning("transcription with %s failed: %s", model, ex)
        raise RuntimeError("Audio transcription failed for all configured models.")
