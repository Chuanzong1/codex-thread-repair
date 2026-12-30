# Codex Thread Repair（Codex 对话修复工具）

一个面向 Windows Codex 桌面端的本地诊断与恢复工具，用于处理以下现象：

- 项目仍在，但项目下显示“无任务”；
- 旧任务只能搜索到，默认侧栏不显示；
- 修改 `model_provider` 后，一组任务出现、另一组任务消失；
- `state_*.sqlite` 中任务完整，但 `session_index.jsonl` 条目明显不足。

工具不会连接网络，也不会上传对话。所有修复都遵循“先验证、再备份、最后最小修改”的顺序。

> **重要说明**：Codex 的本地任务数据库和全局状态文件不是公开稳定 API，未来版本可能改变结构。请先使用“扫描诊断”，确认报告符合预期后再修复。不要删除 `%USERPROFILE%\.codex`，也不要在未备份时清除应用数据。

## 最方便的使用方法

1. 从 `dist` 目录运行 `CodexThreadRepair.exe`。
2. 点击“扫描诊断”。
3. 若报告显示不同 Provider 下存在顶层任务，选择来源 Provider 和目标 Provider，点击“备份并修复 Provider”。
4. 如果问题是索引条数不足或项目显示“无任务”，完全退出 Codex 后，点击“高级：重建索引与项目归属”。

Provider 修复可在 Codex 运行时执行；高级修复会拒绝在 Codex 仍运行时写入文件。

本地构建的 EXE 没有商业代码签名证书，Windows SmartScreen 可能首次提示“未知发布者”。请先用 `dist\SHA256SUMS.txt` 核对哈希；不信任预编译文件时，直接按下文步骤从源码构建。

## 两类修复

### 1. Provider 可见性修复

官方配置中，`model_provider` 是 `model_providers` 表里的 Provider ID，默认值是内置的 `openai`；`supports_websockets` 只声明该 Provider 是否支持 Responses API 的 WebSocket 传输。参见 [Codex 配置参考](https://developers.openai.com/codex/config-reference/)。

在已验证的故障中，桌面端的无关键词任务列表会按任务创建时记录的 Provider ID 过滤：切换到 `openai_http` 后只显示新任务，切回 `openai` 后只显示旧任务。工具会：

1. 使用 SQLite 在线备份创建一致性数据库副本；
2. 备份 `config.toml`、全局状态、会话索引和受影响的会话文件；
3. 只修改所选顶层任务的 `model_provider` 元数据；
4. 运行 SQLite 完整性检查并生成修复清单。

它不会改写会话正文、归档状态、标题或工作目录。

### 2. 索引与项目归属修复

当数据库任务数明显多于 `session_index.jsonl`，或任务可以搜索但项目下仍显示“无任务”时，高级修复会：

1. 完整备份 `sessions`、`archived_sessions`、状态数据库、索引与全局状态；
2. 从完整性检查通过的状态数据库重建 `session_index.jsonl`；
3. 排除内部子代理任务；
4. 根据现有 `local-projects` 的最长路径匹配，补齐任务—项目归属；
5. 可选地把仍存在、但尚未登记的任务工作目录注册为本地项目；
6. 原子写入并再次验证 JSON 和条目数量。

该流程来源于一次真实恢复：索引由 11 条恢复为 24 条用户任务（18 条未归档、6 条已归档），并补回缺失项目登记；详细经过见 [故障复盘](docs/INCIDENT_REPORT_2026-07.md)。

## 命令行用法

开发环境要求 Python 3.11 或更高版本，无运行时第三方依赖。

```powershell
python -m codex_repair.cli diagnose

python -m codex_repair.cli normalize-provider `
  --source openai_http --target openai --yes

# 必须先完全退出 Codex
python -m codex_repair.cli rebuild-index --repair-projects --yes
```

从源码运行时先设置模块路径：

```powershell
$env:PYTHONPATH = "$PWD\src"
python -m codex_repair.gui
```

首次从源码运行可先设置 `PYTHONPATH`；如果只使用源码副本，下面的命令应在该副本目录中执行。也可以指定其他 Codex 数据目录和备份位置（示例仅使用系统临时目录，不会接触你的真实 Codex 数据）：

```powershell
$demo = Join-Path $env:TEMP 'codex-repair-demo'
python -m codex_repair.cli --codex-home "$demo\.codex" `
  --backup-root "$demo\safe-backups" diagnose
```

## 构建 EXE

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\build.ps1
```

构建脚本使用 PyInstaller 生成 `dist\CodexThreadRepair.exe`。仓库也包含 Windows GitHub Actions 工作流，可手动构建并下载 EXE artifact。

## 回滚

每次修复都会返回独立备份目录并写入 `repair-manifest.json`。如需回滚：

1. 完全退出 Codex；
2. 保存当前 `%USERPROFILE%\.codex` 的额外副本；
3. 将备份中的同名文件恢复到原位置；
4. 重新启动 Codex。

工具当前不会提供“一键回滚”按钮，避免选错备份后覆盖较新的对话。

## 隐私与安全

- 不访问网络；
- 不读取 `auth.json`；
- 不输出会话正文；
- 默认备份到“文档\CodexThreadRepair\backups”；
- `.gitignore` 排除数据库、会话 JSONL、全局状态、配置和备份目录；
- Provider 修复仅处理顶层任务，自动排除子代理任务。

## 项目状态

这是面向已观察故障模式的社区修复工具，不是 OpenAI 官方产品。遇到数据库结构不符合预期、完整性检查失败或 Codex 仍运行时，高级修复会停止，而不是猜测写入。
