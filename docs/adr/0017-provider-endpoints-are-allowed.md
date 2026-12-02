# ADR-0017: A provider talks only to endpoints the installation allows

## Status

Accepted (2026-12-02)

## Context

The OpenNebula provider is the first that reaches over the network: it asks a
cloud, over XML-RPC, which virtual machines exist. More will follow, and each
needs a credential that arrives as an environment variable named by the
configuration (ADR-0006).

Provider configuration is supplied through a tool call, so in the intended use
an agent writes it, the endpoint included. Taken together, that gave a caller
two choices: which address this process connects to, and which environment
variable it reads the session from. A provider configured with `endpoint`
pointed at someone else's host and `token_env` set to `ANSIBLE_MCP_API_KEY`
would have made the controller post its own key there, and the same for any
other variable in its environment.

The objection that the caller already holds the key is true while isolation is
off, and stops being true when it is on. The point of ADR-0016 is that a run
cannot step out of its sandbox. A provider runs in the controller's own process,
with the controller's environment, and would have been exactly that step.

## Decision

A plugin is constructed with the origins this installation permits it to open a
connection to, and a plugin that talks to the network must refuse an endpoint
outside them. An origin is a scheme, a host and a port, compared as a whole: a
path, a default port written out, or a look-alike host name does not make two
endpoints the same one.

By default no origin is allowed. `ANSIBLE_MCP_PROVIDER_ENDPOINTS` lets the
operator, who runs the process, name the clouds. A cloud provider configured
with another endpoint is refused when it is added, with the setting named in the
refusal, and a stored provider whose endpoint is no longer allowed is listed as
unusable.

The reach policy is part of the plugin contract rather than a check inside one
plugin, as the read policy is (ADR-0011), so a third-party provider is told what
it may reach instead of having to guess.

A provider's `validate()` may not open a connection: it runs on the event loop
when a provider is added. The endpoint is checked against the policy there, and
the cloud is first asked when an inventory is wanted, which already happens off
the loop.

## Consequences

+ Configuring a provider sends nothing anywhere the operator has not named.
+ Widening reach is an operator's decision in the environment, not a caller's
  decision in a tool call.
+ The refusal names the setting and lists what is allowed.
+ Isolation keeps its meaning with a network provider present.
- Every cloud an operator wants is one more line in the environment.
- Plugin authors have one more parameter to honour.
- `list_providers` calls a cloud provider usable when it is configured
  correctly, not when the cloud has answered.

## Alternatives considered

- **Trust the configured endpoint, since the caller holds the key anyway.**
  Rejected: true only without isolation, and ADR-0016 exists for the other case.
- **Restrict the names a `token_env` may have.** Rejected as the sole control:
  it still sends a provider's own session wherever the endpoint says. With the
  endpoint confined it adds nothing, because a secret can then only reach an
  address the operator chose.
- **Check the endpoint inside the OpenNebula provider only.** Rejected for the
  reason ADR-0011 rejected the same for files: the next provider would have to
  rediscover the rule, and a third-party one would not know it exists.
- **Ask the cloud when the provider is added, to verify the session.** Rejected:
  `validate()` runs on the event loop, and a cloud that is slow to answer would
  stall every other call in the session.
