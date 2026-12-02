# ansible-mcp

[![CI](https://github.com/ppavlovrus/simple_ansible_controller/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/ppavlovrus/simple_ansible_controller/actions/workflows/ci.yml)

A minimal Ansible controller with an MCP interface, for AI agents — and a REST
API for the humans who work alongside them.

Give it a playbook and an inventory; it runs them and keeps the history, the logs
and the artifacts of every run. One process, one SQLite file, one container. No
database server, no message broker, no worker fleet.

*Русская версия: [README.ru.md](README.ru.md)*

## Why

Running Ansible against a handful of hosts is easy. Running it *programmatically*
is not, and the moment you want that the options get heavy: AWX and Ansible
Automation Platform need PostgreSQL, Redis, RabbitMQ, Receptor and in practice
Kubernetes. For fifty hosts that control plane costs more than the problem it
solves.

And an AI agent driving infrastructure needs a machine-facing interface. A REST
API designed for a human clicking through a UI means deep object graphs and a
dozen calls to launch one job; an agent wants a handful of well-named verbs.

That is what this is: a **dumb executor** with an agent-shaped interface. It does
not write playbooks and does not decide what to run — the calling agent does
both. See [docs/concept.md](docs/concept.md).

## Quick start

The three-line version is below; the [user guide](docs/user-guide.md) is the same
path with every step explained, plus what to do when it does not work.

The fastest path is stdio, where the client launches the process. The package
is `ansible-mcp-controller` on PyPI, and ansible-core arrives with it:

```bash
uv tool install ansible-mcp-controller
ansible-mcp                   # speaks MCP on stdin/stdout
```

In Claude Code, or any MCP client:

```json
{
  "mcpServers": {
    "ansible-mcp": {
      "command": "uvx",
      "args": ["--from", "ansible-mcp-controller", "ansible-mcp"],
      "env": { "ANSIBLE_MCP_DATA_DIR": "/tmp/ansible-mcp" }
    }
  }
}
```

As a container, serving over HTTP:

```bash
docker build -f Containerfile -t ansible-mcp .
mkdir -p data && sudo chown 1000:1000 data     # the image runs as uid 1000
docker run -p 8080:8080 -v ./data:/data \
  -e ANSIBLE_MCP_API_KEY="$(openssl rand -hex 32)" ansible-mcp
```

The key is not optional there: the container listens beyond loopback, and the
server refuses to serve an unauthenticated endpoint that executes playbooks.
For a host installation, see [packaging](packaging/README.md).

## The tools

| Tool | What it does |
|---|---|
| `run_playbook` | Starts a run and returns a task id; the run continues in the background. `check=true` is a dry run: it contacts the hosts and changes nothing |
| `syntax_check_playbook` | Parses a playbook and says whether it is valid, contacting nothing |
| `get_task_status` | pending, running, success, failed or cancelled, with timestamps and exit code |
| `get_task_logs` | What Ansible printed, the tail by default, secrets removed; `after_line` pages forward without re-reading |
| `cancel_task` | Stops a queued or running playbook; needs `confirm=true` |
| `list_tasks` | Recent runs, newest first, filterable by status |
| `save_playbook` / `list_playbooks` / `get_playbook` / `delete_playbook` | Playbooks by name, so a run need not carry its text |
| `add_provider` / `list_providers` / `get_inventory` / `delete_provider` | Where an inventory comes from |

A provider is a small plugin that produces an inventory: `static` ships built in,
and so does `opennebula`, which lists the running VMs of an OpenNebula cloud (the
operator names the cloud in `ANSIBLE_MCP_PROVIDER_ENDPOINTS` first). Others
register through the `ansible_mcp.providers` entry point group.

## The same thing with curl

When it serves HTTP, every one of those operations is also at `/api/v1`, on the
same port as `/mcp` and behind the same token:

```bash
curl -si -X POST http://127.0.0.1:8080/api/v1/runs \
  -H "Authorization: Bearer $ANSIBLE_MCP_API_KEY" -H 'Content-Type: application/json' \
  -d '{"playbook_name":"site","provider":"lab"}'
HTTP/1.1 202 Accepted
location: /api/v1/runs/8aeac1aeb682464c81b55b0a338e45ec
```

Then `GET /api/v1/runs/{id}` follows it and `.../logs` reads what it printed.
MCP stays the primary interface and REST is the second door onto the same
operations (ADR-0002, ADR-0015); the schema is at `/api/v1/openapi.json`, and
the [user guide](docs/user-guide.md#the-rest-surface-for-people-and-scripts) has
the whole loop.

## What it deliberately does not do

- **No RBAC, no multi-tenancy.** One key gates the instance.
- **No horizontal scaling.** One node, concurrency bounded by a semaphore.
- **No web UI.**
- **No playbook generation.** That is the calling agent's job, and the LLM layer
  the prototype had was removed rather than ported.

Each of these is a decision with its reasoning and its rejected alternatives in
the [decision log](docs/adr/INDEX.md). Outgrowing them is the signal to move to a
full platform, and that boundary is what keeps this project small.

## Security: the API key is shell access

Read this before exposing the endpoint to anything.

**Whoever holds the API key can run arbitrary code on the controller host**, as
the user the service runs as. Not through a bug — through the feature. A playbook
with `hosts: localhost`, or an inventory line carrying
`ansible_connection=local`, executes on the controller itself, and the controller
is built to run whatever playbook it is handed: it does not inspect, judge or
restrict them ([ADR-0004](docs/adr/0004-dumb-executor.md)).

So treat the key exactly as you would an SSH login to that host. One key covers
the whole instance, there is no per-caller identity, and the audit log records
what was done rather than by whom.

What reduces the blast radius today:

- Run it as an unprivileged user. The container image and the Debian package
  both do; a manual install should too.
- Give that user only the SSH credentials it needs, and no sudo on the
  controller.
- Keep the endpoint off the network unless it has to be on it. The stdio
  transport has no port at all, and a loopback bind needs no key because
  reaching it already means being on the machine.

What actually fixes it is running each playbook inside a container rather than
on the host, and that now exists. It is off by default, because it needs a
container runtime and this project promises none:

```bash
ANSIBLE_MCP_ISOLATION=true
ANSIBLE_MCP_CONTAINER_RUNTIME=podman
ANSIBLE_MCP_EXECUTION_IMAGE=my-execution-environment:latest
```

With it on, a playbook that says `hosts: localhost` runs inside a container and
the controller's filesystem is not there to touch. The operator turns it on for
the whole installation and a run may pick its image but cannot decline the
sandbox, which is what stops a caller stepping out of it
([ADR-0008](docs/adr/0008-execution-environments.md),
[ADR-0016](docs/adr/0016-isolation-is-an-installation-choice.md)). The
[packaging notes](packaging/README.md#two-shapes-of-the-installation) have the
full setup; it is for the Debian package, not the container image, which already
isolates the whole service from its host.

What it does not change is the fleet: whoever holds the key can still run any
playbook against every host the controller's credentials reach. Isolation bounds
the damage on this machine, not on the machines it manages.

## Working on it

```bash
poetry install
poetry run task tests        # 250 tests
poetry run task lint         # ruff + ruff format + mypy
make integration             # playbooks against real hosts over SSH
poetry run task eval         # can a local model actually drive this?
```

The eval harness is not decoration: it reads the tool schemas from the running
server and measures whether a model picks the right tool. Several tool
descriptions and the whole argument-coercion layer exist because it failed first.
See [evals/README.md](evals/README.md).

Contributors, human or otherwise, start at [AGENTS.md](AGENTS.md).

## Documentation

| | |
|---|---|
| [User guide](docs/user-guide.md) | Install, connect, and everything it can do |
| [Concept](docs/concept.md) | The problem, the consumers, the trade-offs |
| [Architecture](docs/architecture.md) | What the code does now |
| [Configuration](docs/configuration.md) | Every setting |
| [Reaching hosts](docs/connecting-hosts.md) | Keys, passwords and host keys, per install method |
| [Decision log](docs/adr/INDEX.md) | Why the boundaries are where they are |
| [Packaging](packaging/README.md) | Container and Debian package |
| [Evals](evals/README.md) | Measuring whether an agent can drive it |
| [Integration](integration/README.md) | Connecting a client, and a ready-made skill |
| [Roadmap](docs/ru/roadmap.md) | What is done and what is next *(in Russian)* |

## Status

The core works: runs, cancellation, timeouts, recovery after a crash, playbook
storage, providers, redaction, an audit trail, a checked token and both
surfaces — MCP and REST. Cloud inventory: OpenNebula; other clouds are next, see
the roadmap.

## License

Apache-2.0 — see [LICENSE](LICENSE).
