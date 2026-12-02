"""The OpenNebula provider: the running virtual machines of a cloud.

The cloud is asked one thing, over its XML-RPC API, and read-only: which virtual
machines the session can see. Only those that are running become hosts, because
those are the only ones Ansible could reach; the others are listed as skipped, so
a stand that failed to boot is a fact in the inventory rather than a mystery.

Two things here are confinements rather than features. The endpoint must be one
the installation allows (ADR-0017): the configuration arrives from whoever
called add_provider, an agent included, and the session this plugin sends is
whatever environment variable ``token_env`` names, so an unconfined endpoint
would be a way to post any variable of this process to any address. And the
answer is cut down to a named set of attributes before it leaves: a VM's
context carries whatever was typed into it, public keys and passwords included.

Each call opens a connection of its own and closes it afterwards. A proxy
shared between threads fails under concurrent use, and ``xmlrpc.client``'s own
transport has no timeout to trade that for.
"""

from __future__ import annotations

import http.client
import ipaddress
import os
import re
import ssl
import urllib.parse
import xml.etree.ElementTree as ET
import xml.sax.saxutils as sax
import xmlrpc.client
from collections import Counter
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, ClassVar

import yaml

from ansible_mcp.providers.base import (
    ProviderConfigError,
    ProviderError,
    endpoint_is_allowed,
    endpoint_not_allowed_problem,
    endpoint_origin,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path
    from xml.etree.ElementTree import Element

# shortcut: the timeout bounds each socket operation, not the whole call, so an
# allowed endpoint that dribbles bytes can hold one worker thread. Raise a total
# deadline once providers may reach endpoints outside the operator's trust.
_TIMEOUT_SECONDS = 10.0
_MAX_ANSWER_BYTES = 64 * 1024 * 1024
_METHOD = "one.vmpool.info"
_SETTINGS = ("endpoint", "name_prefix", "token_env")
_VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# VM_STATE 3 says a VM exists and LCM_STATE 3 that its guest is up. The first is
# not enough: a VM can sit in BOOT_FAILURE for days while reporting ACTIVE.
_ACTIVE = 3
_RUNNING = 3

# From include/VirtualMachine.h of OpenNebula 6.8, the version the cloud this
# provider was measured against reports. The numbering has moved between
# releases, so a code missing here is shown as its number rather than guessed.
VM_STATES = {
    0: "INIT",
    1: "PENDING",
    2: "HOLD",
    3: "ACTIVE",
    4: "STOPPED",
    5: "SUSPENDED",
    6: "DONE",
    8: "POWEROFF",
    9: "UNDEPLOYED",
    10: "CLONING",
    11: "CLONING_FAILURE",
}
LCM_STATES = {
    0: "LCM_INIT",
    1: "PROLOG",
    2: "BOOT",
    3: "RUNNING",
    4: "MIGRATE",
    5: "SAVE_STOP",
    6: "SAVE_SUSPEND",
    7: "SAVE_MIGRATE",
    8: "PROLOG_MIGRATE",
    9: "PROLOG_RESUME",
    10: "EPILOG_STOP",
    11: "EPILOG",
    12: "SHUTDOWN",
    15: "CLEANUP_RESUBMIT",
    16: "UNKNOWN",
    17: "HOTPLUG",
    18: "SHUTDOWN_POWEROFF",
    19: "BOOT_UNKNOWN",
    20: "BOOT_POWEROFF",
    21: "BOOT_SUSPENDED",
    22: "BOOT_STOPPED",
    23: "CLEANUP_DELETE",
    24: "HOTPLUG_SNAPSHOT",
    25: "HOTPLUG_NIC",
    26: "HOTPLUG_SAVEAS",
    27: "HOTPLUG_SAVEAS_POWEROFF",
    28: "HOTPLUG_SAVEAS_SUSPENDED",
    29: "SHUTDOWN_UNDEPLOY",
    30: "EPILOG_UNDEPLOY",
    31: "PROLOG_UNDEPLOY",
    32: "BOOT_UNDEPLOY",
    33: "HOTPLUG_PROLOG_POWEROFF",
    34: "HOTPLUG_EPILOG_POWEROFF",
    35: "BOOT_MIGRATE",
    36: "BOOT_FAILURE",
    37: "BOOT_MIGRATE_FAILURE",
    38: "PROLOG_MIGRATE_FAILURE",
    39: "PROLOG_FAILURE",
    40: "EPILOG_FAILURE",
    41: "EPILOG_STOP_FAILURE",
    42: "EPILOG_UNDEPLOY_FAILURE",
    43: "PROLOG_MIGRATE_POWEROFF",
    44: "PROLOG_MIGRATE_POWEROFF_FAILURE",
    45: "PROLOG_MIGRATE_SUSPEND",
    46: "PROLOG_MIGRATE_SUSPEND_FAILURE",
    47: "BOOT_UNDEPLOY_FAILURE",
    48: "BOOT_STOPPED_FAILURE",
    49: "PROLOG_RESUME_FAILURE",
    50: "PROLOG_UNDEPLOY_FAILURE",
    51: "DISK_SNAPSHOT_POWEROFF",
    52: "DISK_SNAPSHOT_REVERT_POWEROFF",
    53: "DISK_SNAPSHOT_DELETE_POWEROFF",
    54: "DISK_SNAPSHOT_SUSPENDED",
    56: "DISK_SNAPSHOT_DELETE_SUSPENDED",
    57: "DISK_SNAPSHOT",
    59: "DISK_SNAPSHOT_DELETE",
    60: "PROLOG_MIGRATE_UNKNOWN",
    61: "PROLOG_MIGRATE_UNKNOWN_FAILURE",
    62: "DISK_RESIZE",
    63: "DISK_RESIZE_POWEROFF",
    64: "DISK_RESIZE_UNDEPLOYED",
    65: "HOTPLUG_NIC_POWEROFF",
    66: "HOTPLUG_RESIZE",
    67: "HOTPLUG_SAVEAS_UNDEPLOYED",
    68: "HOTPLUG_SAVEAS_STOPPED",
    69: "BACKUP",
    70: "BACKUP_POWEROFF",
}


@dataclass(frozen=True)
class _Machine:
    """What one VM of the pool is allowed to tell about itself."""

    id: int | str
    name: str
    state: str
    lcm_state: str
    running: bool
    addresses: tuple[str, ...]
    labels: tuple[str, ...]
    hypervisor: str | None


class OpenNebulaProvider:
    """The running virtual machines of an OpenNebula cloud, as an inventory."""

    plugin_type: ClassVar[str] = "opennebula"
    description: ClassVar[str] = (
        "Running virtual machines of an OpenNebula cloud, read through its XML-RPC "
        "API. Configure 'endpoint' (such as https://cloud.example:2633/RPC2; it must be "
        "one this server allows), 'token_env' (the environment variable holding the "
        "session, 'user:password' or a login token) and, to keep the VMs of one stand "
        "only, 'name_prefix'. Whether the session is accepted is learned when the "
        "inventory is asked for, not when the provider is added."
    )

    def __init__(
        self,
        config: dict[str, Any],
        allowed_paths: Sequence[Path] = (),
        *,
        allowed_endpoints: Sequence[str] = (),
    ) -> None:
        """Keep the configuration and the reach policy; both are checked in validate().

        An inventory comes from the cloud's API and from no file, so ``allowed_paths``
        is taken for the contract's sake and not used.
        """
        self._config = {str(key): value for key, value in config.items()}
        self._allowed_endpoints = tuple(allowed_endpoints)

    def validate(self) -> None:
        """Check the configuration, and that the session variable holds something.

        Nothing is asked of the cloud here: this runs on the event loop when a
        provider is added, so it must not wait on a network.

        Raises:
            ProviderConfigError: if a setting is missing or unknown, the endpoint is
                not one this server allows, or the session variable is unset.
        """
        unknown = sorted(set(self._config) - set(_SETTINGS))
        if unknown:
            names = ", ".join(repr(key) for key in unknown)
            message = (
                f"unknown configuration for an OpenNebula provider: {names}. "
                f"It takes {', '.join(repr(key) for key in _SETTINGS)}"
            )
            raise ProviderConfigError(message)

        endpoint = self._text("endpoint")
        endpoint_origin(endpoint)
        if not endpoint_is_allowed(endpoint, self._allowed_endpoints):
            raise ProviderConfigError(
                endpoint_not_allowed_problem(endpoint, self._allowed_endpoints)
            )

        variable = self._text("token_env")
        if not _VARIABLE_NAME.fullmatch(variable):
            message = (
                "'token_env' must be the name of an environment variable that holds "
                f"the session, not {variable!r}"
            )
            raise ProviderConfigError(message)
        if not os.environ.get(variable, "").strip():
            message = (
                f"environment variable {variable!r} is not set: it must hold the "
                "OpenNebula session, 'user:password' or a login token"
            )
            raise ProviderConfigError(message)

        prefix = self._config.get("name_prefix")
        if prefix is not None and (not isinstance(prefix, str) or not prefix.strip()):
            message = "'name_prefix' must be non-empty text: the names the VMs start with"
            raise ProviderConfigError(message)

    def get_inventory(self) -> str:
        """Return the cloud's running virtual machines as a YAML inventory.

        Hosts are the VMs that are running and have an IPv4 address, named as the
        cloud names them, with ``ansible_host`` set to the first address. VMs that
        are not running, or have no address, are listed in the group variable
        ``opennebula_skipped`` instead of being hosts.

        Raises:
            ProviderError: if the configuration is unusable, the cloud cannot be
                reached or refuses the session, or two running VMs share a name.
        """
        self.validate()
        session = os.environ[self._config["token_env"]]
        body = _ask(str(self._config["endpoint"]), session, str(self._config["token_env"]))
        machines = [_machine(vm) for vm in _vm_pool(body).findall("VM")]

        prefix = self._config.get("name_prefix")
        if prefix is not None:
            machines = [machine for machine in machines if machine.name.startswith(prefix)]
        return _inventory(machines)

    def _text(self, key: str) -> str:
        """Return a setting that must be non-empty text.

        Raises:
            ProviderConfigError: if it is missing, blank or not text.
        """
        value = self._config.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            message = f"'{key}' is missing"
            raise ProviderConfigError(message)
        if not isinstance(value, str):
            message = f"'{key}' must be text, not {type(value).__name__}"
            raise ProviderConfigError(message)
        return value


def _ask(endpoint: str, session: str, variable: str) -> str:
    """Ask the cloud for its VM pool and return the answer's body.

    Raises:
        ProviderError: if the cloud cannot be reached, does not answer in time,
            rejects the session, or answers something other than XML-RPC.
    """
    scheme, host, port = endpoint_origin(endpoint)
    path = urllib.parse.urlsplit(endpoint).path or "/RPC2"
    # Everything the session may see, of any state and age: the filter is applied
    # here, where a VM that is left out can still be named as skipped.
    request = xmlrpc.client.dumps((session, -2, -1, -1, -1), methodname=_METHOD)
    kind = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    connection = kind(host, port, timeout=_TIMEOUT_SECONDS)
    try:
        connection.request("POST", path, body=request, headers={"Content-Type": "text/xml"})
        response = connection.getresponse()
        status = response.status
        answer = response.read(_MAX_ANSWER_BYTES + 1)
    except ssl.SSLCertVerificationError as error:
        message = (
            f"the cloud at {host} presented a certificate this process does not trust "
            f"({error.verify_message}): give the process the CA through SSL_CERT_FILE"
        )
        raise ProviderError(message) from error
    except TimeoutError as error:
        message = f"the cloud at {host} did not answer within {_TIMEOUT_SECONDS:g} seconds"
        raise ProviderError(message) from error
    except ssl.SSLError as error:
        message = f"the TLS handshake with the cloud at {host} failed: {error}"
        raise ProviderError(message) from error
    except (OSError, http.client.HTTPException) as error:
        message = f"the cloud at {host} cannot be reached: {error}"
        raise ProviderError(message) from error
    finally:
        connection.close()

    if status != HTTPStatus.OK:
        message = f"the cloud at {host} answered HTTP {status} to {_METHOD}"
        raise ProviderError(message)
    if len(answer) > _MAX_ANSWER_BYTES:
        message = f"the cloud at {host} answered with more than {_MAX_ANSWER_BYTES} bytes"
        raise ProviderError(message)

    try:
        params, _ = xmlrpc.client.loads(answer)
    except xmlrpc.client.Fault as error:
        message = f"the cloud at {host} rejected {_METHOD}: {error.faultString[:200]}"
        raise ProviderError(message) from error
    except xmlrpc.client.Error as error:
        message = f"the cloud at {host} did not answer {_METHOD} as XML-RPC ({error})"
        raise ProviderError(message) from error

    # OpenNebula answers with a single array: [true, xml] or [false, code, message].
    pool = params[0] if params else None
    if not isinstance(pool, list | tuple) or not pool:
        message = f"the cloud at {host} answered {_METHOD} without a VM pool"
        raise ProviderError(message)
    if not pool[0]:
        # The session is cut out of the reason in case the cloud saw fit to repeat it.
        reason = next((str(part) for part in pool[1:] if str(part).strip()), "")
        message = (
            f"the cloud at {host} refused the session read from {variable!r}: "
            f"{reason.replace(session, '<the session>') or 'no reason given'}. It must "
            "hold 'user:password' or a login token."
        )
        raise ProviderError(message)
    if len(pool) < 2 or not isinstance(pool[1], str):
        message = f"the cloud at {host} answered {_METHOD} without a VM pool"
        raise ProviderError(message)
    return pool[1]


def _vm_pool(body: str) -> Element:
    """Return the root of the VM pool in an answer.

    One OpenNebula gives the XML as it is; another sends it entity-escaped inside
    the XML-RPC string. The plain reading is tried first so that an escaped body is
    not the one that gets unescaped a second time.

    Raises:
        ProviderError: if neither reading is a VM pool.
    """
    readings = [body, sax.unescape(body)] if "&lt;" in body[:64] else [body]
    for text in readings:
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            continue
        if root.tag == "VM_POOL":
            return root
    message = (
        "the cloud did not answer with a VM pool: the endpoint may not be an OpenNebula server"
    )
    raise ProviderError(message)


def _machine(vm: Element) -> _Machine:
    """Read the few attributes of one VM that may leave this process."""
    raw_id = vm.findtext("ID") or ""
    state = _number(vm.findtext("STATE"))
    lcm_state = _number(vm.findtext("LCM_STATE"))
    addresses = []
    for nic in vm.findall("TEMPLATE/NIC"):
        address = (nic.findtext("IP") or "").strip()
        try:
            if ipaddress.ip_address(address).version == 4:
                addresses.append(address)
        except ValueError:
            continue
    history = vm.findall("HISTORY_RECORDS/HISTORY")

    return _Machine(
        id=int(raw_id) if raw_id.isdigit() else raw_id,
        name=vm.findtext("NAME") or f"vm-{raw_id}",
        state=_state_name(VM_STATES, "VM", state),
        lcm_state=_state_name(LCM_STATES, "LCM", lcm_state),
        running=state == _ACTIVE and lcm_state == _RUNNING,
        addresses=tuple(addresses),
        labels=tuple(
            label.strip()
            for label in (vm.findtext("USER_TEMPLATE/LABELS") or "").split(",")
            if label.strip()
        ),
        hypervisor=history[-1].findtext("HOSTNAME") if history else None,
    )


def _number(text: str | None) -> int:
    """Read a state code, as -1 when the cloud sent something that is not one."""
    try:
        return int(text or "")
    except ValueError:
        return -1


def _state_name(table: dict[int, str], prefix: str, code: int) -> str:
    """Name a state code, falling back to its number when this version lacks it."""
    return table.get(code, f"{prefix}_{code}")


def _inventory(machines: Sequence[_Machine]) -> str:
    """Turn the VMs of the pool into inventory text.

    Raises:
        ProviderError: if two running VMs share a name.
    """
    # Nothing stops two VMs of one cloud from having the same name: on the cloud
    # this was measured against, three running VMs did. Keeping one of them would
    # run a playbook against a host the caller did not mean, and an inventory has
    # no way to say which.
    named = Counter(machine.name for machine in machines if machine.running and machine.addresses)
    for name, count in named.items():
        if count > 1:
            message = (
                f"{count} running virtual machines are named {name!r}, and an inventory needs "
                "one host per name. Narrow the provider with 'name_prefix', or give the VMs "
                "distinct names"
            )
            raise ProviderError(message)

    hosts: dict[str, dict[str, Any]] = {}
    skipped = []
    for machine in machines:
        if not machine.running:
            skipped.append(f"{machine.name} ({machine.state}/{machine.lcm_state})")
        elif not machine.addresses:
            skipped.append(f"{machine.name} ({machine.state}/{machine.lcm_state}, no IPv4 address)")
        else:
            host: dict[str, Any] = {
                "ansible_host": machine.addresses[0],
                "one_ipv4": list(machine.addresses),
                "one_id": machine.id,
                "one_state": machine.state,
                "one_lcm_state": machine.lcm_state,
            }
            if machine.hypervisor is not None:
                host["one_hypervisor"] = machine.hypervisor
            if machine.labels:
                host["one_labels"] = list(machine.labels)
            hosts[machine.name] = host

    group = {"hosts": hosts, "vars": {"opennebula_skipped": skipped}}
    return yaml.safe_dump({"opennebula": group}, sort_keys=False, default_flow_style=False)
