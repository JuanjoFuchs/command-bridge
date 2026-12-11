"""A fixture, never imported: a setting read through a config helper the guard had no name for (`_env_seconds`)."""


def _env_seconds(name: str, default: float) -> float:
    return default


def how_long() -> float:
    return _env_seconds("COMMAND_BRIDGE_NOT_A_REAL_SECONDS", 1.0)
