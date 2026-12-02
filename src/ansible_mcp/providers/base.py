"""What a provider plugin is, and how one is found.

A provider answers one question: what hosts should this playbook run against.
It produces an Ansible inventory and validates its own configuration, and that
is the whole contract (ADR-0006). It does not implement Ansible modules and it
does not run anything.

Built-in plugins are registered here. Third-party plugins register themselves
through the ``ansible_mcp.providers`` entry point group, so a new provider needs
no change in this repository.

A plugin gets two policies from the installation, and both exist because the
configuration it is built from may have been written by an agent: the
directories it may read files from (ADR-0011) and the origins it may open a
connection to (ADR-0017).
"""

from __future__ import annotations

import logging
import urllib.parse
from importlib.metadata import entry_points
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

log = logging.getLogger("ansible_mcp.providers")

ENTRY_POINT_GROUP = "ansible_mcp.providers"

DEFAULT_PORTS = {"http": 80, "https": 443}


class ProviderError(Exception):
    """A provider could not do what was asked of it."""


class ProviderConfigError(ProviderError):
    """A provider was configured in a way it cannot work with."""


def endpoint_origin(endpoint: str) -> tuple[str, str, int]:
    """Return the scheme, host and port an endpoint names, its default port made explicit.

    This is what an installation's allowlist is compared against, so a default port
    written out, a path or a trailing slash cannot make one endpoint look like two.

    Raises:
        ProviderConfigError: if the endpoint is not an http(s) address with a host, or
            carries credentials.
    """
    try:
        parsed = urllib.parse.urlsplit(str(endpoint).strip())
    except ValueError as error:
        message = f"'endpoint' is not an address: {error}"
        raise ProviderConfigError(message) from error
    if parsed.scheme not in DEFAULT_PORTS or not parsed.hostname:
        message = (
            "'endpoint' must be an http or https address such as "
            f"https://cloud.example:2633/RPC2, not {endpoint!r}"
        )
        raise ProviderConfigError(message)
    if parsed.username is not None or parsed.password is not None:
        message = (
            f"'endpoint' {endpoint!r} carries credentials: credentials are read from the "
            "environment. Name the variable instead, for example token_env='ONE_SESSION'."
        )
        raise ProviderConfigError(message)
    try:
        port = parsed.port or DEFAULT_PORTS[parsed.scheme]
    except ValueError as error:
        message = f"'endpoint' {endpoint!r} has an invalid port: {error}"
        raise ProviderConfigError(message) from error
    return parsed.scheme.lower(), parsed.hostname.lower(), port


def endpoint_is_allowed(endpoint: str, allowed: Sequence[str]) -> bool:
    """Whether an endpoint's origin is one of those allowed, compared as a whole.

    An entry of the allowlist that is not a valid address matches nothing. It is
    the operator's list, and an endpoint that matches nothing is refused with the
    list spelled out, so the bad entry shows up there.
    """
    try:
        origin = endpoint_origin(endpoint)
    except ProviderConfigError:
        return False
    for entry in allowed:
        try:
            if endpoint_origin(entry) == origin:
                return True
        except ProviderConfigError:
            continue
    return False


def endpoint_not_allowed_problem(endpoint: str, allowed: Sequence[str]) -> str:
    """Say that an endpoint is refused, in terms of what the operator can change."""
    if not allowed:
        return (
            "this server lets providers talk to no endpoints, so a cloud provider cannot "
            "be used: the operator names the cloud in ANSIBLE_MCP_PROVIDER_ENDPOINTS"
        )
    names = []
    for entry in allowed:
        try:
            scheme, host, port = endpoint_origin(entry)
            names.append(f"{scheme}://{host}:{port}")
        except ProviderConfigError:
            names.append(str(entry))
    return (
        f"endpoint {endpoint!r} is not one this server lets providers talk to "
        f"({', '.join(names)}): the operator adds it to ANSIBLE_MCP_PROVIDER_ENDPOINTS"
    )


