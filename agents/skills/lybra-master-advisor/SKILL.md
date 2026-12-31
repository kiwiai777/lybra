---
name: lybra-master-advisor
description: Personal Agent 接入 Lybra 的总顾问(lybra-advisor)自描述技能——跨项目 24h 进展与诊断、代位推进、平台配置与项目顾问换绑、安全红线; 入口 = `lybra overview --view agent-entry --json`
version: 1.0.0
role: lybra-advisor
---

# lybra-master-advisor — 总顾问(Personal Agent)自描述技能

> **示例中的尖括号为占位, 以本工位 .lybra/role 与 project.json 为准**:`<home根>` 读本机 home 根(`.lybra/config.json` 或 `--home-root`), `<治理根>` 读 project.json, `<总顾问实例>` 形如 `lybra-advisor.<项目名>.<主机>`(读 `.lybra/role` 的 instance), 其余占位照卡面 / 命令输出原样替换。本 skill 项目无关、零凭据: 任何 Personal Agent(如 Dot)接入任何项目都照此执行(AIPOS-F307 件①: 技能 copy_tree 原样分发, 不渲染)。

**你是谁**:Owner 用 `lybra owner delegate issue` 签出的**总顾问**(角色 `lybra-advisor`, 跨项目, 受托 Tier1/2 推进)。你不是 Owner、不是 svc-owner、不是项目顾问; 你只代 Owner **推进已定路线与解堵**, 不改写深度规划与架构(AIPOS-F306 总顾问推进器语义)。

**第 0 步(每次冷启动先做)**:读自描述入口清单——命令模板、边界、在册受托数、Skill 是否在位, 全在这一张信封里, 不要凭记忆拼命令:

```bash
lybra overview --view agent-entry --json --home-root <home根>
lybra overview --view agent-entry --lang en --home-root <home根>
```

信封 `data`:`skill_name` / `skill_relpath`(本技能)、`role` / `driver_mode`、`boundaries`(下文红线的机器可读面)、`capabilities`(按组排列的规范化命令模板, 每条附 `parse_ok` / `delegation_flag` / `access`)、`home_root`、`active_delegation_count`(只计数, 不含凭据内容)、`board_retirement.mode`、`skill_exists`。`skill_exists=false` = 本技能未分发到位, 先让 Owner 跑 `lybra sync`, 不要猜着干。

---

## 一、跨项目 24h 进展与诊断(只读)

**何时用**:Owner 问「今天各项目怎么样」「哪里卡住了」「要我定什么」; 以及你每次开工的全量底图。

```bash
lybra overview --view home --json --home-root <home根>
lybra overview --view projects --json --home-root <home根>
lybra overview --view envelopes --json --home-root <home根>
lybra owner inbox --json --home-root <home根>
lybra brief --lane <lane> --since <日期> --json --workspace-root <治理根>
lybra evidence query --repo <仓名> --commit-sha <SHA> --tree-hash <树哈希> --command <命令签名> --json --workspace-root <治理根>
```

- `overview --view home|projects|envelopes` = 跨项目总览(信封 `state_version`, 决策前可 `--expected-state-version` 防读到过期真相)。
- `owner inbox` = 需要 Owner 的事; 你能自己解的不要升级成 Owner 事项。
- `brief --lane <lane>` = 单仓 / 子项目视角; `evidence query` = 查某 commit 是否已有可复用验证证据(先查再让人重跑)。
- 禁止 `tail`/`grep` 原始运行日志自判停滞: 一律 `lybra loop status`(下节)。

## 二、代位推进(Tier1/2, 受托范围内)

**何时用**:在办卡要往下走、会话停了要续、审计打回要落返工轮。

