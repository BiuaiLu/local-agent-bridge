# Local Agent Bridge（本地 Agent 桥接服务）

[English](README.md)

把任务从任何地方派给你**自己电脑上**运行的 AI Agent——不用云端 API 密钥，不用为已经订阅的 Agent 再付一遍按量费用。

这是一个零依赖的 Python 服务（3.10+，只用标准库），把本地的编程/办公 Agent 统一成一个小型 HTTP 接口。远程调度端（云端应用、聊天机器人、手机）经 Tailscale 这类私有隧道发任务，桥接在本地调起对应的 Agent CLI，等它跑完，把结果和证据（退出状态、stderr 尾部、实际使用的模型）一起回传。

## 为什么做这个

- **用已经付费的订阅。** Antigravity、Codex、WorkBuddy、豆包桌面版、DSH 都在本机用自己的登录态运行，桥接直接复用，不另买 API。
- **一个接口管多个 Agent。** `POST /tasks` 带 `agent_id`，`GET /tasks/{id}` 查结果。每个 Agent 有自己的并发上限，慢的 GUI Agent 不堵快的 CLI Agent。
- **安全默认。** 默认只监听 `127.0.0.1`；除 `/health` 外都要 Bearer Token（首次启动自动生成）；Agent 工作目录限白名单；跳过权限审批的开关默认关，要用自己打开。
- **结果不造假。** 失败、超时、被软拒绝的动作都原样带证据回传，绝不假装成功。

## 支持的 Agent

| agent_id | Agent | 运行方式 |
|---|---|---|
| `echo` | 内置自测 | 原样回显，不调外部 |
| `antigravity` | Antigravity CLI（`agy`） | `agy -p … --output-format json --sandbox` |
| `dsh` | DSH（DeepSeek Harness） | `dsh --profile headless …` |
| `doubao` | 豆包工作桌面版 | 经外部 `doubao-mcp` MCP 服务（CDP 操控），支持选模型/思考档位并回读验证；默认关闭，把 `mcp_server` 指向你自己的 [musdrop/doubao-mcp](https://github.com/musdrop/doubao-mcp)（MIT，作者 Mussy Hu） |
| `workbuddy` | WorkBuddy（`codebuddy` CLI） | `codebuddy -p`，提示词走 stdin，可选 `--model` |
| `codex` | Codex CLI | `codex exec --sandbox workspace-write` |

只用得上的开着，其余在 `config.json` 里把 `enabled` 改成 `false`。

## 快速开始

```bash
python bridge.py
# 首次启动自动生成 config.json（含随机 Token），不要外泄、不要提交到 Git
```

```bash
curl http://127.0.0.1:8765/health
curl -H "Authorization: Bearer <config.json 里的 token>" http://127.0.0.1:8765/agents
curl -X POST http://127.0.0.1:8765/tasks \
     -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
     -d '{"agent_id":"echo","instruction":"hello bridge"}'
curl -H "Authorization: Bearer <token>" http://127.0.0.1:8765/tasks/<task_id>
```

要从别的设备访问，把两端放进私有网络（如 Tailscale），再把 `config.json` 的 `host` 改成隧道网卡 IP。**不要把桥接暴露到公网**——Token 是唯一的门，而任务能在你的电脑上跑代码。

## 配置

见 [`config.example.json`](config.example.json)。要点：`workdir_whitelist` 是 Agent 能工作的目录（默认只有桥接所在目录，把你的项目目录加进去）；`skip_permissions` 默认关，打开意味着 Agent 不经审批直接行动，先想清楚。单任务字段：`instruction` 必填，另有 `context`、`workdir`、`timeout_secs`，豆包/WorkBuddy 还可传 `model`（豆包另有 `thinking`）。提示词上限 24000 字符（Windows 命令行长度限制），长背景写成文件让任务引用路径。

## 测试

```bash
python tests/test_bridge.py
```

在临时端口启动桥接，验证健康检查、未授权拒绝、echo 往返和白名单拦截，不需要装任何 Agent CLI。

## 状态

维护者每天用它从云端调度端给一台 Windows 电脑上的五个本地 Agent 派活。豆包适配器会跟进客户端界面变化（模式文案、模型选择器），发送前回读界面确认实际选中的模型。

## 协议

MIT，见 [LICENSE](LICENSE)。

## 独立客户端令牌（可选）

旧配置保持单令牌模式。切换前先停服务，每个客户端在可信终端单独执行一次：

```sh
python -c "import secrets,hashlib,time; t=secrets.token_urlsafe(32); print('Bearer secret:',t); print('sha256:',hashlib.sha256(t.encode()).hexdigest()); print('expires_at:',int(time.time())+2592000)"
```

把第一项保存在调用端的凭证管理器，用原令牌发送 Bearer 请求。后两项为摘要和 30 天后的 Unix 秒数。将以下字段合并到 config.json 顶层，替换两个示例值，清空旧 token 后重启：

```json
{
  "token": "",
  "clients": {
    "scheduler": {"sha256": "替换为64位小写摘要", "agents": ["echo"], "expires_at": 1900000000}
  }
}
```

存在 clients 时旧令牌失效，空对象会阻止启动。每个名称用独立随机令牌，按需添加允许的 Agent ID。每次请求都检查期限。轮换时更换摘要与期限，撤销时移除对应条目并重启。撤销最后一个客户端时停服。重启会清空内存任务，请先等任务完成。

仅可查询自己提交的任务。任务 ID 在进程内全局唯一，重复提交返回 409，建议由服务端生成。健康检查只返回状态和时间。标准输出记录时间、客户端名、方法、状态码和任务 ID，请勿将秘密放进名称或 ID。限制本机配置文件访问，仍需私有网络。授权某个 Agent 即允许调用其本地能力，业务审批和操作系统隔离仍需单独实施。
