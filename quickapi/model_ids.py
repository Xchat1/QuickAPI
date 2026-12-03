"""Model IDs shared by API clients, the dashboard and historical usage."""

US_ANTHROPIC_PREFIX = "us.anthropic."


def public_model_id(value):
    """Remove the US Anthropic namespace, preserving all other identifiers."""
    return value.removeprefix(US_ANTHROPIC_PREFIX) if isinstance(value, str) else value