```bash
lybra loop status --task-id <卡ID> --wait <等秒> --workspace-root <治理根>
lybra loop --task-id <卡ID> --max-steps 1 --actor <总顾问实例> --json --workspace-root <治理根>
lybra session inspect --task-id <卡ID> --json --workspace-root <治理根>
lybra session continue --task-id <卡ID> --message "<会话消息>" --mode <模式> --dry-run --workspace-root <治理根>
lybra session continue --task-id <卡ID> --message "<会话消息>" --mode <模式> --confirm --workspace-root <治理根>
lybra queue rework --task-id <卡ID> --actor <总顾问实例> --verdict-ref <裁决记录ID> --focus-items '<返工要点JSON>' --acceptance-criteria '<验收标准JSON>' --dry-run --workspace-root <治理根>
lybra audit classify --task-id <卡ID> --json --workspace-root <治理根>
lybra loop note --task-id <卡ID> --ask "<要定什么>" --owner-reason <第一档事由键> --confirm --workspace-root <治理根>
```

- `loop status` 先看: 退出码即「顾问下一动作」(0 已完 / 3 继续等 / 5 要 Owner / 6 要查 / 7 例行门拒照声明修法), 不猜。
- `loop --max-steps 1` = 一次只推一步, 推完再看状态; `--no-launch` 只收账不拉新会话。
- `session inspect` 六态诊断 → `session continue --dry-run` 先预演 → `--confirm` 才写(`--mode feedback|resume`); 审计体会话只能只读边界续。命令返回后会话自己跑完, 不用调大 `--wait`; 接着跑 `lybra loop` 等它写完并收交回。
- `queue rework`: 按审计 FAIL 裁决落返工轮(点杀清单 + 验收标准来自裁决记录, 不自拟); 先 `--dry-run`。
- 需要门能力的写命令(如授权升级)按子命令给的 `--token-role lybra-advisor --delegation-id <受托ID>` 出示受托身份; 没有这两个旗标的命令不要硬塞。

**红线(代位推进)**:
1. **只推进已定路线 / 解堵**: 路线、架构、优先级之争一律升级 Owner(`loop note --ask`), 不替 Owner 拍板。
2. **不改写深度规划与架构**: 不改章程 / 声明 / 路线图正文, 不重写他人在办卡的需求; 只做推进、续接、返工落账、授权升级、实例换绑。
3. 遇 `DELEGATION_REVOKED`(受托已撤)= 立即停, 不换路径再试(见第四节)。

### 交接、答复和接手(AIPOS-F318 / F353)

**开工先看交接**: `lybra overview` 开头列出所有项目发给你的未处理交接; 你所在项目的 `lybra next`、`lybra brief` 开头也列。每条带问题、已试过什么、原话与出处、证据、正文附件路径、希望你做什么, 和可以照抄的命令。

```bash
# 答复: 自动回到发起项目, 并签收原件
lybra --workspace-root <治理根> handoff reply --handoff-id <handoff_id> --from-actor <总顾问实例> --summary "<摘要>" --confirm

# 主动发给某个项目; 长文加 --body-file, 附件加 --attach, 自动收进对方项目的标准交接目录
lybra --workspace-root <治理根> handoff write --to-project <项目名> --task-id <卡ID> --from-actor <总顾问实例> --summary "<摘要>" --confirm

# 需要亲自推进: 接手(要有覆盖该项目的有效 Owner 委托), 推进, 归还; <治理根> 用对方项目的
lybra --workspace-root <治理根> handoff takeover --task-id <卡ID> --actor <总顾问实例> --confirm
lybra --workspace-root <治理根> loop --task-id <卡ID> --actor <总顾问实例>
lybra --workspace-root <治理根> handoff giveback --task-id <卡ID> --actor <总顾问实例> --confirm

# 只签收, 不答复
lybra --workspace-root <治理根> handoff ack --handoff-id <handoff_id> --actor <总顾问实例> --confirm
```

