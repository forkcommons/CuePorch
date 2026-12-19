"""Shared errors for unreadable or corrupt governance policy data."""


class PolicyIntegrityError(RuntimeError):
    """Stored governance policy data is unreadable or structurally invalid."""
