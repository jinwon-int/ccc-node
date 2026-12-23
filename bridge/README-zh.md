# Claude Telegram Bot Bridge

[English](README.md)

> **翻译滞后提示 / Translation needs follow-up** — 本文档落后于英文版
> [README.md](README.md)（缺少 Linux systemd 安装、`/effort`·`/restart` 命令、
> Codex/Piri/Crush 前置条件以及约 30 个环境变量条目）。以英文版为准；
> 参见 `docs/bridge-upstream-i18n-policy.md`。

把你的 Telegram 变成远程 Claude Code 终端。随时随地与 Claude 对话、运行技能、编辑代码、搜索文件。

## 解决什么问题？

Claude Code 很强大，但它绑定在你的终端里。当你离开电脑 — 通勤、开会、或者只是躺在沙发上 — 你就失去了访问能力。没法快速看看构建结果、让 Claude 修个 bug、或者跑一个技能命令，得等回到桌前才行。

[OpenClaw](https://github.com/anthropics/openclaw) 这样的方案确实存在，但代价不小：需要部署和维护一整套 Web 服务栈，通过 Web 界面暴露开发环境有安全隐患，而且仅仅为了临时的移动办公需求去搭建一套重量级基础设施，实在是杀鸡用牛刀。

这个 Bot 走了一条不同的路 — **轻量、零基础设施、默认安全**。它把 Claude Code SDK 接入 Telegram Bot（一个你手机上已经有的应用），让你拥有一个持久化的、永远在线的 Claude Code 会话。不需要 Web 服务器、不需要暴露端口、不需要额外的认证层。为一个项目目录启动一次，它就作为守护进程在后台运行 — 崩溃自动重启、Mac 重启后自动启动、依赖自动管理。Telegram 本身负责认证、加密和推送通知。

## 功能特性

### 截图预览

| | | |
|:---:|:---:|:---:|
| ![流式响应](docs/screenshots/b922c1374d20c13f941d64955789d379.jpg) | ![语音消息](docs/screenshots/1cd0c60ba52f0ef2081a8ebc69a486c5.jpg) | ![代码修改](docs/screenshots/code-editing.jpg) |

**核心能力**
- 在 Telegram 中直接与 Claude 对话，由 Claude Code SDK 驱动
- 远程调用任何 Claude Code 技能 (`/skill <name>`) 或斜杠命令 (`/command <cmd>`)
- 通过 `/model` 在 Sonnet、Opus、Haiku 之间随时切换
- 使用 `/resume` 恢复历史对话，浏览会话记录
- 使用 `/history` 查看最近对话历史 — 显示当前会话最近 5 条消息
- 使用 `/revert` 回退到任意历史消息 — 支持 5 种模式：完整恢复（代码+对话）、仅对话、仅代码、从此处总结、取消

**智能交互**
- 渐进式流式响应：AI 回复实时更新，边思考边显示，而非等待完成后才展示
- Claude 输出的编号选项自动转为 Telegram 内联按钮 — 点击即选
- 响应中的文件路径（图片、PDF 等）自动作为照片或文档发送
- 原生语音消息支持：自动下载、格式识别/转码（OGG/AMR → MP3）、Whisper 转写后继续交给 Claude 处理
- 每用户独立的 SDK 长连接 — 低延迟，支持并发消息（每用户最多 3 条）
- 优先级 `/stop` 命令：立即取消正在运行的任务和语音转写，即使消息队列已满
- 优先级 `/revert` 命令：绕过消息队列限制，取消活动操作，将对话状态恢复到任意历史点

**安全**
- 项目目录内的文件访问自动放行
- 访问项目外文件时触发 Telegram 内联按钮确认
- 通过 `ALLOWED_USER_IDS` 设置用户白名单
- 超过 20 分钟的过期消息自动丢弃

**运维**
- 守护进程模式，崩溃自动重启（60 秒内连续崩溃 5 次则停止）
- 一条命令安装 macOS launchd 开机自启（`--install`），并保留 `PATH`/`HOME`
- 启动时自动检测更新 — 有新版本时提示
- 一条命令升级（`--upgrade`）— 拉取最新代码并重装依赖
- 基于 MD5 的依赖缓存 — `requirements.txt` 未变则跳过安装
- 自动创建 venv、14 天日志自动清理、崩溃日志含退出码
- 轮询使用独立 HTTP 客户端，并继承代理与 HTTP/1.1 配置，网络切换后恢复更稳定

## 前置条件

- **Python 3.11+**
- **Claude CLI** — 已安装并在 `$PATH` 中，或通过 `CLAUDE_CLI_PATH` 指定
- **Telegram Bot Token** — 从 [@BotFather](https://t.me/BotFather) 获取
- **ffmpeg** — 语音格式转换必需
- **OpenAI API Key** — Whisper 转写必需（`OPENAI_API_KEY`）

## 平台支持

- **macOS** — 完整支持，包含 `--install` / `--uninstall`
- **WSL（Ubuntu/Debian 风格 Linux 用户态）** — 支持前台运行、`--daemon`、`--status`、`--stop`
- **原生 Windows（PowerShell / CMD）** — 不支持

## 快速开始

```bash
git clone https://github.com/jinwon-int/ccc-node
cd ccc-node/bridge
./setup.sh
```

设置完成后启动 Bot：

```bash
./start.sh --path /path/to/your/project
```

已安装运行时的身份来自 canonical ccc-node checkout，而不是历史 bridge
changelog 或 upstream release。使用 `./start.sh --version` 查看，使用
`./start.sh --upgrade` 调用经过审查的 `scripts/ccc-self-update.sh` 路径。详见
[版本与来源](../docs/version-and-provenance.md)。

### 常用命令

```bash
./start.sh --path /path/to/project              # 启动（前台）
./start.sh --path /path/to/project -d           # 启动（后台守护进程）
./start.sh --path /path/to/project --debug      # 调试模式
./start.sh --path /path/to/project --status     # 查看状态
./start.sh --path /path/to/project --stop       # 停止
./start.sh --path /path/to/project --upgrade    # 更新到最新版本
./start.sh --path /path/to/project --install    # 仅 macOS：安装开机自启服务
./start.sh --path /path/to/project --uninstall  # 仅 macOS：移除开机自启服务
```

## 使用场景

### 手机上修 Bug

你不在电脑旁，队友报了个 bug。打开 Telegram：

```
你：     登录页在邮箱包含加号时崩溃了
Claude:  找到问题了，在 src/auth/validator.ts:42 — 正则没有转义 + 字符。
         已修复，测试通过。
```

### 远程运行技能

```
你：     /skill commit
Claude:  已创建提交: fix(auth): escape special characters in email validation
```

### 发送语音消息

```
你：     [发送 Telegram 语音消息]
Bot:     🎤 Voice: summarize yesterday's git diff
Claude:  下面是昨天代码变更的摘要...
```

### 恢复昨天的工作

```
你：     /resume
Bot:     1. 重构 auth 模块 — 2 小时前
         2. 添加暗色模式 — 昨天
         3. API 限流 — 3 天前

你：     1
Bot:     已切换到会话: 重构 auth 模块

你：     我们上次做到哪了？
Claude:  我们已经把 JWT 逻辑抽离到了独立的 service。
         还剩下：更新 middleware 使用新 service...
```

### 查看最近对话历史

```
你：     /history
Bot:     📜 Recent History (last 5 messages)

         🧑 User [2026-03-05 14:23:15]
         修复登录 bug

         🤖 Assistant [2026-03-05 14:23:18]
         找到问题了，在 src/auth/validator.ts:42...

         🧑 User [2026-03-05 14:25:30]
         给这个加个测试

         🤖 Assistant [2026-03-05 14:25:35]
         已在 tests/auth.test.ts 添加测试...
```

### 回退到历史对话状态

```
你：     /revert
Bot:     🔄 选择要回退到的消息：
         [显示最近 50 条消息的分页列表，带内联按钮]

你：     [点击某条消息]
Bot:     选择回退模式：
         1️⃣ 恢复代码和对话
         2️⃣ 仅恢复对话
         3️⃣ 仅恢复代码
         4️⃣ 从此处总结
         5️⃣ 取消

你：     [点击"恢复代码和对话"]
Bot:     ✅ 已回退到消息 #42。对话和代码状态已恢复。
```

### 对话中切换模型

```
你：     /model haiku
Bot:     已切换到 Claude Haiku

你：     总结 src/api/ 最近 3 次提交的变更
Claude:  ...
```

### 让 Bot 7x24 运行

```bash
# 安装为 macOS 开机自启服务 — 重启后自动恢复
./start.sh --path ~/my-project --install

# 生成的 launchd plist 会保留 PATH 和 HOME
# 开机启动时也能正确找到 Claude CLI 和代理配置

# 随时查看状态
./start.sh --path ~/my-project --status
# 🟢 Bot is running (PID: 12345)

# 不需要时卸载
./start.sh --path ~/my-project --uninstall
```

## 机器人命令

| 命令 | 说明 |
|---|---|
| `/start` | 开始对话 |
| `/new` | 开启新会话（清除当前连接并取消正在进行的流式响应） |
| `/model` | 切换模型（Sonnet / Opus / Haiku） |
| `/usage` | 查看只读的提供商限额和当前会话用量，不启动模型轮次 |
| `/resume` | 浏览并恢复历史会话（显示进度摘要及最后一条助手消息） |
| `/stop` | 立即中断执行（绕过队列限制，取消活动任务） |
| `/history` | 查看最近对话历史 |
| `/revert` | 回退到历史对话状态（浏览历史记录，选择消息，选择恢复模式） |
| `/skills` | 列出可用的 Claude Code 技能 |
| `/skill <name> [args]` | 执行技能命令 |
| `/command <cmd> [args]` | 执行 Claude Code 斜杠命令 |

未识别的 `/命令` 也会作为技能调用自动转发。

## 环境变量

| 变量 | 必需 | 默认值 | 说明 |
|---|---|---|---|
| `TELEGRAM_BOT_TOKEN` | 是 | — | Telegram Bot API Token |
| `ALLOWED_USER_IDS` | 否 | *（允许所有人）* | 逗号分隔的用户 ID 白名单；`owner-operator` 必须且只能配置一个 owner |
| `CCC_REQUIRE_ALLOWLIST` | 否 | `true` | 白名单为空时拒绝启动；`owner-operator` 必须保持为 true |
| `CCC_BRIDGE_EXECUTION_PROFILE` | 否 | `strict-project` | 执行边界：`strict-project`、`owner-operator` 或 `disabled` |
| `CCC_BRIDGE_BASH_POLICY` | 否 | `auto-approve` | Bash 审批方式；Codex 默认值为不受限的 `never + dangerFullAccess` |
| `CLAUDE_CLI_PATH` | 否 | *（自动检测）* | Claude CLI 绝对路径 |
| `CLAUDE_SETTINGS_PATH` | 否 | `~/.claude/settings.json` | Claude Code settings 文件路径 |
| `CLAUDE_PROCESS_TIMEOUT` | 否 | `21660` | 整个 SDK 轮次的超时时间（秒，默认 6 小时加 60 秒；进程启动时读取） |
| `CCC_APPROVAL_STALL_SECONDS` | 否 | `120` | Provider 审批请求持续待定达到此实际时长后终止已接纳的轮次；`0` 禁用此保护 |
| `AUTO_NEW_SESSION_AFTER_HOURS` | 否 | `24` | 空闲 N 小时后自动启动新会话；设为 `0`/`false`/`off` 禁用 |
| `CCC_BRIDGE_SESSION_GUARD_ENABLED` | 否 | `true` | 限制常驻会话资源，绝不驱逐活动请求 |
| `CCC_BRIDGE_BUSY_NOTICE_ENABLED` | 否 | `true` | 活动轮次期间显示含耗时的忙碌确认；即使禁用，持久队列的接受/拒绝回执仍会显示 |
| `CCC_BRIDGE_BUSY_NOTICE_MIN_ELAPSED_SECONDS` | 否 | `10` | 发送忙碌确认前，活动轮次必须达到的最短持续时间 |
| `CCC_BRIDGE_FOLLOWUP_QUEUE_CAP` | 否 | `32` | 每个会话可持久化、重启安全的 FIFO 后续消息上限；超限消息会被明确拒绝，绝不静默丢弃 |
| `CCC_BRIDGE_FOLLOWUP_FAILURE_NOTIFICATION_CAP` | 否 | `32` | 每个会话保留丢弃回执的独立上限；达到上限时保留最新失败消息并暂停处理，不会驱逐更早的回执 |
| `CCC_BRIDGE_FOLLOWUP_RETRY_BACKOFF_SECONDS` | 否 | `1,5,30` | 持久化后续消息分发和丢弃通知重试所用的递增实际等待时间 |
| `CCC_BRIDGE_FOLLOWUP_WORKER_RESTART_CAP` | 否 | `3` | 每个会话在工作器被禁用前允许的连续受监督重启次数 |
| `CCC_BRIDGE_FOLLOWUP_WORKER_RESTART_BACKOFF_SECONDS` | 否 | `1` | 工作器指数重启退避的初始等待秒数 |
| `CCC_BRIDGE_SESSION_GUARD_INTERVAL_SECONDS` | 否 | `60` | 空闲资源守卫扫描间隔（10–3600 秒） |
| `CCC_BRIDGE_SESSION_IDLE_TTL_SECONDS` | 否 | `14400` | 达到空闲时限后关闭本地运行时；持久会话 ID 仍可恢复 |
| `CCC_BRIDGE_MAX_RESIDENT_SESSIONS` | 否 | `2` | 常驻会话 LRU 上限；活动会话受保护 |
| `CCC_BRIDGE_SESSION_TREE_RSS_LIMIT_MB` | 否 | 内存的 ¼（1024–8192） | 空闲桥接进程树 RSS 上限；`0` 禁用。这是必要条件而非充分条件：仅当主机同时内存紧张（`MemAvailable` 低于 `max(512 MiB, MemTotal 的 15%)`）时才因 RSS 驱逐空闲会话；无法读取 `MemAvailable` 时仅按 RSS 上限判断。驱逐日志会注明触发分支（`reason=ttl`/`lru`/`rss`） |
| `CCC_BRIDGE_CODEX_MAX_ATTACHMENTS` | 仅 Codex | `2` | 第三次会话附加前回收空闲 app-server；`0` 禁用 |
| `CCC_RESUME_PERSISTED_SESSIONS` | 仅 Claude | `true` | SDK transcript 仍存在时，在重启后恢复持久化会话；dead-session wakeup 的前置条件 |
| `CCC_DEAD_SESSION_WAKEUP` | 仅 Claude | `false` | 唤醒已退出的会话并交付待处理的后台任务通知，避免通知一直孤立在 transcript 中直到下一条手动消息。启用后会发起消耗 token 的自主轮次，在 `usage-meter.json` 中记为 `autonomous`，并受 Claude 每日自主用量额度门控；跳过计数可在 health/status 中查看；要求 `CCC_RESUME_PERSISTED_SESSIONS=true` |
| `CCC_USAGE_METER_ENABLED` | 否 | `true` | 按提供商及 interactive/autonomous/continuation 模式将无正文的用量计数写入 `.telegram_bot/usage-meter.json` |
| `CCC_SPAN_LEDGER_ENABLED` | 仅 Claude | `true` | 每个 Claude 终止结果向 `.telegram_bot/spans/YYYY-MM-DD.jsonl` 追加一条无正文的 `turn` span，每个完成的工具调用追加一条 `tool` span（OTel GenAI 属性名）；`CCC_USAGE_METER_ENABLED=false` 时同样关闭。从不阻塞轮次 |
| `CCC_SPAN_RETENTION_DAYS` | 否 | `14` | span 日文件保留天数（1–366）；更早的 `YYYY-MM-DD.jsonl` 每个 UTC 日最多清理一次 |
| `CCC_USAGE_BUDGET_TOKENS_CLAUDE` | 仅 Claude | `0` | Claude 每日自主输入+输出 token 额度；`0` 表示禁用门控。交互和 continuation 用量仍会计量，但不消耗此额度且不会被拒绝 |
| `CCC_USAGE_BUDGET_TOKENS_CODEX` | 仅 Codex | `0` | Codex 每日自主输入+输出 token 额度；`0` 表示禁用门控。交互和 continuation 用量仍会计量，但不消耗此额度且不会被拒绝 |
| `CCC_USAGE_BUDGET_WARN_PERCENT` | 否 | `80` | 已配置每日 token 预算的预警百分比 |
| `DRAFT_UPDATE_MIN_CHARS` | 否 | `150` | 流式响应草稿更新的最小字符数 |
| `DRAFT_UPDATE_INTERVAL` | 否 | `1.0` | 流式响应草稿更新的最小间隔（秒） |
| `ENABLE_STREAMING_TOOL_CALLS` | 否 | `false` | 在 Telegram 流式消息中显示 Claude 工具调用 |
| `TRANSCRIPTION_PROVIDER` | 否 | `whisper` | 语音转写渠道：`whisper` 或 `volcengine` |
| `OPENAI_API_KEY` | 语音功能必需 | — | Whisper 转写所需 OpenAI API Key |
| `OPENAI_BASE_URL` | 否 | *（官方 OpenAI API）* | OpenAI 兼容 Whisper 接口基础地址 |
| `WHISPER_MODEL` | 否 | `whisper-1` | Whisper 模型名称 |
| `VOLCENGINE_APP_ID` | 火山渠道必需 | — | 火山转写 `X-Api-App-Key` |
| `VOLCENGINE_TOKEN` | 火山渠道必需 | — | 火山转写 `X-Api-Access-Key` |
| `VOLCENGINE_ACCESS_KEY` | 火山渠道必需 | — | TOS Access Key |
| `VOLCENGINE_SECRET_ACCESS_KEY` | 火山渠道必需 | — | TOS Secret Access Key（在 `https://console.volcengine.com/iam/keymanage` 创建） |
| `VOLCENGINE_TOS_BUCKET_NAME` | 火山渠道必需 | — | 用于中转语音文件的 TOS Bucket 名称 |
| `VOLCENGINE_TOS_ENDPOINT` | 火山渠道必需 | — | TOS 节点地址（必须与你的 Bucket 区域匹配，如 `https://tos-cn-shanghai.volces.com`） |
| `VOLCENGINE_TOS_REGION` | 否 | `cn-beijing` | TOS SDK 使用的 region |
| `FFMPEG_PATH` | 否 | *（自动检测）* | ffmpeg 二进制绝对路径 |
| `VOICE_REPLY_PERSONA` | 否 | `Tingting` | 语音回复模式使用的人设名称 |
| `LOG_LEVEL` | 否 | `INFO` | 日志级别 |
| `PROXY_URL` | 否 | — | HTTP 代理；自动配置 `http_proxy`/`https_proxy`/`all_proxy` |

## 语音转写渠道

- 默认使用 `whisper`。
- 如需切换到火山引擎录音文件极速版，请设置：
  - `TRANSCRIPTION_PROVIDER=volcengine`
  - `VOLCENGINE_APP_ID`
  - `VOLCENGINE_TOKEN`
  - `VOLCENGINE_ACCESS_KEY`
  - `VOLCENGINE_SECRET_ACCESS_KEY`
  - `VOLCENGINE_TOS_BUCKET_NAME`
  - `VOLCENGINE_TOS_ENDPOINT`
- Secret Access Key 需要在火山 IAM 控制台创建：
  - `https://console.volcengine.com/iam/keymanage`
- 火山渠道下，Bot 现在走 `下载 Telegram 语音 -> 上传 TOS -> 传递签名 TOS URL -> ASR`。

## macOS 语音回复模式

- 用户发送语音消息时，回复模式会自动切到语音。
- 用户发送文本消息时，回复模式会自动切回文本。
- 语音模式分流规则：
  - `>1000` 个汉字或 `>1000` 个英文单词：本次仅发文本（保持语音模式）
  - `>300` 字符且未触发 1000 阈值：语音 + 文本双发
  - 其他情况：仅发语音
- 语音转写预览（`🎤 Voice: ...`）会和最终回复一起发送：
  - 若本次有文本回复，会合并到同一条文本消息顶部
  - 若本次仅发语音，会先发预览文本，再发语音
- 语音合成链路为：macOS `say` 合成 + `ffmpeg` 转为 Telegram 兼容的 `ogg/opus`。
- `VOICE_REPLY_PERSONA` 需要填写系统实际可用音色名（可通过 `say -v ?` 查看）。
- 若 `VOICE_REPLY_PERSONA` 在当前系统不可用，机器人会返回友好错误提示，并回退为文本回复本条消息。
- 常见系统自带音色示例：`Tingting`、`Mei-Jia`、`Sin-ji`、`Samantha`、`Alex`、`Daniel`、`Karen`、`Moira`。
- 示例：
  - `VOICE_REPLY_PERSONA=Tingting`
- 建议：中文场景如果系统可用，`Yue (Premium)` 通常会更自然。

## ffmpeg 安装

启用语音消息前请先安装 ffmpeg：

- macOS (Homebrew): `brew install ffmpeg`
- Ubuntu/Debian 或 WSL: `sudo apt-get update && sudo apt-get install -y ffmpeg`

安装后可验证：

```bash
ffmpeg -version
```

## Whisper 成本说明

语音转写使用 OpenAI Whisper API（`whisper-1`），按音频时长计费。
参考价格约为 **$0.006/分钟**，请以 OpenAI 最新价格页面为准。

## 安全

- `--path` 设定 `PROJECT_ROOT` 工作目录以及结构化文件工具的确认边界。
- 结构化文件工具（`Read`、`Edit`、`Write`、`MultiEdit`、`Glob`、`Grep`）保持现有行为：根目录内自动放行，外部路径需要用户确认。
- `CCC_BRIDGE_EXECUTION_PROFILE` 独立选择执行边界：
  - `strict-project`（包默认值）保留 fail-closed Claude Code OS 沙箱：默认拒绝 host 读取，仅重新允许 `PROJECT_ROOT` 与最小运行库，禁止非沙箱回退与 excluded commands，并禁用 user/project/local settings。Linux/WSL2 需要 `bubblewrap` 和 `socat`；后端不可用时 fail-closed。
  - `owner-operator` 明确关闭 OS 沙箱，恢复正常 user/project/local settings 与 host 级 Claude Code 运维能力。只有 `CCC_REQUIRE_ALLOWLIST=true` 且 `ALLOWED_USER_IDS` 恰好一个 owner 时才能启动。此模式信任 owner 边界，**不能**防御 prompt injection。
  - `disabled` 强制禁用 Bash，并禁止 user/project/local 文件系统 settings，避免 settings hook 保留 host 执行能力；未知或不安全的配置也会降级为 disabled。
- `CCC_BRIDGE_BASH_POLICY` 控制审批体验：`auto-approve`（默认）、`auto-review`、`approve-each` 或 `disabled`。Claude 的审批不会扩大所选执行边界。**Codex 不同：**默认 `auto-approve` 无论 `strict-project` 还是 `owner-operator` 都会明确请求完全访问。Claude 会把 `auto-review` 保守地按 `approve-each` 处理。
- Codex 的 `auto-approve`（包默认值）每个 turn 都发送 `approvalPolicy=never`、不设置 reviewer，并发送 `sandboxPolicy={type: dangerFullAccess}`。外部网络、Tailscale、host 文件系统、systemd、SSH、设备及工作区外路径均可在无审批提示的情况下访问。bridge 以 root 运行时，所有白名单 Telegram 用户都属于 root 信任边界；强烈建议只配置一个可信 owner。该模式没有沙箱，也不能防御 prompt injection。
- Codex 的 `auto-review` 每个 turn 都发送 `approvalPolicy=on-request`、`approvalsReviewer=auto_review` 和网络关闭的 `workspaceWrite` 沙箱。工作区内的日常操作自动继续；符合条件的越界请求由 Codex reviewer agent 评估。该模式不会扩大沙箱、不会自动开放网络，也不是安全保证。
- Bot 输出引用外部文件时，发送前需用户确认。
- 所有运行时数据都在 `PROJECT_ROOT/.telegram_bot/` 内。

## 生命周期管理

```bash
./start.sh --path /path/to/project --status       # 查看运行状态
./start.sh --path /path/to/project --stop         # 停止
./start.sh --path /path/to/project --install      # 仅 macOS：launchd 开机自启
./start.sh --path /path/to/project --uninstall    # 仅 macOS：移除开机自启
```

守护进程崩溃后自动重启，每次崩溃记录退出码和运行时间，60 秒内连续崩溃 5 次后停止重启。

如果设置了 `PROXY_URL`，普通 Bot API 调用和长轮询都会使用支持代理的 HTTP/1.1 客户端。这让 Bot 在电脑休眠恢复、网络切换或代理重连后更容易自动恢复。

### macOS 完全磁盘访问权限

如果你的项目目录位于 `~/Documents`、`~/Desktop` 或 `~/Downloads`，macOS 隐私保护会阻止 launchd 读取这些目录中的文件。这会导致 `--install` 失败并返回退出码 78 (EX_CONFIG)。

**解决方法**：将 `/bin/bash` 添加到完全磁盘访问权限：

1. 打开 **系统设置** → **隐私与安全性** → **完全磁盘访问权限**
2. 点击 **+** 按钮
3. 按 `Cmd + Shift + G` 并输入 `/bin/bash`
4. 选择 `bash` 并确认

完成后再执行 `--install` 即可在受保护目录中正常工作。

## 调试

```bash
./start.sh --path /path/to/project --debug
# 或: BOT_DEBUG=1 python -m telegram_bot --path .
```

启用完整控制台日志、逐会话聊天记录和 SDK 工具调用追踪。

## 许可证

MIT

## Star History

[![Star History Chart](https://api.star-history.com/svg?repos=jinwon-int/ccc-node&type=Date)](https://star-history.com/#jinwon-int/ccc-node&Date)