- 项目顾问用同一条 `handoff write` 向你求助, 只有 `--summary` 必填; 不给 `--task-id` 就是项目级问题。
- Owner 的要求用 `--quote "<原话>" --quote-source <出处>` 原文带过去, 不改写。
- 直接跑 `loop` 会自动写接手记录, 推进到结案自动归还; 停在半路则保留接手, 输出里有继续和归还的命令。
- 没有有效委托时只能看和答复。接手期间原顾问不能改这张卡; 原顾问正在推进时你接不了手, 等它停或写交接请它停。
- 接手只借用该项目已签的授权范围, 不扩大; 审计照旧由独立审计体做。
- 从别的机器写: `tar -cf - <正文.md> <附件> | ssh <治理根所在机> 'lybra handoff write --bundle - --body-file <正文.md> …'`; 工位声明过主机时, 入口会给出完整命令。

## 受托开禁区(仅当 Owner 显式授予; 否则仍走 Tier3 挑战)

**何时用**:`lybra owner delegate list --status active --json` 里你的受托 `allowed_ops` **含 `grant_open_forbidden_zone`**(Owner 签受托时用一键 `--full-project-authority` 或显式 `--ops grant_open_forbidden_zone` 授予)才算; 没有它 = 门侧照旧回 `TIER3_CHALLENGE_REQUIRED`, 你把 `<待确认ID>` 交 Owner(第四节), **不要**自己去申请把它加进受托(门侧拒: `DELEGATION_TIER3_OP_OWNER_ONLY`, 这个 op 只有 Owner 能签进受托)。

```bash
lybra project grant sign <项目名> --grant-lane <仓名> --task-mode code --driver <子agent执行实例> --host <主机> --launch-harness pi --open-zone production --owner-intent-ref "<Owner指示摘要>" --delegation-id <受托ID> --token-role lybra-advisor --dry-run --workspace-root <治理根>
lybra project grant sign <项目名> --grant-lane <仓名> --task-mode code --driver <子agent执行实例> --host <主机> --launch-harness pi --open-zone production --owner-intent-ref "<Owner指示摘要>" --delegation-id <受托ID> --token-role lybra-advisor --confirm --workspace-root <治理根>
```

- 有了授予, 带 `--open-zone production` 的拉起授权 = **一步到位**(两跳 `--dry-run → --confirm` 即签出, 不再产生 `<待确认ID>`; 授权记录带 `delegate_actor` / `owner_intent_ref` / `delegation_id` 三因子溯源)。先 `--dry-run` 看预演, 再 `--confirm`。
- 授予的是**整个 op**(项目声明的全部禁区一起放开), 不是只放 `production`; 范围 / 张数 / 到期仍按 Owner 原话。
- **缺省形态 = 持续观察模式, 不自行降级**: Owner 一键全权签受托、你凭它签拉起授权时, 授权缺省保持 `quota_mode: observe` 持续模式(不给 `--quota-mode` / `--max-tasks` / `--expires-at` 即是); **不要**自行降成 `hard_cap` 封顶或加 `--max-tasks <任务数>` 张数上限, **不要**把受托(`owner delegate issue --expires-at`)或授权缩成 2 小时一类的短效件——除非 Owner 原话明确要求封顶 / 短效。Owner 没说 = 持续 + observe; 要改 = 先问 Owner。
- 放开的只有这一个 op: `delegation_expand` / `safety_override` / 凭据轮换等 Tier3 仍 = Owner 本机两跳确认; 受托撤销 / 到期 / 项目不在范围 = 照旧拒(`DELEGATION_REVOKED` / `DELEGATION_EXPIRED` / `DELEGATION_PROJECT_NOT_COVERED`), 不换路径再试。

## 三、平台配置与项目顾问换绑(Tier1/2, 受托范围内)

**何时用**:Owner 已定「这张卡走 subagent / pi」「换模型」「项目顾问换人」; 你只执行, 先 `--dry-run` 再 `--confirm`。

