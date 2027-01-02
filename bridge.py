#!/usr/bin/env python3
"""Local Agent Bridge — 本地 Agent 桥接服务（零依赖，Python 3.10+ 标准库）。

远程调度端（如云端应用）经 Tailscale 等私有隧道调用本服务，
把任务派给运行在你自己电脑上的本地 Agent：
  GET  /health          健康状态
  GET  /agents          可用 Agent 清单
  POST /tasks           提交任务（异步）
  GET  /tasks/{id}      查询任务状态与结果

内置适配器：echo（自测）、Antigravity（agy CLI）、DSH（DeepSeek Harness）、
豆包工作桌面版（经 doubao-mcp）、WorkBuddy（codebuddy CLI）、Codex CLI。
不需要的适配器在 config.json 里把 enabled 改为 false 即可。

安全：只监听 BRIDGE_HOST（默认 127.0.0.1）；除 /health 外均需 Bearer Token。
配置见 config.json（同目录），Token 首次启动自动生成并写入 config.json。
"""
import hashlib
import json
import os
import pathlib
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = pathlib.Path(__file__).parent
CONFIG_PATH = BASE / "config.json"
TASKS = {}
LOCK = threading.Lock()
CONFIG_VERSION = 2
# Windows 命令行总长上限约 32767 字符，提示词留出余量，超长直接报错不截断。
MAX_PROMPT_CHARS = 24000

DEFAULT_CONFIG = {
    "config_version": CONFIG_VERSION,
    "host": "127.0.0.1",
    "port": 8765,
    "token": "",
    "workdir_whitelist": [str(BASE)],
    "agents": {
        "echo": {"name": "回显测试", "skills": ["测试"], "concurrency": 4, "enabled": True},
        "antigravity": {"name": "Antigravity (agy CLI)",
                        "skills": ["工程实现", "代码审查", "测试", "脚本"],
                        "concurrency": 1, "enabled": True,
                        "command": ["agy"],
                        "workdir": str(BASE),
                        "output_format": "json",
                        "sandbox": True,
                        "skip_permissions": False},
        "dsh": {"name": "DSH (DeepSeek Harness)",
                "skills": ["策略规划", "知识库", "量化研究", "验收"],
                "concurrency": 1, "enabled": True,
                "command": ["dsh", "--profile", "headless"],
                "workdir": str(BASE),
                "permission_mode": "",
                "approval_policy": "",
                "extra_args": []},
        "doubao": {"name": "豆包工作",
                   "skills": ["联网检索", "读本地文件", "图片视频生成", "办公任务"],
                   "concurrency": 1, "enabled": False,
                   "mcp_server": str(BASE / "doubao-mcp" / "server.mjs"),
                   "workdir": str(BASE),
                   # 默认模型/思考档位：留空 = 不切换、用客户端当前选择；
                   # 填了则每次派活先切换并回读验证。改 config.json 后
                   # 无需重启桥接，下一次派活即生效（见 doubao_defaults）。
                   "model": "",
                   "thinking": ""},
        "workbuddy": {"name": "WorkBuddy (codebuddy CLI)",
                      "skills": ["办公文档", "表格", "腾讯生态", "工程"],
                      "concurrency": 1, "enabled": True,
                      "command": ["codebuddy", "-p"],
                      "workdir": str(BASE),
                      "skip_permissions": False},
        "codex": {"name": "Codex CLI", "skills": ["工程实现", "测试", "脚本"],
                  "concurrency": 1, "enabled": True,
                  "command": ["codex", "exec", "--sandbox", "workspace-write"],
                  "workdir": str(BASE)},
    },
}


