# Codex Provider History Repair

[English](README.md) | [简体中文](README.zh-CN.md)

修复 Codex Desktop 在任意 `model_provider` 切换后被隐藏的聊天记录。provider ID
始终按区分大小写的不透明字符串处理；脚本不会写死迁移方向或 provider 白名单。

Codex Desktop 可能按当前 provider 过滤可见任务，但旧任务的 SQLite 行和 rollout
文件仍然存在。本仓库提供一个 Codex skill 和独立脚本，用于同步相关元数据，同时
逐字节保留 rollout 正文。

## 修复范围

脚本会更新未归档的用户主任务：

- 已明确定位的活动 `state_5.sqlite`；
- rollout JSONL 第一行的 `session_meta.payload.model_provider`；
- `session_index.jsonl`，按 ID 合并到现有索引；
- 仅在显式传入 `--merge-global-state` 时更新
  `.codex-global-state.json`。

脚本不会合并两个状态数据库中的行。归档任务、subagent、reviewer、guardian 和其他
内部派生任务均排除在外。

## 环境要求

- Python 3.9 或更高版本
- Codex 主目录，Windows 通常为 `C:\Users\<you>\.codex`，macOS/Linux
  通常为 `~/.codex`

脚本不要求安装第三方包。Python 3.9/3.10 会对所需的少量 TOML 使用 fail-closed
后备解析；如果环境已经安装 `tomli`，则优先使用它。CI 覆盖 Python 3.9、3.11
和 3.13。

## 安装为 Codex Skill

```powershell
git clone https://github.com/Departure-love/codex-provider-history-repair.git `
  C:\Users\<you>\.codex\skills\codex-provider-history-repair
```

重启 Codex Desktop 或重新加载 skills，然后调用
`$codex-provider-history-repair`。

## 安全操作流程

不支持在 Codex Desktop 运行期间执行 apply。文件大小/mtime 检查无法消除“检查
完成后、替换前”继续写入的竞态。请严格按以下顺序操作：

1. Codex 仍打开时，从应用层记下当前用户任务 ID。
2. 先执行一次 dry-run；此时 Codex 可以保持打开。
3. 检查并解决所有数据库、provider、rollout 和索引警告。
4. 完全退出 Codex Desktop。
5. 在外部终端中，针对已关闭的数据目录重新运行完全相同的 dry-run。
6. 不要重新打开 Codex；使用相同选择参数并增加 `--confirm-app-closed`
   执行 apply。
7. 重新打开 Codex，验证一个已恢复任务。

首次及退出后的 dry-run：

```powershell
python .\scripts\repair_codex_provider_history.py `
  --codex-home C:\Users\<you>\.codex `
  --active-thread-id <当前任务ID>
```

第二次 dry-run 通过后，只能在外部终端执行：

```powershell
python .\scripts\repair_codex_provider_history.py `
  --codex-home C:\Users\<you>\.codex `
  --active-thread-id <当前任务ID> `
  --apply `
  --confirm-app-closed
```

`--confirm-app-closed` 是用户做出的显式确认，不是进程检测。Codex Desktop 仍在
运行时绝不能传入该参数。

## 数据库选择

脚本会检查两个规范位置（如果存在）：

- `<codex-home>/sqlite/state_5.sqlite`
- `<codex-home>/state_5.sqlite`

每个可读候选都必须通过 `PRAGMA quick_check`。自动选择仅在以下情况成功：

- 只有一个规范数据库可读；或
- `--active-thread-id` 只存在于一个可读数据库中。

如果两个数据库都可读，而当前任务 ID 不能唯一定位其中一个，脚本会拒绝猜测；
即使两库内容完全相同，或其中一个时间戳更新，也不会自动授权。此时必须独立确认
并传入 `--state-db`。任一规范候选不可读也会阻止自动 apply；显式
`--state-db` 表示用户确认忽略这一特定歧义。

即使显式选库，只要另一个可读数据库包含活动库没有的用户主任务，或相同 ID 的
provider、rollout 路径、cwd、title、preview 任一不同，apply 仍会被阻止。脚本只
报告分裂状态，不负责合并数据库。

显式选择也必须先 dry-run：

```powershell
python .\scripts\repair_codex_provider_history.py `
  --codex-home C:\Users\<you>\.codex `
  --state-db C:\Users\<you>\.codex\state_5.sqlite `
  --target-provider openai
```

