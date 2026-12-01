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

在 Mac 上进入项目根目录，执行 `uv run --locked python -m src.server`，然后打开[微信协作台](http://127.0.0.1:8000/)。同一个 FastAPI 进程提供网页和 API，所有客户端共享一个版本号。接口参数和响应格式可查看[本机接口文档](http://127.0.0.1:8000/docs)。

启动时会检查项目根目录的 `keys.json`。缺少文件就载入中文演示会话，模拟来信、工单和转交状态会在重启时重置。有密钥文件则使用 Reader 读取微信快照，按账号把工单和转交状态保存在本机的 `tickets/` 下。`GET /api/sessions` 响应中的 `mode` 会显示 `mock` 或 `live`。

| 接口 | 用法 |
| --- | --- |
| `GET /api/sessions` | 返回最近会话、版本号及每个会话的 `ai_following` 和 `handoff_mode`。取 `username` 作为后续请求的 `talker`。 |
| `GET /api/messages?talker=filehelper` | 返回最近消息，从旧到新排列。两个列表接口均支持 `limit`（1–200），会话默认 50 条，消息默认 30 条。 |
| `GET /api/poll?since=版本号` | 版本已变就立即返回 `changed=true`。版本相同就等到有变化，空等 25 秒会返回原版本及 `changed=false`。 |
| `POST /api/send` | JSON 传 `talker`、`content` 和客户端生成的 `cid`。网页先显示本地气泡，再按 `cid` 合并工单回执和消息列表。重试沿用原 `cid`。用同一 `cid` 更改收件人或正文会返回 409。 |
| `POST /api/handoff` | JSON 传 `talker` 和 `mode`。「发1」用 `send1`，「不发1」用 `no_send1`，两者均开启 AI 跟进，分别表示需要发首句和等待对方来信。「切回人工」用 `manual` 结束跟进，返回 `ai_following=false` 和 `handoff_mode=null`。 |
| `POST /api/mock/message` | Mock 模式下，空请求会给文件传输助手加一条模拟来信。也可以用 JSON 指定已有演示会话的 `talker` 和 `content`。 |

这一阶段，`queued` 表示工单已受理。实际代发和 AI 首句分别留给后续 RPA 和 Agent 处理。

### 亲手试一次长轮询

在 Mock 模式下，打开网页并选中「文件传输助手」，在终端执行下面的命令。聊天区会自动出现刚注入的消息，会话列表也会同步更新。

```sh
curl -sS -X POST http://127.0.0.1:8000/api/mock/message
```

网页用会话快照的版本发起长轮询。服务端在读取快照前记下版本，消息在读取期间到达也能唤醒后续轮询。收到变更后网页重新读取会话列表和当前聊天记录，空等 25 秒则续开下一轮。

运行全套测试可执行 `uv run --locked python -m unittest discover -s tests -v`。真实读取与文件通知的测试使用临时生成的加密库。