def load_config():
    if CONFIG_PATH.exists():
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    else:
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    changed = False
    old_version = cfg.get("config_version", 1)
    # 合并新版本默认项（不覆盖用户已有设置），旧 config 也能拿到新适配器。
    for key, value in DEFAULT_CONFIG.items():
        if key not in cfg:
            cfg[key] = json.loads(json.dumps(value))
            changed = True
    cfg.setdefault("agents", {})
    for aid, agent in DEFAULT_CONFIG["agents"].items():
        if aid not in cfg["agents"]:
            cfg["agents"][aid] = json.loads(json.dumps(agent))
            changed = True
        else:
            for key, value in agent.items():
                if key not in cfg["agents"][aid]:
                    cfg["agents"][aid][key] = value
                    changed = True
    if old_version < CONFIG_VERSION:
        cfg["config_version"] = CONFIG_VERSION
        changed = True
    if "clients" not in cfg and not cfg.get("token"):
        cfg["token"] = secrets.token_urlsafe(32)
        changed = True
        print(f"[bridge] 已生成 Token 并写入 {CONFIG_PATH}，请勿外泄")
    if changed:
        if os.name == "posix":
            CONFIG_PATH.touch(mode=0o600, exist_ok=True)
            CONFIG_PATH.chmod(0o600)
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                               encoding="utf-8")
    return cfg


def client_index(cfg):
    if "clients" not in cfg:
        return None
    clients = cfg["clients"]
    if not isinstance(clients, dict) or not clients:
        raise ValueError("clients must be a nonempty object")
    index = {}
    for name, policy in clients.items():
        digest = policy["sha256"]
        allowed = policy["agents"]
        expiry = policy["expires_at"]
        if (not name or len(digest) != 64 or digest in index
                or any(c not in "0123456789abcdef" for c in digest)
                or not isinstance(allowed, list)
                or any(a not in cfg["agents"] for a in allowed)
                or type(expiry) is not int or expiry <= 0):
            raise ValueError("Invalid client policy or duplicate digest")
        index[digest] = (name, allowed, expiry)
    return index


CFG = load_config()
CLIENTS = client_index(CFG)


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def validate_workdir(task, agent_cfg):
    workdir = task.get("workdir") or agent_cfg.get("workdir")
    whitelist = CFG.get("workdir_whitelist", [])
    if workdir and whitelist:
        target = pathlib.Path(workdir)
        ok = False
        for entry in whitelist:
            root = pathlib.Path(entry)
            # Windows 路径大小写不敏感；前缀匹配带分隔符，防同前缀目录绕过。
            if str(target).lower() == str(root).lower() or \
                    str(target).lower().startswith(str(root).lower().rstrip("\\/") + "\\") or \
                    str(target).lower().startswith(str(root).lower().rstrip("\\/") + "/"):
                ok = True
                break
        if not ok:
            raise ValueError(f"工作目录不在白名单内: {workdir}")
    return workdir


def build_prompt(task):
    prompt = task["instruction"]
    if task.get("context"):
        prompt = f"背景：{task['context']}\n\n任务：{task['instruction']}"
    prompt += ("\n\n约束：只在当前工作目录内读写文件；不删除文件、不对外发送、"
               "不产生花费；完成后汇报改了哪些文件、跑了什么测试及结果。")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError(
            f"提示词 {len(prompt)} 字符超过上限 {MAX_PROMPT_CHARS}，"
            "请拆小任务或把长背景写成工作目录内的文件再引用路径")
    return prompt


def resolve_command(cmd):
    """把命令首项解析成绝对路径；Windows 的 .cmd/.bat 垫片需经 cmd /c 启动。"""
    exe = shutil.which(cmd[0])
    if not exe:
        raise RuntimeError(
            f"找不到命令 {cmd[0]}，请确认已安装并在 PATH 中"
            f"（PowerShell 里跑 {cmd[0]} --version 验证）")
    if exe.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", exe] + list(cmd[1:])
    return [exe] + list(cmd[1:])


def run_cli(cmd, workdir, timeout_secs):
    return subprocess.run(cmd, cwd=workdir or None, capture_output=True,
                          text=True, encoding="utf-8", errors="replace",
                          timeout=timeout_secs)


def run_echo(task):
    return {"result": f"[echo] {task['instruction']}", "evidence": "回显适配器，无外部调用"}


