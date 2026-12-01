# 微信协作台

FastAPI 在同一端口提供仿微信网页和 API。在仓库根目录启动服务，然后打开[微信协作台](http://127.0.0.1:8000/)。

```sh
uv run --locked python -m src.server
```

网页从 `/api/sessions` 加载会话，从 `/api/messages` 加载选中会话的聊天记录。它通过 `/api/poll` 等待变化，单次最多等待 25 秒。新消息到达时，列表和聊天记录自动更新。

点击发送会立即显示本地气泡。`/api/send` 受理后，网页按 `cid` 把气泡和待发工单合并。当前阶段的 `queued` 表示已进入待发队列。

| 操作 | `/api/handoff` 的 `mode` | 会话状态 |
| --- | --- | --- |
| 发1 | `send1` | AI 跟进，需要发首句 |
| 不发1 | `no_send1` | AI 跟进，等待对方来信 |
| 切回人工 | `manual` | 结束 AI 跟进，由我接手 |

后端处于 Mock 模式时，可以在网页选中「文件传输助手」，从终端注入一条来信，直接观察新气泡。

```sh
curl -X POST http://127.0.0.1:8000/api/mock/message
```

PWA 缓存页面、脚本和图标等静态资源。读取会话、收发消息和操作转交都需要连接本机服务。

前端内置的头像素材来自 [Pexels](https://www.pexels.com/license/)。
