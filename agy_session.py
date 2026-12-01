"""Backward-compatible exports for AgySession. Prefer importing from backends.py."""

from backends import (
    ANTIGRAVITY_MODES as AVAILABLE_MODES,
    AgySession,
    AgySessionError,
    AntigravityBackend,
    DEFAULT_AGY_MODELS as DEFAULT_MODELS,
    DEFAULT_AGY_TIMEOUT,
    normalize_proxy_url,
)
from config import DEFAULT_AGY_PROXY

__all__ = [
    "AVAILABLE_MODES",
    "AgySession",
    "AgySessionError",
    "AntigravityBackend",
    "DEFAULT_AGY_PROXY",
    "DEFAULT_AGY_TIMEOUT",
    "DEFAULT_MODELS",
    "normalize_proxy_url",
]
