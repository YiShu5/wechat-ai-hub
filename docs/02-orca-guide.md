# 小白上手 Orca 开发指南（结合本项目）

## 一、用一句话懂 Orca 是什么

如果把写代码比作**开一家软件作坊**：
* 传统 IDE（如 VS Code）：你一个人坐在工位上，一次只能干一件事。
* **Orca**：它是一个**AI 编程指挥中心（Agent IDE）**——你可以把一个项目拆成几条线，**同时开几个互不干扰的“独立工作间（Worktree）”**，每个工作间里放一个 AI 程序员（Claude Code / Codex 等）帮你同时写代码、跑终端、甚至用内置浏览器测试网页，最后把成果合并回主分支。

---

## 二、小白必须懂的 5 个核心概念

| 概念 | 大白话解释 | 在本项目里怎么用 |
| :--- | :--- | :--- |
| **Repo（仓库）** | 你的项目总目录（必须是一个 Git 仓库）。 | 就是现在建好的 `wechat-ai-hub`。 |
| **Worktree（工作树）** | **Orca 最核心的功能！** 它利用 Git 把同一个项目同时检出到多个独立文件夹，每个文件夹切一个独立分支。改 A 不会弄乱 B。 | 比如建 `feat-reader` 写读库，同时建 `feat-web-ui` 写仿微信前端，两边完全隔离。 |
| **Agent（AI 员工）** | 跑在某个 Worktree 里的 AI 编码助手（如 Claude / Codex）。 | 你可以给 `feat-reader` 派一个 Agent 写 Python，给 `feat-web-ui` 派另一个 Agent 写前端。 |
| **Terminal（终端）** | 每个 Worktree 自带的命令行窗口，用来跑服务、看日志、测脚本。 | 在 `feat-reader` 的终端里跑测试脚本看能不能读出微信记录。 |
| **Embedded Browser（内置浏览器）** | Orca 自带的浏览器面板，AI 可以自己打开 `localhost` 截图、点击、验收页面。 | 写完仿微信 PWA 前端后，直接让 Agent 打开预览并调样式。 |

---

## 三、在 Orca 里开发本项目的标准操作流

### 第 1 步：把项目导入 Orca
1. 打开桌面上的 **Orca** 应用。
2. 点击添加本地仓库（Add Repo / Open Folder），选择本目录：
   `/Users/yishu/.gemini/antigravity/scratch/wechat-ai-hub`

### 第 2 步：为每个阶段建一个 Worktree（别直接在 main 上乱改）
* 想做读层：在 Orca 侧边栏点新建 Worktree，起名 `feat-reader`。
* 在这个 Worktree 里开一个 Agent 对话，直接把 `docs/01-architecture.md` 甩给它，让它先实现 `src/reader/`。
* 写完测通后，在 Orca 里看 Diff（代码改动对比），确认没问题再合并（Merge）回 `main` 分支。

### 第 3 步：进阶玩法 —— 多线并行（Orchestration）
当你熟悉了单个 Worktree 后，就可以体验 Orca 最爽的功能：
* `feat-reader` 的 Agent 在写 Python 读库的同时，
* 再开一个 `feat-web-ui` 的 Worktree，让另一个 Agent 同时把仿微信的手机 PWA 界面画出来（先用假数据 Mock）。
* 两边都跑通后合到一起联调，效率直接翻倍。

---

## 四、小白避坑 3 条铁律

1. **先提交再开分支**：Orca 的 Worktree 依赖 Git，主分支必须至少有 1 次 commit（本项目已帮你初始化好）。
2. **敏感文件绝不进 Git**：微信密钥、数据库副本、截图只放本地临时目录，确保被 `.gitignore` 拦住。
3. **一次只给 Agent 一个清晰小目标**：不要一上来就说“帮我把整个微信 AI 管理系统全写完”，而是按 Milestone 拆小（例如：“先写一个脚本，用 APFS clonefile 拷贝 session.db 并打印出最近 10 个会话”）。