@runtime_checkable
class ProviderPlugin(Protocol):
    """A source of inventories.

    Implementations are constructed with their configuration and must tolerate a
    configuration that turns out to be wrong: report it from ``validate`` rather
    than raising from ``__init__``, so a bad provider can be listed and fixed
    instead of breaking startup.
    """

    plugin_type: ClassVar[str]
    description: ClassVar[str]

    def __init__(
        self,
        config: dict[str, Any],
        allowed_paths: Sequence[Path] = (),
        *,
        allowed_endpoints: Sequence[str] = (),
    ) -> None:
        """Build the plugin from its configuration and the host's read and reach policy.

        ``allowed_paths`` are the directories this installation permits a provider to
        read files from, and ``allowed_endpoints`` the origins it may talk to. The
        configuration comes from whoever called add_provider, which may be an agent,
        so a plugin that touches the filesystem must confine itself to these
        directories rather than trusting a path it was handed, and a plugin that opens
        a connection must refuse an endpoint outside these origins: without that, the
        session it sends is whichever environment variable it was told to read.
        """
        ...

    def validate(self) -> None:
        """Check the configuration and any credentials.

        It must not wait on a network: it runs on the event loop when a provider is
        added.

        Raises:
            ProviderError: if the provider cannot be used as configured.
        """
        ...

    def get_inventory(self) -> str:
        """Return an Ansible inventory, in INI or YAML format.

        Raises:
            ProviderError: if the inventory cannot be produced.
        """
        ...


class ProviderRegistry:
    """The plugin types this installation knows about."""

    def __init__(
        self,
        allowed_inventory_dirs: tuple[Path, ...] = (),
        *,
        load_entry_points: bool = True,
        allowed_endpoints: Sequence[str] = (),
    ) -> None:
        """Register the built-in plugins and, unless asked not to, installed ones.

        Args:
            allowed_inventory_dirs: directories plugins may read files from.
            load_entry_points: whether to pick up plugins from other packages.
            allowed_endpoints: origins plugins may open a connection to.
        """
        from ansible_mcp.providers.opennebula import OpenNebulaProvider
        from ansible_mcp.providers.static import StaticProvider

        self._allowed_paths = allowed_inventory_dirs
        self._allowed_endpoints = tuple(allowed_endpoints)
        self._types: dict[str, type[ProviderPlugin]] = {
            OpenNebulaProvider.plugin_type: OpenNebulaProvider,
            StaticProvider.plugin_type: StaticProvider,
        }
        if load_entry_points:
            self._load_installed()

    def _load_installed(self) -> None:
        """Add plugins published by other packages.

        A plugin that fails to import is logged and skipped: a broken third-party
        package must not stop the service from serving the providers that work.
        """
        for entry_point in entry_points(group=ENTRY_POINT_GROUP):
            try:
                plugin = entry_point.load()
            except Exception:
                log.exception("provider plugin %r failed to load", entry_point.name)
                continue
            if not isinstance(plugin, type) or not hasattr(plugin, "plugin_type"):
                log.error("provider plugin %r is not a plugin class", entry_point.name)
                continue
            self._types[plugin.plugin_type] = plugin
            log.info("registered provider plugin %r", plugin.plugin_type)

    def known_types(self) -> Iterable[type[ProviderPlugin]]:
        """Return the registered plugin classes, ordered by type name."""
        return [self._types[name] for name in sorted(self._types)]

    def build(self, plugin_type: str, config: dict[str, Any]) -> ProviderPlugin:
        """Instantiate a plugin of the given type.

        Args:
            plugin_type: which plugin to build.
            config: its stored configuration.

        Returns:
            The plugin, not yet validated.

        Raises:
            ProviderConfigError: if no such plugin type is registered.
        """
        plugin = self._types.get(plugin_type)
        if plugin is None:
            known = ", ".join(sorted(self._types))
            message = f"unknown provider type {plugin_type!r}: installed types are {known}"
            raise ProviderConfigError(message)
        return plugin(
            config,
            self._allowed_paths,
            allowed_endpoints=self._allowed_endpoints,
        )
