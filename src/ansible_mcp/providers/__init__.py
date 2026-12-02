"""Providers: where the inventory for a run comes from."""

from .base import (
    ENTRY_POINT_GROUP,
    ProviderConfigError,
    ProviderError,
    ProviderPlugin,
    ProviderRegistry,
    endpoint_origin,
)
from .manager import ConfiguredProvider, PluginType, Providers
from .opennebula import OpenNebulaProvider
from .static import StaticProvider

__all__ = [
    "ENTRY_POINT_GROUP",
    "ConfiguredProvider",
    "OpenNebulaProvider",
    "PluginType",
    "ProviderConfigError",
    "ProviderError",
    "ProviderPlugin",
    "ProviderRegistry",
    "Providers",
    "StaticProvider",
    "endpoint_origin",
]
