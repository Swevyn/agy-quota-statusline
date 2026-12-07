# agy-quota-statusline

**简体中文** | [English](README.en.md)

零依赖的 **Antigravity CLI（`agy`）单行实时配额状态栏与本地消耗账本插件** -- 在命令行底部同一行实时显示 **5h 滚动窗口剩余额度**、**周剩余额度**、**当前输出 token 速度（`t/s`）**、**缓存命中率（`cache %`）**、**预计消耗 token 价值（`~$` 及异常烧钱红警）**、重置倒计时、当前模型与上下文占用率，并内置轻量本地 SQLite 会话账本与 `aq status`／`aq sessions` 查询命令。

```text
⚙ 5h ━━━━━━── 78% (2h45m) · 周 ━━━━━━━╸ 92% (6d) │ ⚡85 t/s · auto · Gemini 4 Neon (High) · ctx 18% · cache 73% · ~$0.42
```

## 核心功能

- **严格单行自适应**：按 `terminal_width` 与东亚字符显示宽度动态精简，从 140 列宽屏到 36 列窄屏始终保持同一行展示，绝不折行溢出。
- **双窗口实时配额**：同时展示 5h 窗口与周剩余额度、精细 Unicode 进度条、重置倒计时，按剩余比例自动切换绿（>50%）／黄（20%--50%）／红（≤20%）提示色。
- **实时输出 token 速度**：基于 `context_window.total_output_tokens` 跨次采样计算生成速率，流式输出时采用 EMA 平滑并亮青高亮（`⚡85 t/s`），空闲后保留展示上一轮速率（`85 t/s`），并兼容批量上报与 `/rewind` 计数重置。
- **缓存命中率与预计消耗价值（含烧钱红警）**：宽屏展示 Prompt Cache 命中率（`cache 73%`）；优先读取 `agy` 推送的 `cost.total_usd`，订阅套餐未返回 `cost` 时自动按模型公开目录价估算（`~$0.42`）；当单会话超阈值（默认 `$5`）或 2 分钟内短时骤增（≥150k token 或 ≥`$1.50`）时触发亮红 `[!]` 异常烧钱预警。
- **本地 SQLite 会话账本与多维度报表**：利用 Python 标准库 `sqlite3` 按节流周期静默记录会话与按日增量消耗（仅保存末级项目名，绝不存绝对路径，跨天精准拆分且兼容 `/rewind` 不缩水），随时用 `aq status`、`aq sessions --sort cost`、`aq daily`（12 周热力图）及 `aq weekly`／`aq monthly`（模型家族占比拆解）复盘消耗。
- **纯标准库实时分屏侧边栏（`aq sidebar`）**：内置 ANSI 备用屏实时窄屏监控面板（32--50 列零折行），自动读取 `agy` 会话标题与短 ID，支持**鼠标左键点击**或**方向键／回车／数字键**直跳对应会话（运行中会话直接切换原终端 Tab／分屏，历史会话自动在原目录新开 Tab 执行 `agy --resume` 恢复）；支持 `aq sidebar --split` 一键右侧 1/3 分屏及 `/aq-sidebar` 斜杠命令。
- **运维自检、预算守护与数据导出**：内置 `aq doctor` 一键检查安装文件、`settings.json` 挂载、Skills、SQLite 账本与状态栏冷启动耗时；支持日／周估算费用预算上限（超限自动亮红告警并呈现预算进度条）；支持 `aq export` 将会话或按日账本导出为标准 CSV／JSON。
- **多模型家族自动跟随**：根据当前活跃模型（Gemini／Claude／GPT 等）自动筛选对应配额桶，并按桶名关键字与 `reset_in_seconds` 双重推断周期。
- **原生主题融合与高容错**：仅使用标准 ANSI 16 色与 Python 3 标准库，无第三方依赖，异常或数据库不可写时静默兜底零崩溃，不会触发 `agy` 30 次失败自动禁用。

## 快速开始

运行前提：macOS 或 Linux、已安装 `python3`（3.10+）与 Antigravity CLI（`agy`）。

### 方式一：远程一键安装（推荐，每次启动自动带入）

```bash
curl -fsSL https://raw.githubusercontent.com/Swevyn/agy-quota-statusline/main/install.sh | bash
```

安装脚本会自动完成以下步骤：
1. 安装可执行脚本到 `~/.local/bin/agy-quota-statusline`，并创建短别名软链 `aq`。
2. 安装 `/aq` 与 `/aq-sidebar` 斜杠命令 Skill 到 `~/.gemini/config/skills/`（不覆盖已有非托管 Skill）。
3. 自动备份现有 `~/.gemini/antigravity-cli/settings.json`（生成 `.bak.<timestamp>`）。
4. 原子合并写入 `statusLine` 配置（保留你原有的主题、权限与信任目录设置），此后每次打开 `agy` 均自动带入生效。

> 若当前已经打开了一个 `agy` 会话，在输入框直接执行 `/statusline ~/.local/bin/agy-quota-statusline` 即可立刻热生效；若首次挂载后额度显示 `--`，执行一次 `/usage` 触发官方刷新即可。

### 方式二：本地克隆安装

