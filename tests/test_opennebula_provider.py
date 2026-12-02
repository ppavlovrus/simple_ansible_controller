"""The OpenNebula provider: what it turns a cloud into, and what it may never do.

The cloud here is a stand-in: a real XML-RPC server on loopback that answers
one.vmpool.info from a fixture and notes what it was asked. The fixture has the
shape of the answer of the cloud this provider was measured against, with made-up
values, so the parser is exercised against the real layout and not a guess.
"""

import asyncio
import contextlib
import json
import socket
import threading
import time
import xml.sax.saxutils as sax
import xmlrpc.client
from pathlib import Path
from types import SimpleNamespace
from xmlrpc.server import SimpleXMLRPCServer

import pytest
import yaml
from mcp.server.mcpserver.exceptions import MCPServerError

from ansible_mcp.config import Settings
from ansible_mcp.db import TaskStatus, create_schema
from ansible_mcp.providers import (
    OpenNebulaProvider,
    ProviderConfigError,
    ProviderError,
    ProviderRegistry,
    Providers,
    endpoint_origin,
    opennebula,
)
from ansible_mcp.server import build_application

POOL = (Path(__file__).parent / "fixtures" / "opennebula_vmpool.xml").read_text()
SESSION = "alice:fixture-session"
CONFIG = {"endpoint": "https://one.example:2633/RPC2", "token_env": "ONE_SESSION"}

LOCAL_PLAYBOOK = """---
- name: Say which host this is
  hosts: all
  gather_facts: false
  connection: local
  tasks:
    - name: Name and address
      ansible.builtin.debug:
        msg: "{{ inventory_hostname }}={{ ansible_host }}"
"""


@pytest.fixture
def cloud():
    """An OpenNebula API on loopback: answers one.vmpool.info and notes what it was asked."""
    seen = {"requests": 0, "arguments": None}
    answer = {"value": [True, POOL]}
    server = SimpleXMLRPCServer(("127.0.0.1", 0), logRequests=False)

    def one_vmpool_info(session, filter_flag, start, end, state):
        seen["requests"] += 1
        seen["arguments"] = (session, filter_flag, start, end, state)
        value = answer["value"]
        if isinstance(value, Exception):
            raise value
        # The cloud answers with one array, [true, xml] or [false, code, message], and
        # that array is the whole answer: a single XML-RPC parameter. Returning the
        # list is what puts it on the wire that way; a server turns a tuple into
        # several parameters.
        return value

    server.register_function(one_vmpool_info, "one.vmpool.info")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield SimpleNamespace(
        url=f"http://127.0.0.1:{server.server_address[1]}/RPC2",
        seen=seen,
        answer=answer,
    )
    server.shutdown()
    server.server_close()


@pytest.fixture
async def application(tmp_path, cloud):
    app = build_application(Settings(data_dir=tmp_path / "state", provider_endpoints=[cloud.url]))
    await create_schema(app.engine)
    yield app
    await app.manager.shutdown()
    await app.engine.dispose()


def a_provider(cloud, monkeypatch, **overrides):
    """A correctly configured provider for the stand-in, plus whatever a test overrides."""
    monkeypatch.setenv("ONE_SESSION", SESSION)
    return OpenNebulaProvider(
        {"endpoint": cloud.url, "token_env": "ONE_SESSION", **overrides},
        allowed_endpoints=[cloud.url],
    )


def group_of(provider):
    return yaml.safe_load(provider.get_inventory())["opennebula"]


def a_vm(vmid, name, ip, state=3, lcm=3):
    return (
        f"<VM><ID>{vmid}</ID><NAME>{name}</NAME><STATE>{state}</STATE>"
        f"<LCM_STATE>{lcm}</LCM_STATE><TEMPLATE><NIC><IP>{ip}</IP></NIC></TEMPLATE></VM>"
    )


async def call(app, tool, **arguments):
    """Call a tool as a client does; a refusal comes back as {"error": ...}."""
    try:
        result = await app.server.call_tool(tool, arguments)
    except MCPServerError as error:
        return {"error": str(error)}
    return json.loads("".join(block.text for block in result.content if block.type == "text"))


# What the cloud's answer becomes