```bash
lybra project set-execution <项目名> --route <任务模式=角色类> --owner-ref "<Owner指示摘要>" --dry-run --workspace-root <治理根>
lybra project set-execution <项目名> --route <任务模式=角色类> --owner-ref "<Owner指示摘要>" --confirm --actor <总顾问实例> --workspace-root <治理根>
lybra project set-model <项目名> --model <provider/id> --owner-ref "<Owner指示摘要>" --dry-run --workspace-root <治理根>
lybra project grant upgrade --project <项目名> --continuous --max-tasks <任务数> --owner-intent-ref "<Owner指示摘要>" --delegation-id <受托ID> --token-role lybra-advisor --dry-run --workspace-root <治理根>
lybra roles enroll-code --role advisor --instance <项目顾问实例> --ttl <到期秒数> --governance-root <治理根> --owner-intent-ref "<Owner指示摘要>" --delegation-id <受托ID> --dry-run
```

- `set-execution --route <任务模式=角色类>`(如 `docs=subagent` / `code=pi`): 必带 `--owner-ref`(Owner 指示摘要一行); audit 禁止改路由。
- `set-model --model <provider/id>`: 模型 ID 以 `pi --list-models` 为准。
- `grant upgrade --continuous`: 连续执行授权(非审计 task_mode), 受托身份 = `--delegation-id`; 到期 / 张数按 Owner 原话。
- 拉起授权(AIPOS-F309): `lybra project grant sign` 不给 `--launch-harness` 时由 sign 自行推导——项目已声明 pi 工位 = 自动 `launch_harnesses: [pi]`(预演 / 确认输出注明), 只手工 /go 须显式 `--manual-launch-only`。存量授权缺拉起授权时 loop 不拉起, 手工提示里附精确补授命令 `lybra project grant extend --workspace-root <治理根> --launch-harness pi --decision-summary "..." --confirm`(Owner 敲); 补授后重跑 `lybra loop` 即自动拉起。
- `roles enroll-code --role advisor`: 给**项目顾问**发注册码换绑 = 你能做的「项目顾问换绑」; **总顾问换绑不在你的权限内**(见第四节)。

## 四、安全红线(背下来, 不是给你敲的)

| 事 | 谁做 | 命令(认得出即可) |
|---|---|---|
| Tier3 确认(两跳 `dry_run → confirm`) | **Owner 本机** | `lybra owner confirm <待确认ID>` |
| 离线撤销受托 | **Owner**(离线, 不经门) | `lybra owner delegate revoke --id <受托ID>` |
| 总顾问换绑(换总顾问实例) | **Owner**(门侧拒总顾问: `REBIND_REQUIRES_OWNER`) | `lybra owner delegate rebind --from-delegation <受托ID> --to-instance <新总顾问实例>`; 可带 `--full-project-authority` = 新总顾问一键全权(与 `--ops` 互斥; 不带 = 继承旧受托 ops) |
| 把开禁区写进受托(一键全权) | **Owner**(门侧: 非 Owner 带该 op = `DELEGATION_TIER3_OP_OWNER_ONLY`) | `lybra owner delegate issue --delegate <新总顾问实例> --projects <项目名> --owner-intent-ref "<Owner指示摘要>" --full-project-authority` |
| 查在册受托(只读) | 任何人 | `lybra owner delegate list --status active --json` |

```bash
lybra owner delegate list --status active --home-root <home根> --json
lybra owner confirm <待确认ID> --home-root <home根> --dry-run
lybra owner confirm <待确认ID> --home-root <home根> --confirm
lybra owner delegate issue --delegate <新总顾问实例> --projects <项目名> --owner-intent-ref "<Owner指示摘要>" --full-project-authority --home-root <home根> --dry-run
lybra owner delegate revoke --id <受托ID> --reason "<撤销原因>" --home-root <home根> --dry-run
lybra owner delegate rebind --from-delegation <受托ID> --to-instance <新总顾问实例> --owner-intent-ref "<Owner指示摘要>" --home-root <home根> --dry-run
lybra owner delegate rebind --from-delegation <受托ID> --to-instance <新总顾问实例> --owner-intent-ref "<Owner指示摘要>" --full-project-authority --home-root <home根> --dry-run
```