完全退出 Codex 后，重新运行该 dry-run，再追加
`--apply --confirm-app-closed`。

## Provider 选择

provider ID 是精确且区分大小写的不透明字符串。信号来源依次为：

1. 显式 `--target-provider`；
2. `--active-thread-id` 对应任务的 provider；
3. `config.toml` 顶层 `model_provider`；
4. 所选数据库最新用户主任务的 provider。

未显式指定目标时，只要非空信号互相冲突，脚本就会停止并要求传入
`--target-provider`。仅大小写不同会直接报错。显式目标与已知值相似但不相同时，
脚本会给出醒目警告，因为它既可能是拼写错误，也可能是合法的新不透明 ID。

第三方到官方、官方到第三方、任意已配置 provider 之间的切换都走同一条逻辑。

## 检查 JSON 报告

至少检查：

- `state_db`、`state_db_selection` 和每个候选的 `quick_check`；
- `threads_not_in_selected_db` 与 `differing_threads`；
- `target_provider`、`target_provider_source` 和全部 `warnings`；
- `database_errors`、`rollout_errors`、`session_index_errors`、
  `global_state_errors`；
- `preflight_safe_to_apply` 与 `safe_to_apply`。

如果计划在更早阶段以 `mode: "error"` 停止，应先查看顶层 `error`；只有成功构建
计划后，详细候选和预检数组才会出现。

dry-run 中的 `safe_to_apply: true` 只表示当前预检通过。它不能证明人工选择的数据库
或 provider 正确，不能保证稍后的 apply 状态不变，也不能证明 Codex 已退出。apply
会重新完成全部预检，并额外要求应用关闭确认。

## 可选的全局状态合并

默认逐字节保持 `.codex-global-state.json` 不变。只有明确需要修复 workspace/
projectless 提示时，才在已审核的 dry-run 和 apply 中同时加入
`--merge-global-state`。

显式合并会保留无关字段和排序，只更新已有 projectless 或 workspace hint 提供证据
的任务 ID。仅仅存在任务 `cwd` 不会把它判定为 projectless；只有 projectless 证据
也不会新增保存的 workspace root。

## 安全保证

apply 前，脚本会：

- 只选择 `archived = 0`、`source in ('vscode', 'cli')` 且
  `thread_source` 为 user/null 的行；
- 执行 `PRAGMA quick_check`，拒绝歧义库和分裂库；
- 要求至少存在一个用户主任务；
- 验证 rollout 是 `sessions` 或 `archived_sessions` 下的普通非符号链接文件；
- 要求首行 `type == "session_meta"`，且 payload ID 与 SQLite 任务 ID 相同；
- 逐行验证现有 session index JSONL。

apply 期间，脚本会：

- 创建 SQLite 在线备份，并复制相关状态文件；
- 以 base64 精确保留 rollout 原始首行，同时完整备份所有待修改 rollout；
- 开启写事务后重新比对完整任务计划指纹；
- 只修改 rollout 第一行，并验证正文长度和 SHA-256；
- 按 ID 合并索引，保留无关 ID、原顺序和额外字段；
- 在提交前验证 SQLite 与 rollout provider。

提交前发生故障时，脚本会回滚 SQLite 并恢复已修改文件，必要时使用完整 rollout
备份恢复正文。提交成功后不再执行可能失败的读取，也不会在数据库已经提交时声称
完成了“假回滚”。

## 验证修复

重新打开 Codex 后：

1. 确认旧任务重新出现。
2. 打开一个重要旧任务，确认正文完整。
3. 再次退出 Codex，使用相同选择参数重复 dry-run。

最终 dry-run 应只有一个 provider 分组，且 `sqlite_updates: 0`、
`rollout_updates: 0`、无错误、`safe_to_apply: true`。

## 运行测试

```powershell
python -m py_compile scripts\repair_codex_provider_history.py `
  tests\test_repair_codex_provider_history.py
python -m unittest discover -s tests -v
```

47 个回归测试覆盖数据库歧义/损坏、provider 冲突、rollout 路径/类型/正文安全、
精确备份、非破坏性索引合并、全局状态 opt-in、写入竞态和故障注入、Python 3.9
兼容性，以及归档/内部任务排除。

## 说明

这是一个非官方的本地修复工具。请保留自动生成的备份，直到应用层验证完成。