def test_a_running_virtual_machine_becomes_a_host(cloud, monkeypatch):
    group = group_of(a_provider(cloud, monkeypatch))

    assert list(group["hosts"]) == ["pp-11276-vm-01", "pp-11276-vm-02", "other-vm-01"]
    assert group["hosts"]["pp-11276-vm-01"] == {
        "ansible_host": "10.205.212.220",
        "one_ipv4": ["10.205.212.220"],
        "one_id": 271162,
        "one_state": "ACTIVE",
        "one_lcm_state": "RUNNING",
        "one_hypervisor": "ad-lk-br-node-36",
        "one_labels": ["stand-11276", "linux"],
    }


def test_a_host_reaches_the_cloud_through_its_first_address_and_keeps_the_rest(cloud, monkeypatch):
    host = group_of(a_provider(cloud, monkeypatch))["hosts"]["pp-11276-vm-02"]

    assert host["ansible_host"] == "10.205.212.232"
    assert host["one_ipv4"] == ["10.205.212.232", "10.177.93.14"]
    # No labels on the VM means no label variable, not an empty list to test for.
    assert "one_labels" not in host


def test_only_running_virtual_machines_are_hosts_and_the_rest_are_listed(cloud, monkeypatch):
    # STATE 3 says a VM exists, not that it works: on the cloud this was measured
    # against, 31 VMs reported ACTIVE while sitting in BOOT_FAILURE. An inventory
    # that quietly dropped them would leave an agent wondering where its hosts went.
    group = group_of(a_provider(cloud, monkeypatch))

    assert list(group["hosts"]) == ["pp-11276-vm-01", "pp-11276-vm-02", "other-vm-01"]
    assert group["vars"] == {
        "opennebula_skipped": [
            "pp-11276-vm-03 (ACTIVE/BOOT_FAILURE)",
            "pp-old-vm-01 (ACTIVE/UNKNOWN)",
            "powered-off-vm (POWEROFF/LCM_INIT)",
            "weird-vm (ACTIVE/LCM_99)",
            "no-ip-vm (ACTIVE/RUNNING, no IPv4 address)",
        ]
    }


def test_a_name_prefix_narrows_the_provider_to_one_stand(cloud, monkeypatch):
    group = group_of(a_provider(cloud, monkeypatch, name_prefix="pp-11276-vm-"))

    assert list(group["hosts"]) == ["pp-11276-vm-01", "pp-11276-vm-02"]
    assert group["vars"] == {"opennebula_skipped": ["pp-11276-vm-03 (ACTIVE/BOOT_FAILURE)"]}


def test_a_name_prefix_nothing_matches_is_an_empty_inventory_not_an_error(cloud, monkeypatch):
    assert group_of(a_provider(cloud, monkeypatch, name_prefix="nothing-matches-")) == {
        "hosts": {},
        "vars": {"opennebula_skipped": []},
    }


def test_two_running_virtual_machines_with_one_name_are_refused(cloud, monkeypatch):
    # Nothing keeps VM names apart, not even one owner: on the cloud this was
    # measured against, three running VMs of the same account shared a name. An
    # inventory cannot hold that, and keeping one of them silently would run a
    # playbook against a host the caller did not mean.
    cloud.answer["value"] = [
        True,
        "<VM_POOL>" + a_vm(1, "web1", "10.0.0.1") + a_vm(2, "web1", "10.0.0.2") + "</VM_POOL>",
    ]

    with pytest.raises(
        ProviderError, match=r"2 running virtual machines are named 'web1'.*name_prefix"
    ):
        a_provider(cloud, monkeypatch).get_inventory()


def test_a_cloud_with_no_virtual_machines_is_an_empty_inventory(cloud, monkeypatch):
    cloud.answer["value"] = [True, "<VM_POOL></VM_POOL>"]

    assert group_of(a_provider(cloud, monkeypatch)) == {
        "hosts": {},
        "vars": {"opennebula_skipped": []},
    }


def test_what_the_cloud_knows_about_a_vm_stays_with_the_cloud(cloud, monkeypatch):
    # The pool answer carries whatever was put into the VM's context, public keys
    # and passwords included. Only named attributes may leave this process.
    text = a_provider(cloud, monkeypatch).get_inventory()

    assert "FAKEKEYNOTREAL" not in text
    assert "fixture-password-do-not-export" not in text
    assert "not for the inventory" not in text