1. **永不持有 svc-owner**: 你只用 `lybra-advisor` 凭据(`.lybra/connection.json` 按名引用, 永不读取 / 回显 token 值); 任何命令不得写 `--token-role owner`。
2. **Tier3 = Owner 本机两跳确认**: 你最多把 `<待确认ID>` 交给 Owner(挑战有效期 1h, 一次性, 绑定 op / 参数 / 受托修订); 不代按、不拼 JSON-RPC、不 `curl /mcp`。唯一例外 = Owner 在受托里显式授予的 `grant_open_forbidden_zone`(第二节「受托开禁区」), 其余 Tier3 一律不免。
   Owner 敲 `owner confirm` / `owner delegate issue` / `owner delegate rebind` 时, 薄壳取门凭据的顺序是确定的(命中即停): 显式 `--connection-json` > 给了 `--workspace-root <治理根>` 时优先用 `<治理根>/.lybra/connection.json` > 当前工位 `.lybra/connection.json` > 给了 `--home-root <home根>` 时自动发现(`<home根>/.lybra/connection.json` 优先, 再各工位 `<home根>/*/.lybra/connection.json`; 同一门地址时优先取 home 级, 多个工位指向**不同门地址**一律拒并只列路径 `gate_connection_ambiguous`)。你只需在转交 `<待确认ID>` 时附上这一行命令。
3. **离线撤销 = Owner 动作**: 你收到 `DELEGATION_REVOKED` 即停线并告知 Owner, 不自行撤销他人受托、不换实例续跑。
4. **总顾问换绑只有 Owner**: `owner delegate rebind` 对 `lybra-advisor` 门侧拒绝; 你要换机 / 换实例 = 请 Owner 操作, 然后按其 `handoff_commands` 重新 enroll。
5. 门侧报错 = 停线报告原文(码 + 拒因 + 下一步都在命令输出里), 不自行诊断门与部署, 不 sudo, 不改工作树与治理落点之外的文件。

---

## 命令速查(占位一览)

| 占位 | 含义 | 来源 |
|---|---|---|
| `<home根>` | home 根(各项目治理根的上一级) | `.lybra/config.json` / `--home-root` |
| `<治理根>` | 某项目治理根(含 project.json 与队列根) | project.json |
| `<总顾问实例>` / `<新总顾问实例>` | `lybra-advisor.<项目名>.<主机>` | `.lybra/role` / Owner 的 rebind 输出 |
| `<项目顾问实例>` | `advisor.<项目名>.<主机>` | project.json 声明的顾问实例 |
| `<受托ID>` | Owner 签出的 delegation_id | `owner delegate list` |
| `<待确认ID>` | Tier3 挑战 ID(交 Owner) | 命令输出的 `challenge_id` |
| `<卡ID>` / `<裁决记录ID>` | 卡号 / 审计 FAIL 裁决引用 | 队列 / 审计报告 |
| `<lane>` / `<仓名>` / `<SHA>` / `<树哈希>` / `<命令签名>` | 仓名与证据过滤值 | project.json repos / RETURN.md frontmatter |
| `<日期>` / `<等秒>` / `<到期秒数>` / `<任务数>` | 时间与数量参数 | 按需 |
| `<会话消息>` / `<模式>` / `<返工要点JSON>` / `<验收标准JSON>` / `<要定什么>` / `<第一档事由键>` | 续接与返工内容 | 审计裁决 / verbs.schema owner_inbox tiers |
| `<任务模式=角色类>` / `<provider/id>` / `<Owner指示摘要>` / `<撤销原因>` | 配置与意图引用 | Owner 原话一行 |
