# agy-quota-statusline ROADMAP

> 本项目进度快照源；同一事项只留一个当前状态，历史「下一步」不构成授权。

## 当前阶段

已完成 v0.6.2（只读解析 `agy` 真实会话标题与短 ID、侧边栏鼠标点击／键盘直跳或恢复对应会话、`aq open` 子命令，以及 iTerm2 登录 shell / `write text` 与 WAL 标题缓存保活修复）开发、全量验证、本地部署并推送至远端 `Swevyn/agy-quota-statusline`，等待确认是否启动 Phase 4（v0.7.0 跨 Agent 只读 Adapter）。

## 进行中

- 无

## 待办

- Phase 4（v0.7.0）：跨 Agent 只读 Adapter（可选接入 Claude Code / Codex 本地日志统一账本与侧边栏）
- 持续观察实机 `5h` 倒计时偶发「即将重置」现象与防抖参数（10s / 8%）在长会话中的体感

## 阻塞与待确认

- 无

## 最近完成

- 2026-12-06 22:50：修复 v0.6.2 两项实机缺陷：iTerm2 恢复历史会话改用交互式新建 Tab + `write text` 且 `--split` 用登录 `zsh -lc` 包裹（解决 `execvp("cd")` 闪退弹窗与极简 `PATH` 找不到 `agy` / Homebrew Python 问题）；`conversation_summaries.db` 改为 `query_only` + `busy_timeout=1500` + `immutable=1` 回退、进程内 `_TITLE_CACHE` 保活与 `transcript.jsonl` 首句兜底，杜绝 WAL 并发写锁导致标题闪退
- 2026-12-06 22:22：完成 v0.6.2 会话识别与点击跳转升级：按需只读查询 `conversation_summaries.db` 补齐 `aq sidebar`/`sessions`/`status`/`export` 真实会话标题与短 ID；为 `aq sidebar` 接入 SGR 鼠标点击、滚轮、`↑↓`/回车/数字键交互，点击运行中会话通过 `presence/*.lock` 定位 TTY 直接切焦点至原 iTerm2／tmux 标签页，点击历史会话自动在原工作目录新开标签页 `agy --resume` 恢复，并新增独立子命令 `aq open`
- 2026-12-06 22:02：提交并推送 v0.6.1（`a7ee1d3`）至远端 `Swevyn/agy-quota-statusline`
- 2026-12-06 11:43：完成 v0.6.1 运维与预算守护：新增 `aq doctor` 只读全链路自检（覆盖 Python、脚本／`aq`、settings.json、Skills、SQLite 账本、分屏后端、预算与 3 次冷启动延迟压测）、`AGY_STATUSLINE_DAILY_BUDGET_USD`／`AGY_STATUSLINE_WEEKLY_BUDGET_USD` 日／周预算进度条与 60s 缓存超支红警联动、以及 `aq export`（CSV/JSON、`sessions`/`daily`、`--days`/`--model` 与原子写文件）
- 2026-12-06 11:39：提交并推送 Phase 3（v0.6.0，`a17fd28`）至远端 `Swevyn/agy-quota-statusline`，验证 GitHub Raw `skills/aq-sidebar/SKILL.md` 返回 HTTP 200
- 2026-12-06 03:22：完成 Phase 3（v0.6.0）：新增纯标准库实时监控侧边栏 `aq sidebar`（支持 ANSI 备用屏零闪烁刷新、`--once`、`--demo`、`--json`、`--session` 单会话聚焦、32--50 列严格防折行与中英文双语）、`aq sidebar --split` 一键右侧 1/3 分屏（支持 tmux / iTerm2 / Ghostty 保持原焦点及 `--dry-run`）、`/aq-sidebar` 斜杠命令 Skill 托管安装／卸载，以及基于 `difflib` 的子命令拼写纠错提示
- 2026-12-06 03:12：同步 `README.md`／`AGENTS.md`／`ROADMAP.md` 中的 `/aq` 斜杠命令与进度记录，并将 v0.5.0（`bd8a2ea`）与 `/aq` 集成（`cfd9096`）推送至远端 `Swevyn/agy-quota-statusline`
- 2026-12-06 02:59：完成 `/aq` 斜杠命令 Skill 注册（`skills/aq/SKILL.md` 及 `install.sh` 托管安装／卸载）、交互式终端无参执行 `aq` 直接展示总览，以及 v0.4.0 升级后 `daily_usage` 旧账本基线平滑回填（`cfd9096`）
- 2026-12-06 02:51：完成 Phase 2（v0.5.0）：新增按日增量统计表 `daily_usage`（跨天精准记增量、防 `/rewind` 扣减、老库无日表自动回退 `sessions` 聚合）、`aq daily` 12 周 ANSI 终端日热力图与峰值汇总、`aq weekly`／`aq monthly` 周期双色细轨趋势表与模型家族占比拆解，全命令支持中英双语、`--demo` 与 `--json`
- 2026-12-06 02:48：推送 v0.4.0（`c9d7a43..15afeb6`）至远端 `Swevyn/agy-quota-statusline`
- 2026-12-06 02:40：完成 Phase 1（v0.4.0）：新增零依赖标准库 SQLite 本地会话账本（3 秒节流落盘、`/rewind` 峰值保护、仅存末级目录名脱敏）、状态栏宽屏 `cache %` 与异常烧钱 `[!]` 红警（超阈值或 2 分钟短时骤增）、`status` 与 `sessions` CLI 子命令及 `install.sh` 托管 `aq` 短别名
- 2026-12-06 02:18：新增预计消耗 token 价值显示（v0.3.0）：优先读取 `agy` 上报的 `cost.total_usd`，在订阅套餐返回 `cost: null` 时自动按模型公开 API 目录价与 `context_window` token 数兜底估算，支持渐进色与多档窄屏单行降级
- 2026-12-01 16:21：重设计进度条为双色半格细轨（`━` / `╸` + 暗灰 `─`），并修复外家族桶泄漏、瞬时缺模型跨家族回退及同窗口短时回弹抖动问题
- 2026-12-01 15:44：将 GitHub 仓库路径与安装文档同步更新为 `Swevyn/agy-quota-statusline`
- 2026-12-01 14:08：修复第三方模型配额桶匹配缺陷，`bucket_matches_family` 新增 `3p*` 前缀识别，`select_quota_buckets` 在未命中当前家族时排除明确属于其他家族的桶，避免使用 Claude 时误显示 Gemini 额度
- 2026-12-01 03:37：新增实时输出 token 速度计算与单行渲染（v0.2.0），支持流式 EMA 平滑高亮、整轮批量上报均速、空闲保留上一轮速度、会话隔离及 `/rewind` 重置
- 2026-12-01 03:30：完成公开仓库 `haoshiwei/agy-quota-statusline` 创建、推送与远程 `curl | bash` 端到端实测
- 2026-12-01 03:20：完成 `agy-quota-statusline` 仓库初始化、核心单行状态栏脚本 `bin/agy-quota-statusline.py`、一键安装／卸载脚本 `install.sh` 与完整标准库测试套件