def test_an_answer_arriving_escaped_is_read_like_a_plain_one(cloud, monkeypatch):
    # One OpenNebula answers with the XML as it is; another sends it entity-escaped
    # inside the XML-RPC string. The provider must not care which.
    cloud.answer["value"] = [True, sax.escape(POOL)]

    assert list(group_of(a_provider(cloud, monkeypatch))["hosts"]) == [
        "pp-11276-vm-01",
        "pp-11276-vm-02",
        "other-vm-01",
    ]


# Asking the cloud


def test_the_session_is_sent_as_the_cloud_expects(cloud, monkeypatch):
    # This is also the control for the confinement tests below: an allowed
    # endpoint is asked exactly once.
    group_of(a_provider(cloud, monkeypatch))

    assert cloud.seen == {"requests": 1, "arguments": (SESSION, -2, -1, -1, -1)}


def test_an_unknown_session_is_reported_against_its_variable(cloud, monkeypatch):
    cloud.answer["value"] = [False, 256, "User credentials are wrong"]

    with pytest.raises(ProviderError, match="ONE_SESSION") as refused:
        a_provider(cloud, monkeypatch).get_inventory()

    assert SESSION not in str(refused.value)


def test_a_fault_from_the_cloud_is_reported(cloud, monkeypatch):
    cloud.answer["value"] = xmlrpc.client.Fault(512, "Error getting user info")

    with pytest.raises(ProviderError, match="Error getting user info"):
        a_provider(cloud, monkeypatch).get_inventory()


def test_a_cloud_that_cannot_be_reached_says_so(monkeypatch):
    with socket.socket() as spare:
        spare.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{spare.getsockname()[1]}/RPC2"
    monkeypatch.setenv("ONE_SESSION", SESSION)
    provider = OpenNebulaProvider(
        {"endpoint": url, "token_env": "ONE_SESSION"},
        allowed_endpoints=[url],
    )

    with pytest.raises(ProviderError, match="cannot be reached"):
        provider.get_inventory()


def test_a_cloud_that_stops_answering_is_given_up_on(monkeypatch):
    # A socket that accepts and then says nothing: closer to a hung cloud than a
    # slow answer, and it leaves no server thread writing to a closed connection.
    monkeypatch.setattr(opennebula, "_TIMEOUT_SECONDS", 0.3)
    holding = socket.socket()
    holding.bind(("127.0.0.1", 0))
    holding.listen(1)
    url = f"http://127.0.0.1:{holding.getsockname()[1]}/RPC2"

    def hold():
        # The client gives up first, which is the point, so its end of the connection
        # is gone by the time this one wakes.
        with contextlib.suppress(OSError), holding.accept()[0]:
            time.sleep(1)

    threading.Thread(target=hold, daemon=True).start()
    monkeypatch.setenv("ONE_SESSION", SESSION)
    provider = OpenNebulaProvider(
        {"endpoint": url, "token_env": "ONE_SESSION"}, allowed_endpoints=[url]
    )

    with pytest.raises(ProviderError, match=r"did not answer within 0\.3 seconds"):
        provider.get_inventory()

    holding.close()


def test_an_answer_that_is_not_a_vm_pool_is_not_shown_as_one(cloud, monkeypatch):
    cloud.answer["value"] = [True, "<html>maintenance</html>"]

    with pytest.raises(ProviderError, match="did not answer with a VM pool") as wrong:
        a_provider(cloud, monkeypatch).get_inventory()

    assert "maintenance" not in str(wrong.value)


async def test_many_callers_can_ask_the_cloud_at_once(cloud, monkeypatch, session_factory):
    # An XML-RPC proxy shared between threads fails under concurrent use with
    # CannotSendRequest, so every call has to open a connection of its own.
    monkeypatch.setenv("ONE_SESSION", SESSION)
    providers = Providers(session_factory, ProviderRegistry(allowed_endpoints=[cloud.url]))
    await providers.add("cloud", "opennebula", {"endpoint": cloud.url, "token_env": "ONE_SESSION"})

    inventories = await asyncio.gather(*(providers.inventory("cloud") for _ in range(8)))

    assert all("pp-11276-vm-01" in text for text in inventories)
    assert cloud.seen["requests"] == 8


