# agy-quota-statusline 项目规范

## 项目定位与核心功能

Antigravity CLI（`agy`）零外部依赖的单行实时配额状态栏插件，基于 Python 3 标准库与 POSIX Bash 安装脚本实现。

- 读取 `agy` 推送到 `stdin` 的会话状态 JSON，在同一行实时展示 5h 滚动窗口额度、周剩余额度、重置倒计时、当前模型与上下文窗口占用率。
- 提供 `install.sh` 一键安装／卸载脚本，自动备份并安全合并 `~/.gemini/antigravity-cli/settings.json`，实现每次启动 `agy` 自动带入。

## 核心目录结构

```text
agy-quota-statusline/
├── bin/                   # 状态栏核心可执行脚本（零外部依赖）
├── skills/                # /aq 斜杠命令 Skill 模板（由 install.sh 托管安装／卸载）
├── tests/                 # 标准库 unittest 单测与 install.sh 沙箱端到端测试
├── docs/                  # 现行补充文档索引
└── install.sh             # 一键安装、本地软链与无痕卸载入口
```

## 文档入口

- 项目说明与使用手册：`README.md`
- 当前进度与验证快照：`ROADMAP.md`
- 补充文档索引：`docs/README.md`

## 约定与注意事项

- 工具与风格：仅使用 Python 3 标准库（兼容 3.10+）与标准 ANSI 16 色，不引入第三方依赖包，避免拖慢 `agy` 300 ms 状态栏刷新周期。
- 渲染契约：`bin/agy-quota-statusline.py` 在任何异常输入下必须以退出码 `0` 输出单行结果且不产生换行，防止触发 `agy` 连续 30 次失败自动禁用机制。
- 调试与隐私：仅在显式开启 `AGY_STATUSLINE_DUMP=1` 或存在 `.agy-quota-debug` 标记时导出脱敏后的 `quota`/`model` 字段，禁止导出 `email`、`cwd` 或会话路径。

## 项目红线

- 测试 `install.sh` 时必须通过 `HOME` 与 `AGY_SETTINGS_PATH` 隔离到临时目录，严禁改动宿主用户的真实 `~/.gemini/antigravity-cli/settings.json`。
- 未经明确授权不得向远端执行 `git push` 或公开创建仓库。

## 常用命令与验证

本地开发安装（软链模式）与演示预览：

```bash
./bin/agy-quota-statusline.py --demo
./install.sh --link
```

日常局部改动与发布前全量校验：

```bash
python3 -m unittest discover -s tests -v
bash -n install.sh
```
