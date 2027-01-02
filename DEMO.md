# Demo: run the bridge with the built-in echo agent

No external agent CLI required. The `echo` adapter returns your instruction,
so this verifies install, auth, and the task round-trip end to end.
Verified by the maintainer on 2027-01-02 (Python 3, Linux): health, agents
list, echo task `queued → done` with result `[echo] hello bridge`, plus
`tests/test_bridge.py` all passing.

## 1. Start the bridge

```bash
git clone https://github.com/BiuaiLu/local-agent-bridge.git
cd local-agent-bridge
python3 bridge.py
# first run generates config.json with a random token — keep it secret, never commit it
# [bridge] 监听 http://127.0.0.1:8765
```

## 2. Health check (no auth)

```bash
curl http://127.0.0.1:8765/health
# {"ok": true, "time": "...", "agents": ["echo", ...]}
```

## 3. List agents (auth required)

```bash
TOKEN=$(python3 -c "import json;print(json.load(open('config.json'))['token'])")
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8765/agents
```

## 4. Dispatch an echo task and poll it

```bash
curl -X POST http://127.0.0.1:8765/tasks \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"agent_id":"echo","instruction":"hello bridge"}'
# {"task_id": "<id>", "status": "queued"}

curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8765/tasks/<id>
# {"status": "done", "result": "[echo] hello bridge", ...}
```

## 5. Run the smoke tests

```bash
python3 tests/test_bridge.py
# ok health / ok auth rejection / ok agents list / ok echo round-trip /
# ok whitelist enforcement / ok unknown agent rejection / ALL TESTS PASSED
```

## Next steps

Enable only the agents you actually use in `config.json` (see
`config.example.json`), set `workdir_whitelist` to your project folders, and
keep the bridge on `127.0.0.1` or a private tunnel (e.g. Tailscale) — never
expose it to the public internet. See README.md and SECURITY.md.
