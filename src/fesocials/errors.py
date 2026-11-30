class ConfigError(Exception):
    """De config is afwezig of onbruikbaar."""


class SourceFailure(Exception):
    """Een bron kon niet worden gelezen."""


class SkipSource(Exception):
    """Een bron is bewust niet gedraaid."""
