---
name: aq-sidebar
description: >-
  Open the live `agy-quota-statusline` (`aq`) quota & token sidebar in a
  right-side 1/3 terminal split (tmux / iTerm2 / Ghostty) without stealing focus
  from the current Antigravity CLI pane. Use when the user invokes `/aq-sidebar`
  or asks to open a live quota/cost sidebar alongside `agy`.
---

# `/aq-sidebar` -- 右侧 1/3 实时配额与消耗分屏侧边栏

当用户输入 `/aq-sidebar`（可附带 `--demo`、`--session <id>`、`--model <name>`、`--interval <sec>`、`--once`）时，优先在当前终端右侧 1/3 宽度自动拉起实时侧边栏，不抢占当前 `agy` 输入焦点。

## 执行步骤

1. **命令选择**：
   - 若用户传入 `--once` 或 `--json`：直接执行 `aq sidebar <args>` 并用 ```text 代码块完整输出单帧快照。
   - 默认（无 `--once`）：执行 `aq sidebar --split <透传参数>`（若 `aq` 不在 `PATH`，回退 `~/.local/bin/agy-quota-statusline sidebar --split <透传参数>`）。
2. **终端与权限说明**：
   - `tmux` 环境下直接调用 `tmux split-window -h -p 33 -d`，无需额外系统弹窗。
   - macOS `iTerm2` / `Ghostty` 环境会通过 `osascript` 自动拆出右侧分屏并切回源窗口焦点；如遇系统自动化权限拦截（错误 `-1743` / `-2741`），直接向用户展示报错提示与可复制的手动命令。
3. **不支持自动分屏时的友好兜底**：
   - 若当前终端不支持自动分屏（例如系统自带 Terminal.app 或内置终端，`--split` 返回非 0），顺带运行一次 `aq sidebar --once` 展示当前实时快照，再附上手动分屏运行命令 `aq sidebar`，不空手报错。
4. **严禁阻塞主会话**：切勿在当前命令通道里运行无 `--once` 且无 `--split` 的持续刷新循环（交互 TUI 应在独立分屏中运行）。
