# Codex Provider History Repair：问题与续作交接

## 完成状态（2026-07-10）

本文件以下内容是本轮修复使用的原始审计与交接输入，保留用于追溯。清单中的
P0/P1 已完成实现和回归覆盖：严格选库与 `quick_check`、应用关闭确认、事务内完整
行集复核、提交后不假回滚、rollout 路径/类型/正文哈希与完整备份、非破坏性索引
合并、global-state 显式 opt-in、空行集闭锁、Python 3.9 兼容和 provider 冲突处理。
当前回归套件共 47 个用例，README、中文 README、SKILL 和 agent 元数据已同步到
新安全契约。

> 供新的 Codex 工作区继续开发。仓库路径：`D:\codex-provider-history-repair`。
>
> 当前仓库处于**未完成、未提交、未推送**状态。不要执行 `git reset --hard`、
> `git checkout -- .` 或其他会丢弃工作区内容的命令。

## 目标

修复 Codex Desktop 在以下任意方向切换 provider 后旧聊天记录消失的问题：

- 第三方中转 / 自定义 provider → 官方 `openai`
- 官方 `openai` → 第三方中转 / 自定义 provider
- 任意第三方 provider 之间切换

provider 名称必须被当作不透明字符串处理，例如 `openai`、`custom`、
`cliproxyapi`、`anyrouter`，不能写死迁移方向或 provider 白名单。

需要同步的存储层：

- 活动 `state_5.sqlite` 的 `threads.model_provider`
- rollout JSONL 第一行的 `session_meta.payload.model_provider`
- `session_index.jsonl`
- 必要时的 `.codex-global-state.json`

聊天正文必须逐字节保持不变。

## 真实故障背景

本机同时存在：

- `C:\Users\tianle\.codex\sqlite\state_5.sqlite`
- `C:\Users\tianle\.codex\state_5.sqlite`

旧脚本只要发现 `sqlite\state_5.sqlite` 就优先选择它，但本机真正活动的数据库是根目录
`state_5.sqlite`。因此第一次修复选中了过时数据库，只看到 31 条 `custom` 任务；活动
根数据库实际包含 53+ 条任务，当前 provider 是 `openai`。

真实聊天记录已经另行修复并完成应用层读取验证。开发新版脚本时，**不要对真实
`C:\Users\tianle\.codex` 执行 `--apply`**；只允许 dry-run 或临时夹具测试。

## 当前仓库状态

开始本轮开发前，仓库已有未提交修改：

- `SKILL.md`
- `scripts/repair_codex_provider_history.py`

这些修改已经被继续合并，不能简单丢弃。

当前工作区还包含：

- 重写中的安全修复脚本
- 新增 `tests/test_repair_codex_provider_history.py`
- 新增 `.gitignore`
- 更新后的 `SKILL.md`
- 更新后的英文和中文 README
- 更新后的 `agents/openai.yaml`

已经完成过 10 个回归测试，曾全部通过；但在暂停前又应用了一次“多数据库严格拒绝
自动选择”的局部补丁，**补丁之后尚未重新运行测试**。当前代码和文档可能存在不一致。

最后一处已应用但未完整收尾的修改：

- `resolve_state_db()` 不再根据“最新任务”或“内容相同”选择两个并存数据库。
- 当活动任务同时存在于两个数据库时，要求显式 `--state-db`。
- 新增 `rows_plan_fingerprint()`，但尚未接入 apply 前的完整行集校验。

## 必须修复的问题

### P0：活动数据库选择必须失败闭锁