## 最近验证

- 2026-12-06 22:22：运行 `python3 -m unittest discover -s tests -v`（41/41 通过，新增 `conversation_summaries.db` 标题／preview 回退与短 ID 兜底、SGR 鼠标点击／滚轮／方向键与拆包解析、`hit_map` 行号精确命中、活跃 TTY focus 与历史 `agy --resume` 双路径及 `aq open` 参数校验测试），实机验证 `aq open 12dd26/公众号/f53eba --dry-run` 精确分流至 iTerm2 focus 与 resume，并完成本机 `--stack` 部署。
- 2026-12-06 11:43：运行 `python3 -m unittest discover -s tests -v`（38/38 通过，新增 `doctor` 沙箱健康与损坏检测、日／周预算跨 `status`/`sidebar`/单行状态栏超支红警联动、`export` CSV/JSON 与原子落盘及异常码 2 测试）、`bash -n install.sh`、`git diff --check` 及本机 `--stack` 部署后实机 `aq doctor` 全 8 项 `[OK]` 验收（冷启动均值 ~63.9 ms）。
- 2026-12-06 03:22：运行 `python3 -m unittest discover -s tests -v`（35/35 通过，含侧边栏 30--80 列宽度防折行与中文 `5h`/`周` 垂直对齐、账本与实时 state 融合、单会话聚焦、`--once`/`--demo`/`--json` 与非法参数退出码 2、`tmux`/`iTerm2`/`Ghostty` 分屏检测与 `--dry-run`、子命令拼写纠错及 `install.sh` 双 Skill 沙箱安装卸载）、`bash -n install.sh`、20 次冷启动延迟压测（均值 ~106.7 ms）及本机部署实测。
- 2026-12-06 03:10：推送前复验全量测试 `python3 -m unittest discover -s tests -v`（30/30 通过）、`bash -n install.sh` 通过，核对本机已部署 `~/.local/bin/agy-quota-statusline` 及 `~/.gemini/config/skills/aq/SKILL.md` 与仓库零差异，并完成 `git diff --check` 检查。
- 2026-12-06 02:51：运行 `python3 -m unittest discover -s tests -v`（30/30 通过，含跨天增量记账与防 `/rewind` 扣减、旧库无 `daily_usage` 自动回退 `sessions` 聚合、`daily`/`weekly`/`monthly` 中英文及 `--json`/`--model`/`--weeks`/`--limit` 正常与异常退出码 2 验证）、`bash -n install.sh` 及本机 `aq daily/weekly/monthly --demo` 渲染验收，并完成本地 `~/.local/bin/agy-quota-statusline` 部署。
- 2026-12-06 02:40：运行 `python3 -m unittest discover -s tests -v`（27/27 通过，含缓存命中率、烧钱绝对阈值与短时骤增预警、SQLite 节流与 `/rewind` 保护、不可写 DB 静默兜底、`status`/`sessions` 子命令筛选与异常码及 `aq` 软链安装卸载保护）、`bash -n install.sh`、中英文 `--demo` 实测及 20 次冷启动延迟压测（均值 ~91 ms，远低于 300 ms 刷新周期），并完成本地 `~/.local/bin/agy-quota-statusline` 与 `aq` 别名部署验收。
- 2026-12-06 02:19：运行 `python3 -m unittest discover -s tests -v`（22/22 通过，含上报成本优先、目录价兜底、极小/高额分档着色与 36--140 列宽度降级测试）与 `bash -n install.sh`，抓取实机 `Google AI Pro` 载荷（`cost: null`）完成 6 档宽度真实渲染验收并部署至 `~/.local/bin/agy-quota-statusline`。
- 2026-12-01 03:31：实测 GitHub `raw` 链接 HTTP 200，并在隔离临时 `HOME` 跑通远程 `curl | bash` 安装与 `--uninstall` 清理。
- 2026-12-01 03:21：运行 `bash -n install.sh`、`python3 -m unittest discover -s tests -v`（9/9 通过）、`./bin/agy-quota-statusline.py --demo` 及根文档占位符与 `git diff --check` 均通过。
