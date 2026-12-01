# agy-quota-statusline ROADMAP

> 本项目进度快照源；同一事项只留一个当前状态，历史「下一步」不构成授权。

## 当前阶段

已完成第三方模型（Claude / GPT）`3p-*` 配额桶匹配修复、单测与实机载荷核验。

## 进行中

- 无

## 待办

- 持续观察实机 `5h` 倒计时偶发「即将重置」现象与流式 `total_output_tokens` 上报节奏

## 阻塞与待确认

- 无

## 最近完成

- 2026-12-01 14:08：修复第三方模型配额桶匹配缺陷，`bucket_matches_family` 新增 `3p*` 前缀识别，`select_quota_buckets` 在未命中当前家族时排除明确属于其他家族的桶，避免使用 Claude 时误显示 Gemini 额度
- 2026-12-01 03:37：新增实时输出 token 速度计算与单行渲染（v0.2.0），支持流式 EMA 平滑高亮、整轮批量上报均速、空闲保留上一轮速度、会话隔离及 `/rewind` 重置
- 2026-12-01 03:30：完成公开仓库 `haoshiwei/agy-quota-statusline` 创建、推送与远程 `curl | bash` 端到端实测
- 2026-12-01 03:20：完成 `agy-quota-statusline` 仓库初始化、核心单行状态栏脚本 `bin/agy-quota-statusline.py`、一键安装／卸载脚本 `install.sh` 与完整标准库测试套件

## 最近验证

- 2026-12-01 14:08：运行 `python3 -m unittest tests.test_statusline`（15/15 通过，新增真实 `3p-*` 载荷与跨家族排除 2 项回归测试），并用 `--stack` 重装后以真实 `agy` 载荷核对 Claude Opus 5.5 对应输出 `5h 62% · 周 81%` 与 `3p-5h` / `3p-weekly` 一致；限制为本次未单独打印 `reset_in_seconds` 核查「即将重置」成因。
- 2026-12-01 03:31：实测 GitHub `raw` 链接 HTTP 200，并在隔离临时 `HOME` 跑通远程 `curl | bash` 安装与 `--uninstall` 清理。
- 2026-12-01 03:21：运行 `bash -n install.sh`、`python3 -m unittest discover -s tests -v`（9/9 通过）、`./bin/agy-quota-statusline.py --demo` 及根文档占位符与 `git diff --check` 均通过。
