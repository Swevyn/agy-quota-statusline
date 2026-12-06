#!/usr/bin/env bash
set -euo pipefail

# Antigravity CLI (agy) 实时配额单行状态栏一键安装 / 卸载脚本
# 支持远程 curl | bash 安装与本地仓库安装，自动写入 settings.json 实现每次启动自动带入。

REPO="${AGY_STATUSLINE_REPO:-Swevyn/agy-quota-statusline}"
REF="${AGY_STATUSLINE_REF:-main}"
INSTALL_DIR="${AGY_STATUSLINE_INSTALL_DIR:-$HOME/.local/bin}"
INSTALL_NAME="agy-quota-statusline"
ALIAS_NAME="aq"
TARGET_BIN="$INSTALL_DIR/$INSTALL_NAME"
ALIAS_BIN="$INSTALL_DIR/$ALIAS_NAME"
SETTINGS_FILE="${AGY_SETTINGS_PATH:-$HOME/.gemini/antigravity-cli/settings.json}"
SKILLS_BASE_DIR="${AGY_STATUSLINE_SKILLS_BASE_DIR:-$HOME/.gemini/config/skills}"
SKILL_DIR="${AGY_STATUSLINE_SKILL_DIR:-$SKILLS_BASE_DIR/aq}"
SKILL_FILE="$SKILL_DIR/SKILL.md"
SKILL_MARKER="$SKILL_DIR/.agy-quota-managed"
SIDEBAR_SKILL_DIR="${AGY_STATUSLINE_SIDEBAR_SKILL_DIR:-$SKILLS_BASE_DIR/aq-sidebar}"
SIDEBAR_SKILL_FILE="$SIDEBAR_SKILL_DIR/SKILL.md"
SIDEBAR_SKILL_MARKER="$SIDEBAR_SKILL_DIR/.agy-quota-managed"

ACTION="install"
USE_SYMLINK="false"
STACK_WITH_DEFAULT="false"

usage() {
  cat <<'EOF'
Usage: install.sh [OPTIONS]

Options:
  --stack       Keep Antigravity default status line above this bar (stack_with_default: true)
  --link        Symlink local bin/agy-quota-statusline.py instead of copying (for local dev)
  --uninstall   Remove installed script and clean statusLine config from settings.json
  -h, --help    Show this help message
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --uninstall|uninstall)
      ACTION="uninstall"
      ;;
    --link)
      USE_SYMLINK="true"
      ;;
    --stack)
      STACK_WITH_DEFAULT="true"
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
  shift
done

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required (Python 3.10+)." >&2
  exit 1
fi

