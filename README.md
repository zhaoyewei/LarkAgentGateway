# LarkAgentGateway

通过飞书长连接把消息转发到本地 CLI Agent（支持 **Antigravity** / **Claude Code** / **Codex** / 自定义命令行工具），提供共享上下文、CardKit 打字机流式卡片、控制菜单与会话重命名。

## 目录结构

```text
LarkAgentGateway/
├── main.py                         # 启动入口
├── gateway/
│   ├── app.py                      # 飞书事件监听、队列调度与回调处理
│   ├── backends.py                 # CLI Agent 适配器与会话/别名持久化
│   ├── cards.py                    # 飞书 Schema 2.0 卡片与流式渲染
│   └── config.py                   # .env 与 config.toml 配置加载
├── deploy/
│   ├── install-service.sh          # 一键安装 systemd 服务
│   └── lark-agent-gateway.service.example
├── tests/
│   └── test_gateway.py
├── .env.example                    # 复制为 .env 后填写 APP_ID / APP_SECRET
├── config.example.toml             # 复制为 config.toml 自定义工具与代理
└── feishu_permissions.json         # 飞书后台批量导入权限清单
```

## 快速开始

### 1. 配置密钥与工具

```bash
cp .env.example .env                # 填入 APP_ID 和 APP_SECRET
cp config.example.toml config.toml  # 可选：自定义代理、模型、默认提示词与白名单
```

### 2. 飞书开发者后台设置

1. **导入权限**：`权限管理 -> 批量导入/导出权限`，粘贴 [`feishu_permissions.json`](feishu_permissions.json)。
2. **开启机器人**：`应用能力 -> 机器人`。
3. **事件配置**：`事件与回调 -> 事件配置`，选 **长连接** 并添加 `im.message.receive_v1`（可选 `application.bot.menu_v6`）。
4. **回调配置**：`事件与回调 -> 回调配置`，选 **长连接** 并添加 **卡片回传交互（`card.action.trigger`）**。
5. **发布版本**：在 `版本管理与发布` 发布生效。

### 3. 启动

```bash
pip3 install -r requirements.txt
python3 main.py
```

如需注册为 Linux `systemd` 常驻服务：

```bash
./deploy/install-service.sh
```

## 常用指令

| 指令 | 说明 |
| --- | --- |
| `/menu` | 打开控制卡片（切换工具 / 模型 / 模式 / 历史会话 / 重命名 / 重载配置） |
| `/rename <名称>` | 重命名当前会话（或 `/rename <会话ID> <名称>`） |
| `/new` | 重置当前会话 |
| `/stop` | 立即中止正在执行的生成进程 |
| `/reload` | 热重载 `.env` 与 `config.toml` |
| `/status` | 查看当前工具、会话与代理状态 |