def run_antigravity(task):
    """agy 无头模式：agy -p <prompt> --output-format json --sandbox。

    前提：本机已装 Antigravity CLI，且先交互式跑过一次 agy 完成登录，
    无头模式复用缓存凭据。默认不加 --dangerously-skip-permissions：
    需审批的动作会被软拒绝并写进 stderr，随 evidence 回传验收。
    """
    agent_cfg = CFG["agents"]["antigravity"]
    workdir = validate_workdir(task, agent_cfg)
    timeout = int(task.get("timeout_secs", 900))
    output_format = agent_cfg.get("output_format", "json")
    cmd = list(agent_cfg.get("command", ["agy"])) + ["-p", build_prompt(task)]
    if output_format:
        cmd += ["--output-format", output_format]
    if agent_cfg.get("sandbox", True):
        cmd.append("--sandbox")
    if agent_cfg.get("skip_permissions"):
        cmd.append("--dangerously-skip-permissions")
    cmd += ["--print-timeout", f"{timeout}s"]
    # 外层超时留 30 秒余量，让 agy 自己的 print-timeout 先触发并落日志。
    proc = run_cli(resolve_command(cmd), workdir, timeout + 30)
    stderr_tail = (proc.stderr or "")[-4000:]
    if output_format == "json":
        try:
            envelope = json.loads(proc.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            envelope = None
        if envelope is not None:
            evidence = json.dumps(
                {k: envelope.get(k) for k in
                 ("conversation_id", "status", "duration_seconds", "usage")},
                ensure_ascii=False)
            if stderr_tail.strip():
                evidence += f"\nstderr: {stderr_tail}"
            if envelope.get("status") != "SUCCESS" or proc.returncode != 0:
                raise RuntimeError(
                    f"agy 状态 {envelope.get('status')} 退出码 {proc.returncode}: "
                    f"{envelope.get('error') or stderr_tail[-1000:]}")
            return {"result": (envelope.get("response") or "").strip(),
                    "evidence": evidence}
    if proc.returncode != 0:
        raise RuntimeError(f"agy 退出码 {proc.returncode}: {stderr_tail[-1000:]}")
    return {"result": proc.stdout.strip(), "evidence": stderr_tail}


def run_dsh(task):
    """DSH 无头模式：dsh --profile headless "<任务>"。

    一次性会话：当前工作目录即工作区根，最终回复打到 stdout 后退出，
    退出码 0=完成、1=失败，stderr 为推理流/错误。前提：本机已装 dsh
    且模型凭据已配置（Web UI 里配过即可，headless 复用同一 DSH_HOME）。
    permission_mode/approval_policy 默认不传（用 DSH 自己的安全默认，
    如 workspace-write），确认本机版本支持后再在 config.json 里填。
    """
    agent_cfg = CFG["agents"]["dsh"]
    workdir = validate_workdir(task, agent_cfg)
    prompt = build_prompt(task)
    prompt += ("\n执行前先读工作目录内的 handoff-memory 与 lessons/decisions"
               "（如存在），把相关经验用上；结论要带证据。")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError(f"提示词超过上限 {MAX_PROMPT_CHARS} 字符，请拆小任务")
    cmd = list(agent_cfg.get("command", ["dsh", "--profile", "headless"]))
    if agent_cfg.get("permission_mode"):
        cmd += ["--permission-mode", agent_cfg["permission_mode"]]
    if agent_cfg.get("approval_policy"):
        cmd += ["--approval-policy", agent_cfg["approval_policy"]]
    cmd += list(agent_cfg.get("extra_args", []))
    cmd.append(prompt)
    proc = run_cli(resolve_command(cmd), workdir,
                   int(task.get("timeout_secs", 900)))
    evidence = (proc.stderr or "")[-4000:]
    if proc.returncode != 0:
        raise RuntimeError(f"dsh 退出码 {proc.returncode}: {evidence[-1000:]}")
    if not proc.stdout.strip():
        raise RuntimeError(f"dsh 无输出（退出码 0）: {evidence[-1000:]}")
    return {"result": proc.stdout.strip(), "evidence": evidence}


def run_codex(task):
    agent_cfg = CFG["agents"]["codex"]
    workdir = validate_workdir(task, agent_cfg)
    cmd = list(agent_cfg["command"]) + [build_prompt(task)]
    proc = run_cli(resolve_command(cmd), workdir,
                   int(task.get("timeout_secs", 900)))
    evidence = (proc.stderr or "")[-4000:]
    if proc.returncode != 0:
        raise RuntimeError(f"codex 退出码 {proc.returncode}: {evidence[-1000:]}")
    return {"result": proc.stdout.strip(), "evidence": evidence}


def run_workbuddy(task):
    """WorkBuddy 官方 CLI：codebuddy -p，prompt 经 stdin 传入。"""
    agent_cfg = CFG["agents"]["workbuddy"]
    workdir = validate_workdir(task, agent_cfg)
    cmd = list(agent_cfg.get("command", ["codebuddy", "-p"]))
    model = task.get("model") or agent_cfg.get("model")
    if model:
        cmd += ["--model", str(model)]
    if agent_cfg.get("skip_permissions"):
        cmd.append("--dangerously-skip-permissions")
    proc = subprocess.run(resolve_command(cmd), cwd=workdir or None,
                          input=build_prompt(task), capture_output=True,
                          text=True, encoding="utf-8", errors="replace",
                          timeout=int(task.get("timeout_secs", 900)))
    evidence = (proc.stderr or "")[-4000:]
    if proc.returncode != 0:
        raise RuntimeError(f"codebuddy 退出码 {proc.returncode}: "
                           f"{(proc.stdout or '')[-500:]} {evidence[-1000:]}")
    if not proc.stdout.strip():
        raise RuntimeError(f"codebuddy 无输出（退出码 0）: {evidence[-1000:]}")
    return {"result": proc.stdout.strip(), "evidence": evidence}


class McpStdio:
    """最小 MCP stdio 客户端（JSON-RPC 逐行）。"""
    def __init__(self, argv, timeout):
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True,
                                     encoding="utf-8", errors="replace")
        self.timeout = timeout
        self._id = 0
        self.call("initialize", {"protocolVersion": "2024-11-05",
                                 "capabilities": {},
                                 "clientInfo": {"name": "agent-bridge",
                                                "version": "1.0"}})
        self.notify("notifications/initialized", {})

    def _send(self, obj):
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def notify(self, method, params):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def call(self, method, params):
        self._id += 1
        rid = self._id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method,
                    "params": params})
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            line = self.proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(f"MCP 错误: {msg['error']}")
                return msg.get("result", {})
        raise RuntimeError("MCP 调用超时或服务退出")

    def tool(self, name, args):
        result = self.call("tools/call", {"name": name, "arguments": args})
        texts = [c.get("text", "") for c in result.get("content", [])
                 if c.get("type") == "text"]
        text = "\n".join(texts)
        if result.get("isError"):
            raise RuntimeError(f"豆包工具 {name} 报错: {text[:1000]}")
        try:
            return json.loads(text)
        except ValueError:
            return {"text": text}

    def close(self):
        try:
            self.proc.terminate()
        except Exception:
            pass


