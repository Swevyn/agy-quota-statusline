# agy-quota-statusline ROADMAP

> 本项目进度快照源；同一事项只留一个当前状态，历史「下一步」不构成授权。

## 当前阶段

v0.2.0 已完成实时输出 token 速度功能实现与全量测试，待确认提交并推送至 GitHub。

## 进行中

- 无

## 待办

- 提交并推送 v0.2.0 改动至 `haoshiwei/agy-quota-statusline`
- 在真实 `agy` 会话挂载后复核实机 `quota` 桶名与流式 `total_output_tokens` 上报节奏

## 阻塞与待确认

- 无

## 最近完成

- 2026-12-01 03:37：新增实时输出 token 速度计算与单行渲染（v0.2.0），支持流式 EMA 平滑高亮、整轮批量上报均速、空闲保留上一轮速度、会话隔离及 `/rewind` 重置
- 2026-12-01 03:30：完成公开仓库 `haoshiwei/agy-quota-statusline` 创建、推送与远程 `curl | bash` 端到端实测
- 2026-12-01 03:20：完成 `agy-quota-statusline` 仓库初始化、核心单行状态栏脚本 `bin/agy-quota-statusline.py`、一键安装／卸载脚本 `install.sh` 与完整标准库测试套件

## 最近验证

- 2026-12-01 03:37：运行 `python3 -m unittest discover -s tests -v`（13/13 通过，含流式 EMA、批量回合均速、会话隔离、损坏缓存恢复、36--140 列严格单行宽度验收及安装／卸载端到端测试）与 `--demo` / `--version` 均通过；实机流式上报频率取决于 `agy` 推送节奏，待挂载后观察。
- 2026-12-01 03:31：实测 GitHub `raw` 链接 HTTP 200，并在隔离临时 `HOME` 跑通远程 `curl | bash` 安装与 `--uninstall` 清理。
- 2026-12-01 03:21：运行 `bash -n install.sh`、`python3 -m unittest discover -s tests -v`（9/9 通过）、`./bin/agy-quota-statusline.py --demo` 及根文档占位符与 `git diff --check` 均通过。
