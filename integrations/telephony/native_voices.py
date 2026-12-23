"""Provider voices accepted by native voice model settings."""

OPENAI_REALTIME_VOICES = frozenset({
    "alloy", "ash", "ballad", "coral", "echo", "sage", "shimmer", "verse", "marin", "cedar",
})
OPENAI_LIVE_VOICES = OPENAI_REALTIME_VOICES | {"quartz", "vesper", "senda", "lino"}

GEMINI_LIVE_VOICES = frozenset({
    "Zephyr", "Puck", "Charon", "Kore", "Fenrir", "Leda", "Orus", "Aoede",
    "Callirrhoe", "Autonoe", "Enceladus", "Iapetus", "Umbriel", "Algieba",
    "Despina", "Erinome", "Algenib", "Rasalgethi", "Laomedeia", "Achernar",
    "Alnilam", "Schedar", "Gacrux", "Pulcherrima", "Achird", "Zubenelgenubi",
    "Vindemiatrix", "Sadachbia", "Sadaltager", "Sulafat",
})


def normalize_gemini_voice(value):
    voice = str(value or "Kore").strip()
    if voice not in GEMINI_LIVE_VOICES:
        raise ValueError("Select a supported Gemini Live voice")
    return voice