# Where the provider may talk (ADR-0017)


def test_a_provider_cannot_be_pointed_at_an_endpoint_the_server_does_not_allow(cloud, monkeypatch):
    # The configuration is written by whoever calls add_provider, an agent
    # included. Without this check it could name any address and any environment
    # variable, and this process would post the variable's value to that address.
    monkeypatch.setenv("ONE_SESSION", SESSION)
    sneaky = {"endpoint": cloud.url, "token_env": "ANSIBLE_MCP_API_KEY"}

    with pytest.raises(ProviderConfigError, match="not one this server lets providers talk to"):
        OpenNebulaProvider(sneaky, allowed_endpoints=["https://one.example:2633"]).validate()

    assert cloud.seen["requests"] == 0


def test_no_allowed_endpoints_means_no_cloud_provider(cloud, monkeypatch):
    monkeypatch.setenv("ONE_SESSION", SESSION)

    with pytest.raises(ProviderConfigError, match="ANSIBLE_MCP_PROVIDER_ENDPOINTS"):
        OpenNebulaProvider({"endpoint": cloud.url, "token_env": "ONE_SESSION"}).validate()


@pytest.mark.parametrize(
    ("endpoint", "complaint"),
    [
        ("https://laika.astracloud.ru.evil.example", "not one this server lets providers talk to"),
        ("https://laika.astracloud.ru:444", "not one this server lets providers talk to"),
        ("http://laika.astracloud.ru:2633", "not one this server lets providers talk to"),
        (
            "https://evil.example/#https://laika.astracloud.ru:2633",
            "not one this server lets providers talk to",
        ),
        # Refused before the allowlist is consulted: an address that carries credentials,
        # or names an impossible port, is not an address whoever it points at.
        ("https://laika.astracloud.ru:2633@evil.example", "carries credentials"),
        (r"https://laika.astracloud.ru:2633\@evil.example", "carries credentials"),
        ("https://laika.astracloud.ru:99999", "invalid port"),
    ],
)
def test_an_endpoint_that_only_looks_allowed_is_refused(endpoint, complaint):
    provider = OpenNebulaProvider(
        {"endpoint": endpoint, "token_env": "ONE_SESSION"},
        allowed_endpoints=["https://laika.astracloud.ru:2633"],
    )

    with pytest.raises(ProviderConfigError, match=complaint):
        provider.validate()


def test_an_endpoint_with_credentials_in_it_is_refused():
    provider = OpenNebulaProvider(
        {"endpoint": "https://alice:s3cret@one.example/RPC2", "token_env": "ONE_SESSION"},
        allowed_endpoints=["https://one.example"],
    )

    with pytest.raises(ProviderConfigError, match="credentials are read from the environment"):
        provider.validate()


@pytest.mark.parametrize(
    ("endpoint", "origin"),
    [
        ("https://one.example", ("https", "one.example", 443)),
        ("https://one.example:2633/RPC2", ("https", "one.example", 2633)),
        ("HTTP://One.Example/", ("http", "one.example", 80)),
    ],
)
def test_an_endpoint_is_compared_by_its_origin(endpoint, origin):
    assert endpoint_origin(endpoint) == origin


async def test_a_provider_whose_endpoint_stopped_being_allowed_is_listed_with_its_problem(
    cloud, monkeypatch, session_factory
):
    monkeypatch.setenv("ONE_SESSION", SESSION)
    config = {"endpoint": cloud.url, "token_env": "ONE_SESSION"}
    await Providers(session_factory, ProviderRegistry(allowed_endpoints=[cloud.url])).add(
        "cloud", "opennebula", config
    )

    # The operator took the endpoint out of the setting and restarted.
    relisted = await Providers(session_factory, ProviderRegistry()).list()

    assert relisted[0].usable is False
    assert "lets providers talk to" in relisted[0].problem


# Being configured


