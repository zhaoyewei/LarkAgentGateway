# Feishu Lark Agent Gateway

一个面向开源的飞书 / Lark CLI Agent 网关：将飞书消息（单聊与群聊 `@机器人`）通过长连接无缝转发给本地 AI CLI 工具（原生支持 **Antigravity (`agy`)**，并内置 **Claude Code (`claude`)**、**Codex (`codex`)** 与通用 CLI 适配器），支持**多消息共享上下文**、**CardKit 原生流式打字机卡片**、**交互式控制台菜单**以及**会话重命名**。

---

## 核心特性

- **配置与密钥解耦**：
  - 飞书密钥放在 `.env`（复制 [`.env.example`](.env.example) 并填写 `APP_ID` 与 `APP_SECRET` 即可启动）。
  - 工具后端、代理、默认模型、默认提示词（`default_prompt`）、流式策略、白名单全部抽离到 `config.toml`（参考 [`config.example.toml`](config.example.toml)）。
- **多工具统一接入**：支持 `antigravity`、`codex`、`claude` 与通用自定义命令行后端，可在配置文件或 `/menu` 控制卡片中实时切换。
- **共享会话与重命名**：默认 `session_scope = "global"` 让所有消息共用同一个会话（也支持按 `chat` 或 `user` 隔离）；支持 `/rename` 命令与控制卡片表单重命名会话。
- **原生 Markdown 与流式输出**：默认采用飞书 **CardKit 原生流式打字机卡片**（`stream_mode = "cardkit"`，失败时自动降级为 `im.v1.message.patch` 与纯文本），超长输出自动分段并保持代码块 ```` ``` ```` 闭合。
- **交互式控制菜单**：支持 `/menu` 卡片下拉选择工具/模型/执行模式/历史会话、在线重命名、新建会话与热重载配置，同时兼容单聊底部自定义菜单。
- **工程化与安全防护**：支持用户/群聊白名单、重启/重连旧消息过滤、`/stop` 即时中止生成进程以及 `/reload` 免重启热加载配置。

---

## 架构介绍

### 1. 目录结构

```text
LarkAgentGateway/
├── main.py                     # 飞书长连接网关、消息去重/队列、CardKit/Patch 流式渲染与卡片回调
├── backends.py                 # 统一 Agent 后端抽象、各 CLI 适配器、进程中止与 SessionStore 持久化
├── config.py                   # .env 与 config.toml（Python 标准库 tomllib）配置加载与覆盖合并
├── agy_session.py              # 向后兼容的 AgySession 导出封装
├── test_bot.py                 # 单元测试（配置加载、后端流解析、CardKit/Patch、回调、重命名与白名单）
├── .env.example                # 飞书密钥与环境变量示例模板（复制为 .env 使用）
├── config.example.toml         # 网关与多后端工具配置模板（复制为 config.toml 使用）
├── feishu_permissions.json     # 飞书开发者后台「批量导入权限」JSON 清单
├── deploy/
│   ├── README.md                        # systemd 一键部署说明
│   ├── install-service.sh               # 自动探测路径/Python/环境文件并安装 systemd 服务
│   └── lark-agent-gateway.service.example  # systemd 服务文件参考模板
├── requirements.txt            # Python 依赖（lark-oapi）
├── bootstrap.sh / bootstrap.bat
└── .sessions/                  # 运行时自动生成：sessions.json（会话映射）与 aliases.json（重命名别名）
```

### 2. 数据流与模块分层

```mermaid
flowchart LR
    U["飞书用户（单聊 / 群聊 @机器人 / 卡片操作）"] <-->|"WebSocket 长连接（无需公网 IP）"| GW["main.py 飞书网关层"]

    subgraph Gateway["网关与调度层 (main.py)"]
        GW --> SEC["权限白名单 & 旧消息过滤 & message_id 去重"]
        SEC -->|"/stop 或 /abort"| ABORT["立即终止当前子进程"]
        SEC -->|"普通消息 / 命令"| Q["后台单线程队列 (串行执行)"]
        Q --> STREAM["流式渲染器 (CardKit 打字机 -> Patch 降级 -> 文本兜底)"]
        GW -->|"卡片交互 / 底部菜单"| MENU["交互控制卡片 (切换工具/模型/模式/会话/重命名)"]
    end

    subgraph Core["后端适配与配置层 (backends.py + config.py)"]
        CFG["config.py (.env + config.toml + 环境变量)"] --> BM["BackendManager"]
        BM --> AGY["AntigravityBackend (agy)"]
        BM --> CLAUDE["ClaudeBackend (claude)"]
        BM --> CODEX["CodexBackend (codex)"]
        BM --> GEN["GenericCliBackend (通用 CLI)"]
        BM <--> STORE["SessionStore (.sessions/sessions.json & aliases.json)"]
    end

    Q --> BM
    MENU --> BM
