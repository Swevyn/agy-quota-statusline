---
name: aq
description: >-
  Query local Antigravity CLI (agy) token usage, estimated USD cost, cache hit
  rate, heaviest sessions, 12-week daily heatmap, and weekly/monthly model
  family breakdowns via the installed `aq` (`agy-quota-statusline`) CLI tool.
  Use when the user invokes `/aq`, types `aq ...`, or asks to check local agy
  quota/token ledger stats inside Antigravity CLI.
---

# `/aq` — 本地配额与 Token 消耗账本查询

当用户输入 `/aq` 或 `/aq <子命令及参数>` 时，直接运行本机已安装的 `aq` 命令并将原始终端结果（保留清晰代码块）呈现给用户，不做多余铺垫。

## 命令映射

- `/aq`（无参数）或 `/aq status`：运行 `aq status`
- `/aq sessions [...]`：透传参数运行 `aq sessions ...`（未传排序时默认 `--sort cost --limit 10`）
- `/aq daily [...]`：透传参数运行 `aq daily ...`
- `/aq weekly [...]`：透传参数运行 `aq weekly ...`
- `/aq monthly [...]`：透传参数运行 `aq monthly ...`
- `/aq sidebar [...]`：若含 `--split` 或 `--once`／`--json` 直接透传；否则默认附带 `--once` 展示单帧侧边栏快照（需实时分屏时引导或执行 `aq sidebar --split`）
- `/aq open <ID|关键词>`：跳转至正在运行的对应会话终端标签页，或在原目录新开标签页 `agy --resume` 恢复历史会话
- `/aq doctor [...]`：透传参数运行 `aq doctor ...`（一键自检脚本、配置、Skill、账本与耗时）
- `/aq export [...]`：透传参数运行 `aq export ...`（支持 `--format csv|json`、`--table sessions|daily`、`--days N`、`-o FILE`）
- `/aq demo`：运行 `aq --demo`、`aq daily --demo` 或对应子命令加 `--demo`
- `/aq help`：运行 `aq --help`

## 执行约定

1. 优先直接执行 `aq <args>`；若 `aq` 不在 `PATH` 中，回退 `~/.local/bin/agy-quota-statusline <args>`。
2. 这组命令均为**本地只读查询**，不会修改 `settings.json` 或远端状态。
3. 直接用 ```text 代码块完整保留终端表格或热力图排版（去除或保留无乱码纯文本，确保对齐清晰），再用 1 句话总结最关键的数据（例如最高消耗会话或近 7 天估算费用）。
