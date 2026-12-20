"""Settings shared by battle plans that opt in to sound detection."""

from ok import ConfigOption, og

SOUND_DETECTION_KEY = "Use Sound Detection"
SOUND_DETECTION_OPTION = ConfigOption(
    "Sound Detection",
    default={SOUND_DETECTION_KEY: False},
    config_description={
        SOUND_DETECTION_KEY: "Allow battle plans to detect game sounds. Takes effect when the next fight starts.",
    },
)


def sound_detection_enabled() -> bool:
    config = getattr(og, "global_config", None)
    return config is not None and config.get_config(SOUND_DETECTION_OPTION).get(SOUND_DETECTION_KEY) is True
