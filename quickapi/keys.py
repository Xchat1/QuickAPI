"""Shared application state for aiohttp routes."""

from aiohttp.web import AppKey

from .admin_metrics import AdminMetrics
from .bridge import Bridge
from .client_keys import ClientKeys

CONFIG = AppKey("config", dict)
BRIDGE = AppKey("bridge", Bridge)
METRICS = AppKey("metrics", AdminMetrics)

CLIENT_KEYS = AppKey("client_keys", ClientKeys)
