# Local Agent Bridge

[中文说明](README.zh-CN.md)

Dispatch tasks from anywhere to the AI agents running on **your own computer** — no cloud API keys, no per-token billing for the agents you already subscribe to.

Local Agent Bridge is a zero-dependency Python service (3.10+, standard library only) that exposes your local coding/office agents behind one small HTTP API. A remote scheduler (a cloud app, a chat bot, your phone) sends a task over a private tunnel such as [Tailscale](https://tailscale.com); the bridge runs the right local agent CLI, waits for it, and returns the result plus evidence (exit status, stderr tail, model actually used).

## Why

- **Use subscriptions you already pay for.** Antigravity, Codex, WorkBuddy, Doubao desktop and DSH all run locally with their own login state. The bridge reuses that instead of buying separate API access.
- **One API for many agents.** `POST /tasks` with `agent_id`, poll `GET /tasks/{id}`. Each agent has its own concurrency limit, so a slow GUI agent never blocks a fast CLI one.
- **Safety by default.** Binds to `127.0.0.1` unless you say otherwise, every endpoint except `/health` needs a Bearer token (auto-generated on first run), agent working directories are restricted to a whitelist, and permission-skipping flags are off unless you explicitly enable them.
- **Honest results.** Failures, timeouts and soft-denied actions are returned as-is with evidence — the bridge never fakes a success.

## Supported agents

| agent_id | Agent | How it runs |
|---|---|---|
| `echo` | Built-in self-test | Returns the instruction, no external call |
| `antigravity` | Antigravity CLI (`agy`) | `agy -p … --output-format json --sandbox` |
| `dsh` | DSH (DeepSeek Harness) | `dsh --profile headless …` |
| `doubao` | Doubao Work desktop app | Via an external `doubao-mcp` MCP server (CDP), with model/thinking selection and read-back verification; disabled by default, point `mcp_server` at your copy of [musdrop/doubao-mcp](https://github.com/musdrop/doubao-mcp) (MIT, by Mussy Hu) |
| `workbuddy` | WorkBuddy (`codebuddy` CLI) | `codebuddy -p`, prompt via stdin, optional `--model` |
| `codex` | Codex CLI | `codex exec --sandbox workspace-write` |

You only need the agents you actually use — disable the rest in `config.json`.

## Quick start

```bash
python bridge.py
# first run generates config.json with a random token — keep it secret
```

```bash
curl http://127.0.0.1:8765/health

curl -H "Authorization: Bearer <token from config.json>" \
     http://127.0.0.1:8765/agents

curl -X POST http://127.0.0.1:8765/tasks \
     -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
     -d '{"agent_id":"echo","instruction":"hello bridge"}'
# -> {"task_id":"…","status":"queued"}

curl -H "Authorization: Bearer <token>" http://127.0.0.1:8765/tasks/<task_id>
```

To reach the bridge from another device, put both ends on a private network (e.g. Tailscale) and set `host` in `config.json` to the tunnel interface IP. **Do not expose the bridge to the public internet** — the token is the only gate, and tasks can run code on your machine.

## Configuration

See [`config.example.json`](config.example.json). Key fields:

- `host` / `port` — listen address, default `127.0.0.1:8765`
- `token` — Bearer token, auto-generated if empty; never commit `config.json`
- `workdir_whitelist` — directories agents may work in (default: the bridge folder). Add your project folders here.
- `agents.<id>.enabled` / `concurrency` / `workdir` / `command` — per-agent switches
- `agents.antigravity.skip_permissions`, `agents.workbuddy.skip_permissions` — off by default; enabling lets the agent act without approval prompts. Understand the risk first.
- Per-task fields: `instruction` (required), `context`, `workdir`, `timeout_secs`, and for Doubao/WorkBuddy also `model` (and `thinking` for Doubao). Prompt length is capped at 24,000 chars (Windows command-line limit); longer background goes in a file the task references.

## Tests

```bash
python tests/test_bridge.py
```

Spawns the bridge on a scratch port and checks health, auth rejection, the echo round-trip, and whitelist enforcement. No agent CLIs required.

## Status

Used daily by the maintainer to dispatch work from a cloud scheduler to five local agents on one Windows PC. The Doubao adapter tracks that client's UI changes (mode labels, model picker) and verifies the actually-selected model by reading the UI back before sending.

## License

MIT — see [LICENSE](LICENSE).
