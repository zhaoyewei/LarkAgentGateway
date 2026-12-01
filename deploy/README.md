# systemd 服务一键部署说明

无需手动编辑 `.service` 文件的路径、用户名和 Python 环境，直接运行安装脚本即可。

## 1. 准备 `.env`

```bash
cp .env.example .env
# 填入 APP_ID 和 APP_SECRET
```

## 2. 一键安装并启动服务

先预览生成的配置（可选）：

```bash
./deploy/install-service.sh --dry-run
```

确认无误后安装并启动：

```bash
./deploy/install-service.sh
```

脚本会自动识别：
- 当前仓库目录作为 `WorkingDirectory`
- 当前用户作为 `User`，并将 `~/.local/bin` 加入 `PATH`
- 已安装 `lark-oapi` 的 `python3`（优先 `.venv`）
- 根目录 `.env`（或 `~/.config/lark-yvws`）作为 `EnvironmentFile`

## 3. 常用运维命令

```bash
# 查看运行状态与日志
sudo systemctl status lark-yvws.service
journalctl -u lark-yvws.service -f

# 卸载服务
./deploy/install-service.sh --uninstall
```