1. 不能静态优先根数据库或 `sqlite\` 数据库。
2. 两个数据库并存时，优先使用当前应用任务 ID 定位。
3. 当前任务同时存在于两个数据库时，不能根据内容相同、更新时间或固定路径猜测；必须
   要求显式 `--state-db`。
4. 没有当前任务 ID 且两个数据库都可读时，不能以“最新任务”授权 apply；应要求显式
   确认。
5. 任一规范数据库不可读时，自动模式必须令 `safe_to_apply=false`。只有用户显式确认
   `--state-db` 时才能忽略另一个不可读候选。
6. 对每个候选运行 `PRAGMA quick_check`，并报告结果。
7. 如果非活动数据库包含活动库没有的用户主任务，必须阻止 apply；本脚本不负责数据库
   行合并。
8. 比较同 ID 记录时至少覆盖 provider、rollout path、cwd、title、preview，不能只比较 ID。

### P0：运行中的 Codex 会造成文件竞态和正文丢失

独立审查通过故障注入证明：即使写入前检查了文件大小/mtime，Codex 仍可能在检查与
`os.replace()` 之间追加内容，导致新消息被覆盖。

建议方案：

- dry-run 可以在 Codex 打开时执行；
- apply 必须要求 Codex Desktop 已完全退出；
- 增加类似 `--confirm-app-closed` 的显式确认参数；
- SKILL.md 和 README 必须说明从外部终端重新执行 dry-run，再复制确认结果执行 apply；
- 不要宣称在运行中的 Codex 内可以完全安全地 apply。

如要继续支持在线 apply，则必须实现可靠的跨进程锁或其他可以证明不会丢写的机制，
不能只依赖 TOCTOU 检查。

### P0：提交后的异常会产生“假回滚”

当前 `apply_repair()` 在 `con.commit()` 后又调用一次 `main_threads(con)`。如果这次读取
异常，异常处理器会恢复 rollout/index/global-state 文件，但 SQLite 已提交，无法回滚，
从而造成 split-brain。

修复要求：

- 使用提交前已经验证过的 `after_rows` 返回；
- `commit()` 成功后不再执行可能抛异常的操作；
- 或显式记录 committed 状态，提交后绝不能执行文件回滚；
- 添加故障注入回归测试。

### P0：apply 使用的行集必须与预检一致

当前在数据库选择阶段捕获 rows，但 `BEGIN IMMEDIATE` 较晚。备份期间可能新增任务，
导致脚本只迁移旧快照、遗漏新任务，却仍返回成功。

修复要求：

- 获得写事务后重新读取完整用户主任务集合；
- 使用 `rows_plan_fingerprint()` 或更完整的计划指纹比较整个集合；
- ID、provider、rollout path、cwd、title、preview 任一变化都应中止并要求重新 dry-run；
- 只允许更新时间变化，或在锁定快照后重新生成索引时间；
- 添加“备份期间新增任务”的回归测试。

### P1：rollout 校验和备份不足

1. 第一条 JSON 记录必须明确为 `type == "session_meta"`。
2. payload ID 必须与数据库任务 ID 相同。
3. rollout 必须是位于预期 Codex sessions/archived_sessions 范围内的普通文件，防止错误
   路径或符号链接。
4. 原始首行应按精确字节或 base64 备份，不应仅保存解码后的字符串。
5. 建议完整备份所有将被修改的 rollout 文件；至少要保证异常时可以恢复正文。
6. 添加错误 type、缺失 type、路径越界和正文字节保持测试。

### P1：`session_index.jsonl` 不能破坏性重建

当前实现只根据筛选后的活动数据库 rows 重建整个索引，会丢弃：

- 未被选中的合法索引记录
- 归档或其他来源记录
- 每条记录中的额外字段

修复要求：

- 解析并验证现有每一行；存在 malformed line 时默认阻止 apply；
- 按 ID 合并更新选中任务，只改 `thread_name` / `updated_at` 等必要字段；
- 保留未选中记录、原有顺序和额外字段；
- 未经明确授权不得删除任何 ID；
- 添加保留额外字段、保留无关 ID、非法行阻止 apply 的测试。

### P1：全局状态修改过度

当前实现会把所有具有 `cwd` 的任务加入 `projectless-thread-ids`，并把所有 cwd 加入保存
的工作区根目录。这可能误分类任务、污染项目排序。

推荐：

- 默认不修改 `.codex-global-state.json`；
- 改为显式 `--merge-global-state` 或更明确的 opt-in 参数；
- 只更新已有应用证据支持的映射，不要把所有任务都判定为 projectless；
- 保留现有顺序、字段和无关记录；
- 相应更新测试、SKILL.md 和 README。

### P1：空行集和非法索引必须阻止 apply

当前如果选中数据库没有用户主任务，可能把非空 `session_index.jsonl` 写成空文件。

修复要求：

- `main_threads == 0` 时默认 `safe_to_apply=false`；
- 非空索引或全局状态引用任务时尤其必须阻止；
- 添加零行数据库 + 非空索引回归测试。

### P1：Python 3.9 兼容性

README 声明支持 Python 3.9，但当前 `Path.write_text(..., newline="\n")` 在 Python 3.9
不可用。

修复方式：使用 `path.open("w", encoding="utf-8", newline="\n")`，或删除该参数。
最好增加 Python 3.9 CI；至少对代码做兼容性审查。

### P1：provider 信号冲突

provider 选择优先级目前为：显式目标、活动任务、顶层配置、最新任务。需要明确处理：

- 活动任务 provider 与顶层 `config.toml` 冲突；
- 显式目标拼写错误；
- 第三方 provider 是否是 `model_providers` 中的精确 key；
- 切换配置后尚未创建新任务的情况。

至少要把冲突显示为显著错误或要求显式确认，不能无提示迁移全部任务。

### P2：dry-run 与 apply 绑定

目前 apply 会重新计算计划，但没有证明它与用户审核过的 dry-run 是同一份状态。建议输出
并要求传回 `plan_token`，覆盖：

- 选中数据库和候选数据库指纹
- 配置 provider
- 完整目标 rows
- rollout 首行哈希
- session index 哈希
- global state 哈希
- 目标 provider

如果不实现 plan token，至少要求退出 Codex 后在同一个外部终端中重新 dry-run，再执行
apply，并在 apply 内重新完成全部预检。

## 已有安全改进（需要复核）

当前脚本已经实现或部分实现：

- provider 标识不写死，支持双向迁移；
- `--active-thread-id`、`--state-db`、`--target-provider`；
- 同目录临时文件 + `os.replace()`；
- rollout 第一行与正文分离复制，测试覆盖正文原始字节；
- SQLite 在线备份 API；
- NULL provider 的 SQL 更新；
- rollout/global state 预检错误阻止 apply；
- split database 中额外任务阻止 apply；
- 排除归档、subagent 和内部任务；
- UI 元数据默认提示已引用 `$codex-provider-history-repair`。

这些实现仍需结合上面的 P0/P1 问题重新审查，不能直接视为可发布版本。

## 已有测试

文件：`tests/test_repair_codex_provider_history.py`

暂停前已覆盖：

- 第三方 → `openai`
- `openai` → `cliproxyapi`
- 活动任务选库
- 分裂数据库阻止写入
- 数据库歧义拒绝
- 顶层 TOML provider 与嵌套同名字段
- NULL provider
- rollout 缺失阻止 apply
- 全局状态合并不清空已有项
- 归档和内部任务保持不变
- rollout 正文字节保持

注意：最后一次严格选库补丁之后尚未重新跑测试，部分测试预期需要调整。

## 建议新增测试

1. 两个数据库内容完全相同，但没有显式 `--state-db`：必须阻止。
2. 活动任务同时存在于两个数据库：必须阻止。
3. 一个规范数据库损坏/不可读：自动模式阻止；显式确认模式行为明确。
4. `PRAGMA quick_check` 失败。
5. 备份期间新增或删除任务：apply 中止且无文件变化。
6. SQLite commit 后读取故障：不得执行文件“假回滚”。
7. rollout 首条记录不是 `session_meta`。
8. rollout 路径越界或符号链接。
9. 非法 session index 行阻止 apply。
10. session index 保留无关 ID、顺序和额外字段。
11. 零用户主任务 + 非空索引阻止 apply。
12. 全局状态默认不修改；显式 opt-in 才修改。
13. apply 未提供“应用已关闭”确认时阻止。
14. Python 3.9 兼容测试。
15. 故障注入：每个文件替换步骤失败后 SQLite 与所有文件保持一致。

## 文档需要同步修正

- 两个数据库并存时，不再允许按“最新任务”或“内容相同”自动授权 apply。
- 显式 provider 示例必须先 dry-run，不能直接展示 `--apply`。
- apply 前要求完全退出 Codex Desktop。
- 全局状态改为 opt-in 后同步修改命令示例。
- 清楚说明脚本不合并数据库 rows。
- 说明 `safe_to_apply` 只是预检结果，必须同时满足数据库、provider 和应用关闭条件。

## 验证命令

```powershell
cd D:\codex-provider-history-repair

