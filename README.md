# WeChat AI Hub（微信聚合 + AI 协作工作台）

用一台常开 Mac 作为私有网关，通过**「只读本地加密库快照 + 拟人 RPA 代发 + 一键转交 AI 托管」**，在手机 PWA 和电脑网页端聚合管理微信对话。

> ⚠️ **安全与合规铁律**
> 1. **绝不直开原库**：所有读取必须先经 APFS `clonefile` 零拷贝到临时目录，绝不碰原库 `-shm`。
> 2. **绝不盲发/重发**：先在「文件传输助手」或测试号验证；发前 OCR 精确核对标题，发后回库核实。
> 3. **密钥与数据绝不入库**：`keys.json`、`*.db` 已加入 `.gitignore`。

## 项目结构

```text
wechat-ai-hub/
├── docs/
│   ├── 01-architecture.md   # 核心技术原理解析（边做边学）
│   └── 02-orca-guide.md     # 小白上手 Orca 开发指南
├── src/
│   ├── reader/              # 第 1 阶段：只读快照引擎 (clonefile + SQLCipher4 + zstd)
│   ├── server/              # 第 2 阶段：本地服务端 (FastAPI + 长轮询 + Web Push)
│   ├── rpa/                 # 第 3 阶段：安全代发引擎 (Vision OCR + 命中测试 + 回库核实)
│   └── agent/               # 第 4 阶段：AI 一键转交 + 发送闸 + 结构化交班汇报
└── web/                     # 仿微信响应式 PWA 前端 (Agent | 微信 双 Tab)
```

## 推荐开发节奏（配合 Orca 并行推进）

1. **Milestone 1（底座）**：跑通 `src/reader/` —— 安全读出会话列表与最近消息（0 封号风险）。
2. **Milestone 2（外壳）**：跑通 `src/server/` + `web/` —— 手机/电脑网页实时看消息（配合 Tailscale 外网访问）。
3. **Milestone 3（代发）**：跑通 `src/rpa/` —— 测试会话里验证“三道核对 + 回库核实”。
4. **Milestone 4（AI 灵魂）**：跑通 `src/agent/` —— 一键转交、发送闸、交班战报。

## 启动本地服务

在 Mac 上进入项目根目录，执行 `uv run --locked python -m src.server`。服务以单进程监听 `127.0.0.1:8000`，所有网页共享同一个版本号。启动后可以在 [本机接口文档](http://127.0.0.1:8000/docs) 直接试请求。

启动时会检查项目根目录的 `keys.json`。缺少文件就载入中文演示会话，模拟来信、工单和转交状态会在重启时重置。有密钥文件则使用 Reader 读取微信快照，按账号把工单和转交状态保存在本机的 `tickets/` 下。`GET /api/sessions` 响应中的 `mode` 会显示 `mock` 或 `live`。

| 接口 | 用法 |
| --- | --- |
| `GET /api/sessions` | 返回最近会话、版本号及每个会话的 `ai_following` 和 `handoff_mode`。取 `username` 作为后续请求的 `talker`。 |
| `GET /api/messages?talker=filehelper` | 返回最近消息，从旧到新排列。两个列表接口均支持 `limit`（1–200），会话默认 50 条，消息默认 30 条。 |
| `GET /api/poll?since=版本号` | 版本已变就立即返回 `changed=true`。版本相同就等到有变化，空等 25 秒会返回原版本及 `changed=false`。 |
| `POST /api/send` | JSON 传 `talker`、`content` 和客户端生成的 `cid`。返回的工单和消息列表里的待发记录共用这个 `cid`，前端可用它合并本地气泡。重试沿用原 `cid`；若改了收件人或正文，接口返回 409。 |
| `POST /api/handoff` | JSON 传 `talker` 和 `mode`。`send1` 表示交给 AI 后需要发首句，`no_send1` 表示等待对方来信。两者都会标记 AI 跟进中。 |
| `POST /api/mock/message` | Mock 模式下，空请求会给文件传输助手加一条模拟来信。也可以用 JSON 指定已有演示会话的 `talker` 和 `content`。 |

这一阶段，`queued` 表示工单已受理。实际代发和 AI 首句分别留给后续 RPA 和 Agent 处理。

### 亲手试一次长轮询

保持服务运行，在另一个终端执行下面两行。第二行会挂起，等待有变化。

```sh
version=$(curl -fsS http://127.0.0.1:8000/api/sessions | uv run python -c 'import json, sys; print(json.load(sys.stdin)["version"])')
curl -sS "http://127.0.0.1:8000/api/poll?since=$version"
```

在 25 秒内，从第三个终端触发一条演示来信。等待中的终端会收到新版本；再取消息列表就能看到刚才的正文。

```sh
curl -sS -X POST http://127.0.0.1:8000/api/mock/message
curl -sS 'http://127.0.0.1:8000/api/messages?talker=filehelper&limit=1'
```

网页接入时，先读列表，再用**该次读取返回的版本**发起长轮询。有变化就重新读列表，无变化就继续等。服务端在读取快照前记下版本，因此读到一半时到达的来信也能在下一轮被发现。

运行全套测试可执行 `uv run --locked python -m unittest discover -s tests -v`。真实读取与文件通知的测试使用临时生成的加密库。