def doubao_defaults():
    """读盘取 agents.doubao 的默认模型设置，改 config.json 后无需重启立即生效。"""
    try:
        fresh = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return fresh.get("agents", {}).get("doubao", {}) or {}
    except Exception:
        return {}


def run_doubao(task):
    """豆包工作：经 doubao-mcp 派发到桌面客户端工作模式并等待结果。"""
    agent_cfg = {**CFG["agents"]["doubao"], **doubao_defaults()}
    workdir = validate_workdir(task, agent_cfg) or str(BASE)
    timeout = int(task.get("timeout_secs", 900))
    server = agent_cfg.get("mcp_server") or str(BASE / "doubao-mcp" / "server.mjs")
    mcp = McpStdio(resolve_command(["node", server]), timeout + 120)
    try:
        # Never auto-connect: connect restarts the Doubao client and closes the
        # user's window, which needs explicit user consent. If CDP is not
        # reachable, spawn itself reports not-connected honestly.
        try:
            mcp.tool("status", {})
        except Exception:
            pass
        spawn_args = {"task": build_prompt(task), "cwd": workdir,
                      "owner": "agent-bridge", "async": True}
        # 请求里显式带 model/thinking 时优先用请求的，否则用 config.json 的默认值。
        model = task.get("model") or agent_cfg.get("model")
        thinking = task.get("thinking") or agent_cfg.get("thinking")
        if model:
            spawn_args["model"] = str(model)
        if thinking:
            spawn_args["thinking"] = str(thinking)
        spawned = mcp.tool("spawn", spawn_args)
        agent_id = spawned.get("agentId") or spawned.get("agent_id")
        if not agent_id:
            raise RuntimeError(f"豆包 spawn 未返回 agentId: {str(spawned)[:500]}")
        deadline = time.time() + timeout
        last = spawned
        while time.time() < deadline:
            last = mcp.tool("wait_for_agent",
                            {"agentId": agent_id, "owner": "agent-bridge", "waitMs": 50000})
            status = str(last.get("status", "")).lower()
            if status in ("done", "completed", "finished", "idle"):
                text = last.get("text") or last.get("result") or ""
                if text:
                    return {"result": str(text).strip(),
                            "evidence": json.dumps(
                                {k: last.get(k) for k in
                                 ("agentId", "turnId", "status", "model",
                                  "modelSelection", "requestedModel",
                                  "requestedThinking")},
                                ensure_ascii=False)}
            if status in ("failed", "error"):
                raise RuntimeError(f"豆包任务失败: {str(last)[:1000]}")
            if status == "needs_input":
                raise RuntimeError(
                    f"豆包反问需人工回答: {last.get('lastQuestion')}")
        raise RuntimeError(f"豆包任务超过 {timeout} 秒未完成，最后状态: "
                           f"{str(last)[:500]}")
    finally:
        mcp.close()