python -m py_compile scripts\repair_codex_provider_history.py tests\test_repair_codex_provider_history.py
python -m unittest discover -s tests -v
python C:\Users\tianle\.codex\skills\.system\skill-creator\scripts\quick_validate.py D:\codex-provider-history-repair
git diff --check
git status --short --branch
```

只读真实环境验证可以执行 dry-run，但必须使用新工作区中 `codex_app.list_threads` 返回的
当前任务 ID，不能复用本文件中的历史 ID：

```powershell
python .\scripts\repair_codex_provider_history.py `
  --codex-home C:\Users\tianle\.codex `
  --active-thread-id <当前任务ID>
```

不要在开发验证阶段对真实 `.codex` 添加 `--apply`。

## Git 信息与最终交付

- 分支：`main`
- 远端：`origin https://github.com/Departure-love/codex-provider-history-repair.git`
- 当前没有新 commit，也没有 push。
- 本机已安装的
  `C:\Users\tianle\.codex\skills\codex-provider-history-repair` 尚未同步为仓库新版。

最终应按以下顺序交付：

1. 完成所有 P0/P1 修复。
2. 所有测试、编译、skill 校验和 `git diff --check` 通过。
3. 使用真实 `.codex` 只做 dry-run，并确认选库、provider 和错误数组正确。
4. 独立安全复核无高优先级问题。
5. 同步本机已安装 skill。
6. 检查完整 diff，提交到 `main`。
7. `git fetch` 后确认远端未前进，再 push 到 `origin/main`。

若该交接文件仅用于开发过程，可在最终提交前删除；若希望保留设计审计记录，也可以在用户
确认后保留。