```

### 3. 核心模块说明

- **网关调度层（`main.py`）**：
  - `do_p2_im_message_receive_v1`：收到消息后先做 `message_id` 去重（`SeenMessageCache`）、时间戳过期检查（`is_stale_message`）和白名单校验（`is_authorized`），随后在 3 秒 ACK 限制内快速入队并返回，避免飞书重复推送。
  - `_worker_loop`：后台单线程消费队列，保证多条消息按先后顺序串行调用同一个共享会话，不产生并发恢复冲突。
  - `_run_cardkit_streaming_turn` / `_run_patch_streaming_turn`：读取 CLI 的流式 JSON 输出并按 `stream_interval` 节流刷新飞书卡片；`CardKit` 异常或未授权时自动降级为 `im.v1.message.patch`。
  - `handle_card_action` / `handle_bot_menu`：处理卡片按钮、下拉选择器、重命名表单提交以及单聊底部机器人菜单事件。
- **后端适配层（`backends.py`）**：
  - `BaseAgentBackend`：封装子进程环境构建（为每个后端独立注入 `http_proxy` 与 `~/.local/bin` PATH，不污染飞书长连接主进程）、`default_prompt` 注入（支持 `once` 仅新会话首轮注入与 `always` 每轮前置）、超时控制与 `abort_current()` 进程中止。
  - `SessionStore`：按 `backend:session_key` 持久化各工具当前的 `conversation_id`（自动兼容迁移旧版 `.agy_session_id`），并独立存储 `aliases.json` 实现跨工具统一的会话重命名。
- **配置加载层（`config.py`）**：
  - 先读取 `.env`（不覆盖系统已有的 `systemd` 或 shell 环境变量），再解析 `config.toml`（缺省时回退到 `config.example.toml` 或默认配置），最后应用环境变量覆盖。

---

## 安装与配置

### 环境要求

- Python `>= 3.11`（内置 `tomllib`；已在 Python `3.13` 下验证）
- 已安装至少一种本地 CLI Agent（例如 `agy`）
- 一个飞书 / Lark 自建应用

### 第 1 步：复制配置文件并填写飞书密钥

1. **复制环境变量文件并填写密钥**：

```bash
cp .env.example .env
```

打开 `.env`，填入你在飞书开发者后台获取的 **`APP_ID`** 和 **`APP_SECRET`** 即可（国内飞书保持 `BASE_DOMAIN=https://open.feishu.cn`，海外 Lark 改为 `https://open.larksuite.com`）：

```env
APP_ID=cli_xxxxxxxxxxxxxxxx
APP_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
BASE_DOMAIN=https://open.feishu.cn
```

2. **（可选）复制并自定义工具配置文件**：

```bash
cp config.example.toml config.toml
```

如果不创建 `config.toml`，程序会默认读取 `config.example.toml`；需要自定义默认工具、HTTP 代理（例如 `http_proxy = "http://127.0.0.1:7890"`）、默认模型、默认提示词（`default_prompt`）或访问白名单时，建议复制为 `config.toml` 进行修改（`config.toml` 已被 `.gitignore` 忽略）。

> **安全提示**：`auto_approve = true` 会自动放行工具执行权限（如 `agy --dangerously-skip-permissions`）。公网或多人协作群使用前，强烈建议在 `config.toml` 中设置 `allowed_open_ids` / `allowed_chat_ids` 白名单，或将 `auto_approve` 设为 `false` 并开启 `sandbox = true`。

### 第 2 步：飞书开发者后台配置

1. **批量导入权限**：进入飞书开发者后台你的应用 -> **权限管理 -> 批量导入/导出权限**，直接复制粘贴 [`feishu_permissions.json`](feishu_permissions.json) 中的全部内容并确认开通：
   - 消息收发与更新：`im:message`、`im:message:send_as_bot`、`im:message:update`
   - 接收单聊与群 `@` 消息：`im:message.p2p_msg:readonly`、`im:message.group_at_msg:readonly`
   - CardKit 流式卡片：`cardkit:card:write`
2. **启用机器人**：在 **应用能力 -> 机器人** 中开启机器人能力。
3. **配置事件订阅**：进入 **事件与回调 -> 事件配置**，订阅方式选择 **使用长连接接收事件**，添加事件 `im.message.receive_v1`（如需配置单聊底部菜单，可同时添加 `application.bot.menu_v6`）。
4. **配置卡片回调**：切换到 **事件与回调 -> 回调配置** 标签页，订阅方式选择 **使用长连接接收回调**，点击 **添加回调** 并勾选 **卡片回传交互（`card.action.trigger`）**。
   > 注：保存长连接配置前，需先在本地把本程序运行起来与飞书建立一次长连接。
5. **发布应用版本**：前往 **版本管理与发布** 创建版本并发布，使所有权限和回调生效。