```bash
git clone https://github.com/Swevyn/agy-quota-statusline.git
cd agy-quota-statusline
./install.sh
```

保留官方默认状态栏在上方、将本插件叠放在下方：

```bash
./install.sh --stack
```

本地开发调试（使用软链，改动仓库即生效）：

```bash
./install.sh --link
```

## 使用说明

离线预览效果、查看本地账本与版本（安装器自动创建短别名 `aq` 与 `agy` 内置斜杠命令 `/aq`，若同名非托管文件已存在则跳过保护）：

```bash
aq                         # 交互式终端直接输出本地消耗总览
aq --demo
aq --version
aq status                  # 近 24h / 7d / 历史累计消耗总览
aq sessions --sort cost    # 按估算费用排行（支持 tokens|cache|time、--today、--week、--model、--json）
aq daily                   # 近 12 周终端日热力图与峰值汇总（支持 --weeks 4..26、--model、--demo、--json）
aq weekly                  # 周度趋势与 Gemini / Claude / GPT 模型家族占比拆解（支持 --limit、--model）
aq monthly                 # 月度趋势与模型家族消耗占比拆解（支持 --limit、--model）
aq sidebar                 # 全屏／窄屏实时监控侧边栏（鼠标点击或 ↑↓+回车跳转打开会话，q 退出，r 刷新）
aq sidebar --split         # 在 tmux / iTerm2 / Ghostty 右侧 1/3 分屏自动启动侧边栏（保持原输入焦点）
aq open <ID前缀|标题词>     # 直接切换至正在运行的对应会话标签页，或在原目录新标签恢复历史会话
aq doctor                  # 一键自检配置、Skill、SQLite 账本、分屏后端与状态栏冷启动延迟（支持 --json）
aq export --format csv     # 导出会话或按日账本为 CSV/JSON（支持 --table daily、--days N、--model、-o FILE）
```

在 `agy` 对话框内（重启一次 `agy` 生效）也可以直接使用斜杠命令：`/aq`、`/aq sessions --sort cost`、`/aq daily`、`/aq weekly`、`/aq monthly`、`/aq doctor`、`/aq export`，或直接用 `/aq-sidebar` 一键拉起右侧 1/3 实时监控分屏。

一键无痕卸载（自动删除脚本、托管的 `aq` 软链与 `/aq`／`/aq-sidebar` Skill，并清理 `settings.json` 中由本插件写入的 `statusLine`，不会误删其他自定义状态栏）：

```bash
curl -fsSL https://raw.githubusercontent.com/Swevyn/agy-quota-statusline/main/install.sh | bash -s -- --uninstall
```

或在本地仓库执行：

```bash
./install.sh --uninstall
```

## 配置说明

- `AGY_STATUSLINE_LANG`：可选，设为 `en` 切换英文标签与报表（`5h` / `wk`），默认 `zh`。
- `AGY_STATUSLINE_DB_PATH`：可选，自定义本地 SQLite 会话账本路径（默认 `~/.local/share/agy-quota-statusline/usage.db`，设为 `off` 禁用落盘）。
- `AGY_STATUSLINE_BURN_ALERT_USD`：可选，单会话烧钱红警阈值（USD，默认 `5.0`）。
- `AGY_STATUSLINE_DAILY_BUDGET_USD`：可选，每日估算费用预算上限（USD），开启后在 `aq status`／`aq sidebar` 显示预算进度条并在超支时触发状态栏 `[!]` 红警。
- `AGY_STATUSLINE_WEEKLY_BUDGET_USD`：可选，每周（近 7 天）估算费用预算上限（USD），同样联动进度条与超支红警。
- `AGY_STATUSLINE_DUMP`：可选，设为 `1`（或在脚本目录创建 `.agy-quota-debug` 空文件）可将脱敏后的 `quota`、`model`、`cost` 与 `context_window` 结构写入 `/tmp/agy-quota-debug.json`，用于排查新模型配额桶命名与消耗估算；不包含邮箱与本地路径。
- `AGY_STATUSLINE_STATE_DIR`：可选，自定义输出 token 速度采样状态缓存目录（默认使用系统临时目录）。
- `AGY_STATUSLINE_INSTALL_DIR`：可选，覆盖安装目录（默认 `~/.local/bin`）。
- `AGY_STATUSLINE_SKILL_DIR`：可选，覆盖 `/aq` Skill 安装目录（默认 `~/.gemini/config/skills/aq`）。
- `AGY_STATUSLINE_SIDEBAR_SKILL_DIR`：可选，覆盖 `/aq-sidebar` Skill 安装目录（默认 `~/.gemini/config/skills/aq-sidebar`）。
- `AGY_CONVERSATIONS_DB_PATH`：可选，覆盖 `agy` 会话标题只读库路径（默认 `~/.gemini/antigravity-cli/conversation_summaries.db`，设为 `off` 关闭标题回查）。
- `AGY_SETTINGS_PATH`：可选，覆盖 `settings.json` 路径（默认 `~/.gemini/antigravity-cli/settings.json`）。

## 运行测试

```bash
python3 -m unittest discover -s tests -v
bash -n install.sh
```

## 相关文档

- [项目进度与验证](ROADMAP.md)
- [文档索引](docs/README.md)

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
