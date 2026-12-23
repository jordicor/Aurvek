"""Gemini Bidi Live modality pricing for canonical usage reservations."""

import math

from integrations.telephony.realtime_bridge import RealtimeUsage


# https://aistudio.google.com/docs/pricing (December 19, 2026), USD/1M.
TEXT_INPUT_RATE = 0.75
AUDIO_INPUT_RATE = 3.0
VISUAL_INPUT_RATE = 1.0
TEXT_OUTPUT_RATE = 4.5
AUDIO_OUTPUT_RATE = 12.0
SUPPORTED_GEMINI_BIDI_MODELS = frozenset({"gemini-3.8-live", "gemini-4-live", "gemini-live-1"})
CACHE_RATE_FACTOR = .05


def require_supported_model(model: str) -> None:
    if not isinstance(model, str) or model.removeprefix("models/") not in SUPPORTED_GEMINI_BIDI_MODELS:
        raise ValueError("Unsupported Gemini Live model")


def parse_usage(metadata) -> RealtimeUsage:
    """Live totals include tool tokens; thinking is reported separately.

    Modality details omit internal/tool text tokens. Attribute the remainder
    of each authoritative total to text, including output thinking once.
    """
    def count(value):
        value = 0 if value is None else value
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("Invalid Gemini Live token count")
        return value

    def modality_counts(details, total, *, output=False):
        counts = {"text": 0, "audio": 0, "visual": 0}
        for detail in details or ():
            tokens = count(detail.token_count)
            if detail.modality not in ({"TEXT", "AUDIO"} if output else {"TEXT", "AUDIO", "IMAGE", "VIDEO"}):
                raise ValueError("Unsupported Gemini Live billing modality")
            modality = {"TEXT": "text", "AUDIO": "audio", "IMAGE": "visual", "VIDEO": "visual"}[detail.modality]
            counts[modality] += tokens
        if sum(counts.values()) > total:
            raise ValueError("Gemini Live modality counts exceed the total")
        return counts

    inputs = count(metadata.prompt_token_count)
    responses = count(metadata.response_token_count)
    thoughts = count(metadata.thoughts_token_count)
    total = getattr(metadata, "total_token_count", None)
    # The Bidi wire total is prompt + response, excluding separate thoughts.
    if total is not None and count(total) != inputs + responses:
        raise ValueError("Gemini Live token total is inconsistent")
    cached_total = count(getattr(metadata, "cached_content_token_count", None))
    if cached_total > inputs:
        raise ValueError("Gemini Live cached tokens exceed prompt tokens")
    prompt = modality_counts(metadata.prompt_tokens_details, inputs)
    prompt["text"] = inputs - prompt["audio"] - prompt["visual"]
    output = modality_counts(metadata.response_tokens_details, responses, output=True)
    cached = modality_counts(getattr(metadata, "cache_tokens_details", None), cached_total)
    if any(cached[key] > prompt[key] for key in cached):
        raise ValueError("Gemini Live cached modality exceeds its prompt modality")
    remaining = cached_total - sum(cached.values())
    # Without a complete cache breakdown, credit the cheapest available input
    # modalities first. This is a conservative upper cost bound, never underbilling.
    for key in ("text", "visual", "audio"):
        allocated = min(remaining, prompt[key] - cached[key])
        cached[key] += allocated
        remaining -= allocated
    return RealtimeUsage(
        input_tokens=inputs,
        output_tokens=responses + thoughts,
        total_tokens=inputs + responses + thoughts,
        cached_input_tokens=cached_total,
        text_input_tokens=prompt["text"],
        visual_input_tokens=prompt["visual"],
        audio_input_tokens=prompt["audio"],
        cached_text_input_tokens=cached["text"],
        cached_audio_input_tokens=cached["audio"],
        cached_visual_input_tokens=cached["visual"],
        text_output_tokens=responses - output["audio"],
        audio_output_tokens=output["audio"],
        reasoning_output_tokens=thoughts,
    )


def calculate_api_cost(usage: RealtimeUsage) -> float:
    return (
        (usage.text_input_tokens - usage.cached_text_input_tokens * (1 - CACHE_RATE_FACTOR)) * TEXT_INPUT_RATE
        + (usage.audio_input_tokens - usage.cached_audio_input_tokens * (1 - CACHE_RATE_FACTOR)) * AUDIO_INPUT_RATE
        + (usage.visual_input_tokens - usage.cached_visual_input_tokens * (1 - CACHE_RATE_FACTOR)) * VISUAL_INPUT_RATE
        + (usage.text_output_tokens + usage.reasoning_output_tokens) * TEXT_OUTPUT_RATE
        + usage.audio_output_tokens * AUDIO_OUTPUT_RATE
    ) / 1_000_000


DUPLEX_USAGE_KEYS = frozenset({
    "total_audio_seconds", "total_audio_video_seconds", "total_input_tokens",
    "total_cached_tokens", "total_output_tokens", "total_tool_use_tokens",
    "total_thought_tokens", "total_tokens",
})


def validate_duplex_usage_counts(usage: dict) -> None:
    """Validate present counters without assuming a complete cache snapshot."""
    if not isinstance(usage, dict) or set(usage) - DUPLEX_USAGE_KEYS:
        raise ValueError("Unsupported Gemini Duplex usage")
    for key, value in usage.items():
        if (type(value) not in (int, float) or not math.isfinite(value) or value < 0
                or key.endswith("tokens") and type(value) is not int):
            raise ValueError("Invalid Gemini Duplex usage count")


def calculate_duplex_api_cost(delta_usage: dict) -> float:
    """Price mutually exclusive audio/AV seconds and billable text tokens."""
    validate_duplex_usage_counts(delta_usage)
    inputs = delta_usage.get("total_input_tokens", 0)
    cached = delta_usage.get("total_cached_tokens", 0)
    if cached > inputs:
        raise ValueError("Gemini Duplex cached tokens exceed input tokens")
    output = sum(delta_usage.get(key, 0) for key in (
        "total_output_tokens", "total_tool_use_tokens", "total_thought_tokens"))
    return (delta_usage.get("total_audio_seconds", 0) * .0015
            + delta_usage.get("total_audio_video_seconds", 0) * .00175
            + ((inputs - cached) * 1.5 + cached * .075 + output * 7.5) / 1_000_000)
