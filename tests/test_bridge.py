#!/usr/bin/env python3
"""Smoke tests: health, auth, echo round-trip, whitelist enforcement.

Runs the bridge in a temp dir on a scratch port. No agent CLIs required.
"""
import hashlib
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

PORT = 18765
TOKEN = "test-token"
ROOT = pathlib.Path(__file__).resolve().parent.parent


def req(method, path, data=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    r = urllib.request.Request(
        f"http://127.0.0.1:{PORT}{path}", method=method,
        data=json.dumps(data).encode() if data else None, headers=headers)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def main(scoped=False):
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="bridge-test-"))
    shutil.copy(ROOT / "bridge.py", tmp / "bridge.py")
    (tmp / "config.json").write_text(json.dumps({
        "host": "127.0.0.1", "port": PORT, "token": TOKEN,
        **({"clients": {
            key: {"sha256": hashlib.sha256(key.encode()).hexdigest(),
                  "agents": ["echo"], "expires_at": 1 if key == "expired" else int(time.time()) + 600}
            for key in (TOKEN, "other", "expired")
        }, "token": "disabled"} if scoped else {}),
        "workdir_whitelist": [str(tmp)],
    }), encoding="utf-8")
    proc = subprocess.Popen([sys.executable, str(tmp / "bridge.py")],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True)
    try:
        for _ in range(50):
            try:
                status, body = req("GET", "/health")
                break
            except Exception:
                time.sleep(0.2)
        assert status == 200 and body["ok"], f"health failed: {status} {body}"
        assert "agents" not in body
        assert req("GET", "/agents", token="wrong")[0] == 401
        if scoped:
            for key in ("disabled", "expired"):
                assert req("GET", "/agents", token=key)[0] == 401
            assert len(req("GET", "/agents", token=TOKEN)[1]["agents"]) == 1
            data = {"agent_id": "echo", "instruction": "hello", "task_id": "once"}
            assert req("POST", "/tasks", data, token=TOKEN)[0] == 202
            assert req("GET", "/tasks/once", token="other")[0] == 404
            assert req("POST", "/tasks", data, token="other")[0] == 409
            print("ok client isolation and expiry")

        status, _ = req("GET", "/agents")
        assert status == 401, f"unauthenticated /agents should be 401, got {status}"
        print("ok auth rejection")

        status, body = req("GET", "/agents", token=TOKEN)
        assert status == 200 and any(a["id"] == "echo" for a in body["agents"])
        print("ok agents list")

        status, body = req("POST", "/tasks",
                           {"agent_id": "echo", "instruction": "hello"},
                           token=TOKEN)
        assert status == 202, f"echo submit failed: {status} {body}"
        tid = body["task_id"]
        for _ in range(50):
            status, body = req("GET", f"/tasks/{tid}", token=TOKEN)
            if body["status"] in ("done", "failed", "timeout"):
                break
            time.sleep(0.2)
        assert body["status"] == "done" and "hello" in body["result"], body
        print("ok echo round-trip")

        status, body = req("POST", "/tasks",
                           {"agent_id": "antigravity", "instruction": "x",
                            "workdir": "/etc"}, token=TOKEN)
        if scoped:
            assert status == 403
        else:
            assert status == 202, f"submit failed: {status} {body}"
            tid = body["task_id"]
            for _ in range(50):
                status, body = req("GET", f"/tasks/{tid}", token=TOKEN)
                if body["status"] in ("done", "failed", "timeout"):
                    break
                time.sleep(0.2)
            assert body["status"] == "failed" and "白名单" in (body["error"] or ""), body
            print("ok whitelist enforcement")

        status, _ = req("POST", "/tasks",
                        {"agent_id": "nope", "instruction": "x"}, token=TOKEN)
        assert status == (403 if scoped else 400)
        print("ok unknown agent rejection")

        print("ALL TESTS PASSED")
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
    main(True)