# 优先使用指向 $HOME 的简写路径（官方 statusLine 原生展开前导 ~）
DISPLAY_CMD="$TARGET_BIN"
case "$TARGET_BIN" in
  "$HOME"/*)
    DISPLAY_CMD="~/${TARGET_BIN#"$HOME"/}"
    ;;
esac

update_settings() {
  local mode="$1"
  python3 - "$SETTINGS_FILE" "$DISPLAY_CMD" "$TARGET_BIN" "$mode" "$STACK_WITH_DEFAULT" <<'PYEOF'
import datetime
import json
import os
import shutil
import sys
import tempfile

settings_path, display_cmd, target_bin, mode, stack_flag = sys.argv[1:6]
stack = stack_flag == "true"

settings_dir = os.path.dirname(os.path.abspath(settings_path))
os.makedirs(settings_dir, exist_ok=True)

data = {}
existed = os.path.exists(settings_path)
if existed:
    with open(settings_path, "r", encoding="utf-8") as f:
        content = f.read().strip()
        if content:
            parsed = json.loads(content)
            if not isinstance(parsed, dict):
                raise SystemExit(f"Error: {settings_path} root must be a JSON object")
            data = parsed
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = f"{settings_path}.bak.{ts}"
    shutil.copy2(settings_path, backup_path)
    print(f"[backup] {backup_path}")

if mode == "install":
    status_cfg = {
        "type": "command",
        "command": display_cmd,
        "enabled": True,
    }
    if stack:
        status_cfg["stack_with_default"] = True
    data["statusLine"] = status_cfg
elif mode == "uninstall":
    cur = data.get("statusLine")
    if isinstance(cur, dict):
        cmd = str(cur.get("command", "")).strip()
        expanded = os.path.expanduser(cmd) if cmd else ""
        if cmd in (display_cmd, target_bin) or expanded == target_bin or cmd.endswith("/agy-quota-statusline"):
            del data["statusLine"]
            print(f"[config] Removed statusLine from {settings_path}")
        else:
            print(f"[config] Kept custom statusLine ({cmd}); not managed by agy-quota-statusline")
    else:
        print(f"[config] No statusLine entry found in {settings_path}")

fd, tmp_path = tempfile.mkstemp(prefix=".settings.", suffix=".tmp", dir=settings_dir)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp_path, settings_path)
except Exception:
    if os.path.exists(tmp_path):
        os.unlink(tmp_path)
    raise
PYEOF
}

if [ "$ACTION" = "uninstall" ]; then
  if [ -e "$TARGET_BIN" ] || [ -L "$TARGET_BIN" ]; then
    rm -f "$TARGET_BIN"
    echo "[remove] $TARGET_BIN"
  else
    echo "[remove] $TARGET_BIN not found (already removed)"
  fi
  if [ -L "$ALIAS_BIN" ]; then
    alias_target="$(readlink "$ALIAS_BIN" 2>/dev/null || true)"
    if [ "$alias_target" = "$INSTALL_NAME" ] || [ "$alias_target" = "$TARGET_BIN" ]; then
      rm -f "$ALIAS_BIN"
      echo "[remove] $ALIAS_BIN"
    else
      echo "[keep]   $ALIAS_BIN -> $alias_target (not managed by agy-quota-statusline)"
    fi
  fi
  if [ -f "$SKILL_MARKER" ]; then
    rm -f "$SKILL_FILE" "$SKILL_MARKER"
    rmdir "$SKILL_DIR" 2>/dev/null || true
    echo "[remove] $SKILL_DIR (slash command /aq)"
  fi
  if [ -f "$SIDEBAR_SKILL_MARKER" ]; then
    rm -f "$SIDEBAR_SKILL_FILE" "$SIDEBAR_SKILL_MARKER"
    rmdir "$SIDEBAR_SKILL_DIR" 2>/dev/null || true
    echo "[remove] $SIDEBAR_SKILL_DIR (slash command /aq-sidebar)"
  fi
  if [ -f "$SETTINGS_FILE" ]; then
    update_settings "uninstall"
  fi
  echo "Done. Restart agy or run /statusline delete if a session is currently open."
  exit 0
fi

mkdir -p "$INSTALL_DIR"

# 判断是本地仓库执行还是远程管道执行
SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi
LOCAL_SRC="${SCRIPT_DIR:+$SCRIPT_DIR/bin/agy-quota-statusline.py}"

if [ -n "$LOCAL_SRC" ] && [ -f "$LOCAL_SRC" ]; then
  if [ "$USE_SYMLINK" = "true" ]; then
    ln -sf "$LOCAL_SRC" "$TARGET_BIN"
    chmod +x "$LOCAL_SRC"
    echo "[link]   $TARGET_BIN -> $LOCAL_SRC"
  else
    cp "$LOCAL_SRC" "$TARGET_BIN"
    chmod +x "$TARGET_BIN"
    echo "[copy]   $LOCAL_SRC -> $TARGET_BIN"
  fi
else
  if ! command -v curl >/dev/null 2>&1; then
    echo "Error: curl is required for remote installation." >&2
    exit 1
  fi
  RAW_URL="https://raw.githubusercontent.com/${REPO}/${REF}/bin/agy-quota-statusline.py"
  TMP_DL="$(mktemp)"
  trap 'rm -f "$TMP_DL"' EXIT
  echo "[fetch]  $RAW_URL"
  curl -fsSL "$RAW_URL" -o "$TMP_DL"
  mv "$TMP_DL" "$TARGET_BIN"
  chmod +x "$TARGET_BIN"
  echo "[install] $TARGET_BIN"
fi

# 安全创建短别名软链 aq（绝不覆盖用户已有的非托管 aq 可执行文件）
if [ ! -e "$ALIAS_BIN" ] && [ ! -L "$ALIAS_BIN" ]; then
  ln -s "$INSTALL_NAME" "$ALIAS_BIN"
  echo "[alias]  $ALIAS_BIN -> $INSTALL_NAME"
elif [ -L "$ALIAS_BIN" ]; then
  alias_target="$(readlink "$ALIAS_BIN" 2>/dev/null || true)"
  if [ "$alias_target" = "$INSTALL_NAME" ] || [ "$alias_target" = "$TARGET_BIN" ]; then
    ln -sf "$INSTALL_NAME" "$ALIAS_BIN"
    echo "[alias]  $ALIAS_BIN -> $INSTALL_NAME"
  else
    echo "[alias]  Skipped $ALIAS_BIN (existing symlink -> $alias_target)"
  fi
else
  echo "[alias]  Skipped $ALIAS_BIN (already exists and is not managed by agy-quota-statusline)"
fi

install_managed_skill() {
  local skill_name="$1"
  local dest_dir="$2"
  local dest_file="$3"
  local dest_marker="$4"
  local local_src="${SCRIPT_DIR:+$SCRIPT_DIR/skills/$skill_name/SKILL.md}"

  if [ ! -e "$dest_file" ] || [ -f "$dest_marker" ]; then
    mkdir -p "$dest_dir"
    if [ -n "$local_src" ] && [ -f "$local_src" ]; then
      cp "$local_src" "$dest_file"
      touch "$dest_marker"
      echo "[skill]  $dest_file (enables /$skill_name in agy CLI)"
    elif command -v curl >/dev/null 2>&1; then
      local skill_url="https://raw.githubusercontent.com/${REPO}/${REF}/skills/${skill_name}/SKILL.md"
      if curl -fsSL "$skill_url" -o "$dest_file" 2>/dev/null; then
        touch "$dest_marker"
        echo "[skill]  $dest_file (enables /$skill_name in agy CLI)"
      fi
    fi
  else
    echo "[skill]  Skipped $dest_file (existing unmanaged skill)"
  fi
}

# 安装 /aq 与 /aq-sidebar 斜杠命令 Skill（不覆盖用户自行维护的非托管 SKILL.md）
install_managed_skill "aq" "$SKILL_DIR" "$SKILL_FILE" "$SKILL_MARKER"
install_managed_skill "aq-sidebar" "$SIDEBAR_SKILL_DIR" "$SIDEBAR_SKILL_FILE" "$SIDEBAR_SKILL_MARKER"

update_settings "install"

echo "[config] Updated $SETTINGS_FILE (statusLine.command = $DISPLAY_CMD)"
echo "[preview]"
"$TARGET_BIN" --demo
echo ""
echo "Installed successfully! New agy sessions will auto-load this status line."
echo "CLI commands: aq status | aq sessions --sort cost | aq daily | aq weekly | aq monthly | aq sidebar --split"
echo "In agy TUI:   /aq or /aq-sidebar (restart agy once to discover new slash commands)"
echo "If agy is already open, run: /statusline $DISPLAY_CMD"
