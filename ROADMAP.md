# agy-quota-statusline ROADMAP

> 本项目进度快照源；同一事项只留一个当前状态，历史「下一步」不构成授权。

## 当前阶段

v0.1.0 本地实现与初始化自检完成，待确认 GitHub 远端发布。

## 进行中

- 无

## 待办

- 确认 GitHub 账号登录态后完成首次提交与公开仓库推送
- 在真实 `agy` 会话挂载后按实机 `quota` 桶名复核 5h 窗口字段显示

## 阻塞与待确认

- 本机 `gh` 尚未登录，待用户确认 GitHub 用户名并完成 `gh auth login` 后再创建远端仓库与推送

## 最近完成

- 2026-12-01 03:20：完成 `agy-quota-statusline` 仓库初始化、核心单行状态栏脚本 `bin/agy-quota-statusline.py`、一键安装／卸载脚本 `install.sh` 与完整标准库测试套件

## 最近验证

- 2026-12-01 03:21：运行 `bash -n install.sh`、`python3 -m unittest discover -s tests -v`（9/9 通过，覆盖单行自适应、多模型家族、异常输入及临时 `HOME` 沙箱安装／备份／卸载保护）、`./bin/agy-quota-statusline.py --demo` 及根文档占位符与 `git diff --check` 均通过；尚未在实际 GitHub 远端验证 `curl | bash` 远程拉取（待公开发布后复测）。
