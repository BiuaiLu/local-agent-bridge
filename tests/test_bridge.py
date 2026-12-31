#!/usr/bin/env python3
"""Smoke tests: health, auth, echo round-trip, whitelist enforcement.

Runs the bridge in a temp dir on a scratch port. No agent CLIs required.
"""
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


def main():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="bridge-test-"))
    shutil.copy(ROOT / "bridge.py", tmp / "bridge.py")
    (tmp / "config.json").write_text(json.dumps({
        "host": "127.0.0.1", "port": PORT, "token": TOKEN,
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
        print("ok health")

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
        assert status == 400, f"unknown agent should be 400, got {status}"
        print("ok unknown agent rejection")

        print("ALL TESTS PASSED")
    finally:
        proc.terminate()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