ADAPTERS = {"echo": run_echo, "antigravity": run_antigravity,
            "dsh": run_dsh, "doubao": run_doubao,
            "workbuddy": run_workbuddy, "codex": run_codex}
SEMAPHORES = {aid: threading.Semaphore(a.get("concurrency", 1))
              for aid, a in CFG["agents"].items()}


def execute(task):
    task["status"] = "running"
    task["started_at"] = now()
    sem = SEMAPHORES.get(task["agent_id"])
    if sem:
        sem.acquire()
    try:
        out = ADAPTERS[task["agent_id"]](task)
        task.update(status="done", result=out["result"], evidence=out.get("evidence", ""))
    except subprocess.TimeoutExpired:
        task.update(status="timeout", error=f"超过 {task.get('timeout_secs', 900)} 秒未完成")
    except Exception as e:  # noqa: BLE001 - 桥接层需把任何失败如实回传
        task.update(status="failed", error=str(e))
    finally:
        if sem:
            sem.release()
        task["finished_at"] = now()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # Avoid logging arbitrary request lines or query strings.
        pass

    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        print(json.dumps({"time": now(), "client": getattr(self, "client_id", None),
                          "method": self.command, "status": code,
                          "task_id": obj.get("task_id")}), flush=True)
        self.send_response(code)
        self.send_header("Cache-Control", "no-store")
        if code == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        headers = self.headers.get_all("Authorization", [])
        if len(headers) != 1 or not headers[0].startswith("Bearer "):
            return False
        token = headers[0][7:]
        if not token or not token.isascii():
            return False
        if CLIENTS is None:
            if not secrets.compare_digest(token.encode(), CFG["token"].encode()):
                return False
            self.client_id, self.allowed = "legacy", CFG["agents"]
            return True
        digest = hashlib.sha256(token.encode()).hexdigest()
        for expected, (name, allowed, expiry) in CLIENTS.items():
            if secrets.compare_digest(digest, expected) and time.time() < expiry:
                self.client_id, self.allowed = name, allowed
                return True
        return False

    def do_GET(self):
        if self.path == "/health":
            return self.send_json(200, {"ok": True, "time": now()})
        if not self.authorized():
            return self.send_json(401, {"error": "unauthorized"})
        if self.path == "/agents":
            agents = [{"id": aid, "name": a["name"], "skills": a["skills"],
                       "concurrency": a.get("concurrency", 1),
                       "status": "online" if a.get("enabled") else "offline"}
                      for aid, a in CFG["agents"].items() if aid in self.allowed]
            return self.send_json(200, {"agents": agents})
        if self.path.startswith("/tasks/"):
            tid = self.path.split("/", 2)[2]
            with LOCK:
                task = TASKS.get(tid)
            if not task or task['owner'] != self.client_id:
                return self.send_json(404, {"error": "task not found"})
            return self.send_json(200, {k: task.get(k) for k in
                ("task_id", "agent_id", "status", "result", "evidence", "error",
                 "model", "thinking", "started_at", "finished_at")})
        return self.send_json(404, {"error": "not found"})

    def do_POST(self):
        if not self.authorized():
            return self.send_json(401, {"error": "unauthorized"})
        if self.path != "/tasks":
            return self.send_json(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length", 0))
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return self.send_json(400, {"error": "invalid json"})
        if not isinstance(payload, dict) or not isinstance(payload.get("agent_id"), str):
            return self.send_json(400, {"error": "invalid task"})
        agent_id = payload["agent_id"]
        if CLIENTS is not None and agent_id not in self.allowed:
            return self.send_json(403, {"error": "forbidden"})
        if agent_id not in ADAPTERS or \
                not CFG["agents"].get(agent_id, {}).get("enabled"):
            return self.send_json(400, {"error": f"agent 不可用: {agent_id}"})
        if not payload.get("instruction"):
            return self.send_json(400, {"error": "instruction 不能为空"})
        tid = payload.get("task_id") or uuid.uuid4().hex
        if not isinstance(tid, str) or len(tid) > 128 or not tid.isprintable():
            return self.send_json(400, {"error": "invalid task_id"})
        task = {
            "owner": self.client_id,
            "task_id": tid,
            "agent_id": agent_id,
            "role": payload.get("role", ""),
            "instruction": payload["instruction"],
            "context": payload.get("context", ""),
            "workdir": payload.get("workdir"),
            "model": payload.get("model"),
            "thinking": payload.get("thinking"),
            "timeout_secs": int(payload.get("timeout_secs", 900)),
            "status": "queued", "result": None, "evidence": None, "error": None,
            "started_at": None, "finished_at": None,
        }
        with LOCK:
            if tid in TASKS:
                return self.send_json(409, {"error": "duplicate task_id"})
            TASKS[tid] = task
        threading.Thread(target=execute, args=(task,), daemon=True).start()
        return self.send_json(202, {"task_id": task["task_id"], "status": "queued"})


class BridgeHTTPServer(ThreadingHTTPServer):
    # Windows 上 allow_reuse_address(SO_REUSEADDR) 允许多个进程同时绑定同一端口：
    # 旧实例不会退出，还会继续用旧代码/旧配置接走部分请求（表现为时好时坏）。
    # 所以 Windows 必须关掉端口复用，让重复启动直接失败，保证全局只有一个桥接实例。
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


if __name__ == "__main__":
    host, port = CFG.get("host", "127.0.0.1"), int(CFG.get("port", 8765))
    enabled = [a for a, c in CFG["agents"].items() if c.get("enabled")]
    try:
        server = BridgeHTTPServer((host, port), Handler)
    except OSError as e:
        raise SystemExit(f"[bridge] 无法监听 {host}:{port}（可能已有实例在运行）: {e}")
    print(f"[bridge] 监听 http://{host}:{port}（启用 Agent: {', '.join(enabled)}）", flush=True)
    server.serve_forever()
