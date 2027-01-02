"""Optional LLM-powered coaching: generates natural language tips from batched alerts.

Defaults to a local Ollama instance. A preconfigured OpenAI-compatible option
(Muse-Glimmer) can be selected with ``preset="muse-glimmer"``.
"""

import logging

try:
    import httpx
except ImportError:
    httpx = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You are a racing engineer. Given these telemetry alerts and lap data, "
    "give ONE specific coaching tip in under 30 words. Be direct."
)

# Preconfigured OpenAI-compatible backends. Muse-Glimmer is text-only, always
# thinks before answering, and needs its own server (ExLlamaV3 through
# TabbyAPI, about 8.7 GB of free GPU memory); it is not an Ollama model.
PRESETS = {
    "muse-glimmer": {
        "provider": "openai",
        "base_url": "http://127.0.0.1:8020/v1",
        "model": "muse-glimmer",
        "max_tokens": 4096,
        "reasoning_effort": "low",
        "timeout": 600.0,
    },
}


class LLMCoach:
    """Sends batched alerts to a local LLM and returns a coaching tip."""

    def __init__(
        self,
        enabled: bool = False,
        model: str = "qwen3.5:35b-a3b",
        ollama_url: str = "http://localhost:11434",
        preset: str | None = None,
        base_url: str | None = None,
    ) -> None:
        self.enabled = enabled
        self.preset = preset
        self.provider = "ollama"
        self.model = model
        self.ollama_url = ollama_url.rstrip("/")
        self.base_url: str | None = None
        self.max_tokens: int | None = None
        self.reasoning_effort: str | None = None
        self.timeout = 30.0

        if preset is not None:
            if preset not in PRESETS:
                raise ValueError(
                    f"unknown LLM preset {preset!r}; available: {', '.join(sorted(PRESETS))}"
                )
            config = PRESETS[preset]
            self.provider = config["provider"]
            self.base_url = (base_url or config["base_url"]).rstrip("/")
            self.model = config["model"]
            self.max_tokens = config["max_tokens"]
            self.reasoning_effort = config["reasoning_effort"]
            self.timeout = config["timeout"]
        elif base_url is not None:
            raise ValueError("base_url is only supported together with a preset")

    def _build_prompt(self, alerts: list[dict], lap_stats: dict) -> str:
        """Format alerts and lap stats into a text prompt for the LLM."""
        lines = ["Telemetry alerts:"]
        for alert in alerts:
            lines.append(f"- [{alert.get('rule', 'unknown')}] {alert.get('message', '')}")

        lines.append("")
        lines.append("Lap stats:")
        for key, value in lap_stats.items():
            lines.append(f"- {key}: {value}")

        return "\n".join(lines)

    async def generate_tip(self, alerts: list[dict], lap_stats: dict) -> dict | None:
        """Generate a coaching tip from alerts and lap data.

        Returns None when disabled, when there are no alerts, when httpx is
        unavailable, or on any network/parsing failure (graceful degradation).
        """
        if not self.enabled or not alerts:
            return None

        if httpx is None:
            return None

        prompt = self._build_prompt(alerts, lap_stats)

        if self.provider == "openai":
            return await self._generate_openai_tip(prompt)

        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{self.ollama_url}/api/generate",
                    json={
                        "model": self.model,
                        "prompt": prompt,
                        "system": SYSTEM_PROMPT,
                        "stream": False,
                    },
                    timeout=30.0,
                )
                response.raise_for_status()
                data = response.json()
                message = data.get("response", "").strip()
                if not message:
                    return None
                return {"type": "llm_tip", "message": message}
        except Exception:
            return None

    async def _generate_openai_tip(self, prompt: str) -> dict | None:
        """Call an OpenAI-compatible chat endpoint and return only the visible answer.

        Muse-Glimmer always thinks first: thinking arrives in
        ``reasoning_content`` and the answer in ``content``. When thinking uses
        up ``max_tokens`` the reply is HTTP 200 with a null ``content`` and
        ``finish_reason: "length"``; retry once with a larger budget and
        otherwise log a warning instead of returning an empty tip.
        """
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ]
        max_tokens = self.max_tokens
        try:
            async with httpx.AsyncClient() as client:
                for attempt in range(2):
                    response = await client.post(
                        f"{self.base_url}/chat/completions",
                        json={
                            "model": self.model,
                            "messages": messages,
                            "max_tokens": max_tokens,
                            "reasoning_effort": self.reasoning_effort,
                            "stream": False,
                        },
                        timeout=self.timeout,
                    )
                    response.raise_for_status()
                    data = response.json()
                    choice = (data.get("choices") or [{}])[0]
                    message = choice.get("message") or {}
                    content = (message.get("content") or "").strip()
                    if content:
                        return {"type": "llm_tip", "message": content}
                    finish_reason = choice.get("finish_reason")
                    if finish_reason != "length":
                        logger.warning(
                            "LLM coach (%s) returned no answer (finish_reason=%s)",
                            self.model,
                            finish_reason,
                        )
                        return None
                    if attempt == 0:
                        max_tokens = min(max_tokens * 2, 8192)
                        logger.warning(
                            "LLM coach (%s) used its token budget thinking; retrying with max_tokens=%d",
                            self.model,
                            max_tokens,
                        )
                logger.warning(
                    "LLM coach (%s) returned no answer after retry (finish_reason=length)",
                    self.model,
                )
                return None
        except Exception as exc:
            logger.warning("LLM coach (%s) request failed: %s", self.model, exc)
            return None