### 第 3 步：安装依赖并启动

```bash
pip3 install -r requirements.txt
python3 main.py
```

也可以使用启动脚本：

```bash
./bootstrap.sh
```

---

## 详细使用方法

### 1. 基础对话

- **单聊**：直接向机器人发送任意文本消息即可；所有消息默认串行发往同一个共享会话，支持多轮上下文记忆。
- **群聊**：在群里 `@机器人 + 问题` 即可触发回复，机器人会自动剥离 `@_user_N` 占位符并引用原消息流式回复。
- **打字机流式体验**：发出问题后会立即收到占位卡片，随后实时呈现打字机输出；每条完成的回复卡片底部自带 **「控制菜单」** 与 **「新建会话」** 快捷按钮（点击不会覆盖原回复内容）。

### 2. 全部内置指令

| 指令 | 说明 | 示例 |
| --- | --- | --- |
| `/menu` 或 `/help` | 打开交互式控制菜单卡片 | `/menu` |
| `/rename <名称>` | 为当前活跃会话设置自定义别名 | `/rename 飞书网关改造` |
| `/rename <会话ID> <名称>` | 为指定 UUID 会话设置自定义别名 | `/rename 006bdcc8-... 架构设计` |
| `/new` 或 `/reset` | 清空当前作用域会话 ID，下一条消息开启全新对话 | `/new` |
| `/stop` 或 `/abort` | 不进队列，立即终止当前正在执行的 Agent 子进程 | `/stop` |
| `/reload` | 热重载 `.env` 与 `config.toml`，无需重启服务 | `/reload` |
| `/status` 或 `/session` | 查看当前后端工具、会话别名/ID、模型、代理与流式状态 | `/status` |

### 3. 交互式控制菜单（`/menu`）

发送 `/menu` 或点击回复卡片底部的 **「控制菜单」**，可以在卡片内直接操作：

- **切换 Agent 工具**：在 `antigravity`、`codex`、`claude` 等已配置后端间实时切换。
- **切换模型**：动态拉取并选择可用模型（或恢复 CLI 默认模型）。
- **切换执行模式**：例如 `auto`、`accept-edits`、`plan`。
- **切换 / 恢复历史会话**：列出最近会话（若已重命名，优先显示自定义别名）。
- **重命名当前会话**：直接在卡片内输入新名称并点击 **「重命名」** 提交保存。
- **快捷按钮**：**新建会话**、**刷新菜单**、**重载配置**。

### 4. 配置多工具后端与代理（`config.toml`）

可以在 `config.toml` 中同时声明多个工具，每个后端的 `http_proxy`、`workdir`、`default_prompt` 彼此独立：

```toml
active_backend = "antigravity"
session_scope = "global"   # 可选: global / chat / user

[backends.antigravity]
type = "antigravity"
bin = "agy"
http_proxy = "http://127.0.0.1:7890"
model = "gemini-4-hydrogen-high"
mode = "auto"
default_prompt = "请使用简洁清晰的中文和 Markdown 格式回复。"
default_prompt_mode = "once"   # once: 仅新会话首轮注入；always: 每轮前置
timeout = 300
auto_approve = true
```

> 说明：当前代码已内置 `antigravity`、`claude`、`codex` 与通用 CLI 适配器；其中 `claude` 与 `codex` 需本机安装对应 CLI 后方可执行。

### 5. Linux `systemd` 常驻部署（一键安装）

无需手动编辑 `.service` 文件中的路径和用户名，直接运行安装脚本即可自动探测仓库路径、Python 环境与 `.env`：

```bash
# 1. 可先预览生成的 service 文件内容
./deploy/install-service.sh --dry-run

# 2. 一键安装、启用开机自启并立即启动
./deploy/install-service.sh
```

常用运维命令：

```bash
sudo systemctl status lark-agent-gateway.service   # 查看状态
journalctl -u lark-agent-gateway.service -f         # 查看实时日志
./deploy/install-service.sh --uninstall             # 卸载服务
```

详情可查看 [`deploy/README.md`](deploy/README.md)。

---

## 常见问题排查（FAQ）

1. **在飞书后台搜不到 `card.action.trigger`？**
   请确认你在 **事件与回调** 页面切换到了第二个标签页 **「回调配置」**（而不是「事件配置」），并在其中搜索 **「卡片回传交互」**。
2. **保存「使用长连接接收回调/事件」失败？**
   需要先在服务器运行 `python3 main.py` 让长连接连上飞书一次，飞书后台才会允许保存长连接模式。
3. **没有看到打字机动画，而是几秒刷一次？**
   检查是否已开通 `cardkit:card:write` 权限并发布了应用新版本；未生效时程序会自动降级为 `im.v1.message.patch` 模式保证可用性。
4. **运行测试**：
   ```bash
   python3 -m unittest -v test_bot.py
   ```
