#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

SERVICE_NAME="lark-yvws"
RUN_USER="${SUDO_USER:-$(id -un)}"
DRY_RUN=false
UNINSTALL=false
CUSTOM_ENV_FILE=""
CUSTOM_PYTHON=""

usage() {
  cat <<'EOF'
用法: ./deploy/install-service.sh [选项]

自动检测仓库路径、Python 解释器与环境文件，并安装/重启 systemd 服务（无需手动改路径）。

选项:
  --name <服务名>       systemd 服务名称（默认: lark-yvws）
  --user <用户名>       运行服务的 Linux 用户（默认: 当前用户）
  --python <路径>       指定 Python3 可执行文件路径（默认自动检测）
  --env-file <路径>     指定环境变量文件（默认优先使用 ./.env，其次 ~/.config/lark-yvws）
  --dry-run             仅打印生成的 service 文件内容，不实际安装
  --uninstall           停止并卸载对应的 systemd 服务
  -h, --help            显示帮助信息
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --name)
      SERVICE_NAME="$2"
      shift 2
      ;;
    --user)
      RUN_USER="$2"
      shift 2
      ;;
    --python)
      CUSTOM_PYTHON="$2"
      shift 2
      ;;
    --env-file)
      CUSTOM_ENV_FILE="$2"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=true
      shift
      ;;
    --uninstall)
      UNINSTALL=true
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数: $1" >&2
      usage
      exit 1
      ;;
  esac
done

UNIT_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

run_root() {
  if [[ $EUID -eq 0 ]]; then
    "$@"
  else
    sudo "$@"
  fi
}

if [[ "$UNINSTALL" == true ]]; then
  echo "正在卸载服务 ${SERVICE_NAME}.service ..."
  run_root systemctl disable --now "${SERVICE_NAME}.service" 2>/dev/null || true
  run_root rm -f "$UNIT_FILE"
  run_root systemctl daemon-reload
  echo "已卸载 ${SERVICE_NAME}.service"
  exit 0
fi

RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6 || true)"
if [[ -z "$RUN_HOME" ]]; then
  RUN_HOME="$HOME"
fi

# 自动选择可用的 Python 解释器（优先虚拟环境或已安装 lark_oapi 的 python3）
if [[ -n "$CUSTOM_PYTHON" ]]; then
  PYTHON_BIN="$CUSTOM_PYTHON"
elif [[ -x "$APP_DIR/.venv/bin/python3" ]]; then
  PYTHON_BIN="$APP_DIR/.venv/bin/python3"
else
  PYTHON_BIN="$(command -v python3 || true)"
  for candidate in "$PYTHON_BIN" "/opt/anaconda3/bin/python3" "/usr/bin/python3"; do
    if [[ -n "$candidate" && -x "$candidate" ]] && "$candidate" -c "import lark_oapi" >/dev/null 2>&1; then
      PYTHON_BIN="$candidate"
      break
    fi
  done
fi

if [[ -z "${PYTHON_BIN:-}" || ! -x "$PYTHON_BIN" ]]; then
  echo "错误：未找到可用的 python3，请先安装 Python 3.11+ 或通过 --python 指定路径。" >&2
  exit 1
fi

if ! "$PYTHON_BIN" -c "import lark_oapi" >/dev/null 2>&1; then
  echo "警告：当前 $PYTHON_BIN 尚未安装 lark-oapi，建议先执行：$PYTHON_BIN -m pip install -r $APP_DIR/requirements.txt" >&2
fi

# 自动检测环境文件
if [[ -n "$CUSTOM_ENV_FILE" ]]; then
  ENV_FILE="$CUSTOM_ENV_FILE"
elif [[ -f "$APP_DIR/.env" ]]; then
  ENV_FILE="$APP_DIR/.env"
elif [[ -f "$RUN_HOME/.config/lark-yvws" ]]; then
  ENV_FILE="$RUN_HOME/.config/lark-yvws"
else
  echo "错误：未找到 $APP_DIR/.env（或 $RUN_HOME/.config/lark-yvws）。" >&2
  echo "请先执行：cp $APP_DIR/.env.example $APP_DIR/.env 并填入 APP_ID 和 APP_SECRET。" >&2
  exit 1
fi

PYTHON_DIR="$(dirname "$PYTHON_BIN")"
SERVICE_PATH="${RUN_HOME}/.local/bin:${PYTHON_DIR}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

UNIT_CONTENT="[Unit]
Description=Feishu Lark Agent Gateway (${SERVICE_NAME})
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
WorkingDirectory=${APP_DIR}
Environment=\"PATH=${SERVICE_PATH}\"
EnvironmentFile=${ENV_FILE}
ExecStart=${PYTHON_BIN} ${APP_DIR}/main.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"

if [[ "$DRY_RUN" == true ]]; then
  echo "=== 预览生成的 ${UNIT_FILE} ==="
  printf "%s" "$UNIT_CONTENT"
  exit 0
fi

echo "正在安装 ${UNIT_FILE} ..."
if [[ $EUID -eq 0 ]]; then
  printf "%s" "$UNIT_CONTENT" > "$UNIT_FILE"
else
  printf "%s" "$UNIT_CONTENT" | sudo tee "$UNIT_FILE" >/dev/null
fi

run_root systemctl daemon-reload
run_root systemctl enable --now "${SERVICE_NAME}.service"
run_root systemctl restart "${SERVICE_NAME}.service"

echo "服务已安装并启动：${SERVICE_NAME}.service"
echo "查看状态：sudo systemctl status ${SERVICE_NAME}.service"
echo "查看日志：journalctl -u ${SERVICE_NAME}.service -f"