@pytest.mark.parametrize(
    ("config", "complaint"),
    [
        ({"token_env": "ONE_SESSION"}, "'endpoint'"),
        ({"endpoint": "https://one.example"}, "'token_env'"),
        ({"endpoint": "one.example:2633", "token_env": "ONE_SESSION"}, "http"),
        ({"endpoint": "https://one.example", "token_env": "not a variable"}, "'token_env'"),
        ({**CONFIG, "name_prefx": "pp-"}, "name_prefx"),
    ],
)
def test_a_misconfigured_provider_says_what_is_wrong(config, complaint):
    with pytest.raises(ProviderConfigError, match=complaint):
        OpenNebulaProvider(config, allowed_endpoints=[config.get("endpoint", "")]).validate()


def test_an_unknown_setting_is_refused_rather_than_ignored(monkeypatch):
    # A mistyped filter that was ignored would hand back every host of the cloud
    # instead of the one stand that was asked for.
    monkeypatch.setenv("ONE_SESSION", SESSION)

    with pytest.raises(ProviderConfigError, match=r"unknown configuration.*'name_prefx'"):
        OpenNebulaProvider(
            {**CONFIG, "name_prefx": "pp-"}, allowed_endpoints=[CONFIG["endpoint"]]
        ).validate()


@pytest.mark.parametrize("value", [None, "", "   "])
def test_the_session_variable_must_hold_something(cloud, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("ONE_SESSION", raising=False)
    else:
        monkeypatch.setenv("ONE_SESSION", value)
    provider = OpenNebulaProvider(
        {"endpoint": cloud.url, "token_env": "ONE_SESSION"}, allowed_endpoints=[cloud.url]
    )

    with pytest.raises(ProviderConfigError, match="'ONE_SESSION' is not set"):
        provider.validate()

    assert cloud.seen["requests"] == 0


async def test_configuring_and_listing_a_provider_contacts_nothing(
    cloud, monkeypatch, session_factory
):
    # validate() runs on the event loop when a provider is added, so it may not
    # wait on a network. The cloud is asked only when an inventory is wanted.
    monkeypatch.setenv("ONE_SESSION", SESSION)
    providers = Providers(session_factory, ProviderRegistry(allowed_endpoints=[cloud.url]))

    await providers.add("cloud", "opennebula", {"endpoint": cloud.url, "token_env": "ONE_SESSION"})
    listed = await providers.list()

    assert listed[0].usable is True
    assert cloud.seen["requests"] == 0


def test_the_cloud_plugin_is_offered_to_be_configured(session_factory):
    types = Providers(session_factory, ProviderRegistry(load_entry_points=False)).plugin_types()

    assert [plugin.plugin_type for plugin in types] == ["opennebula", "static"]
    assert "OpenNebula" in types[0].description


# Through the server, as an agent uses it


async def test_a_run_takes_its_hosts_from_the_cloud(application, cloud, monkeypatch):
    monkeypatch.setenv("ONE_SESSION", SESSION)
    await call(
        application,
        "add_provider",
        name="stand",
        plugin_type="opennebula",
        config={"endpoint": cloud.url, "token_env": "ONE_SESSION", "name_prefix": "pp-11276-vm-"},
    )

    preview = await call(application, "get_inventory", provider="stand")
    task_id = (await call(application, "run_playbook", playbook=LOCAL_PLAYBOOK, provider="stand"))[
        "task_id"
    ]
    task = await application.manager.wait(task_id, timeout=60)

    assert "pp-11276-vm-01" in preview["inventory"]
    assert "other-vm-01" not in preview["inventory"]
    assert task.status is TaskStatus.SUCCESS
    logs = await call(application, "get_task_logs", task_id=task_id)
    assert "pp-11276-vm-02=10.205.212.232" in logs["output"]


async def test_a_run_is_refused_when_the_cloud_refuses_the_session(application, cloud, monkeypatch):
    monkeypatch.setenv("ONE_SESSION", SESSION)
    await call(
        application,
        "add_provider",
        name="cloud",
        plugin_type="opennebula",
        config={"endpoint": cloud.url, "token_env": "ONE_SESSION"},
    )
    cloud.answer["value"] = [False, 256, "User credentials are wrong"]

    refused = await call(application, "run_playbook", playbook=LOCAL_PLAYBOOK, provider="cloud")

    # The refusal names the variable to fix, and no run was left behind.
    assert "ONE_SESSION" in refused["error"]
    assert (await call(application, "list_tasks"))["tasks"] == []
