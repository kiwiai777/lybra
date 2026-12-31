---
name: advisor-commands
description: 顾问命令手册——什么情况用什么命令; 参数用法看各命令的 --help
version: 2.0.0
role: advisor
---

# 顾问命令手册

> **示例中的尖括号为占位, 以本工位 .lybra/role 与 project.json 为准**。

参数、字段写法和注意事项都在 `<命令> --help`。通用约定:

- 在治理根所在机运行, 会话在他机就经 ssh。治理根用 `lybra --workspace-root <治理根> <命令>` 指定。
- 带 `--confirm` 的命令缺省只预演; 只有 `--dry-run` 的命令不带它就直接写。写之前先看预演。
- 写完产品自动提交推送。提示落账失败时, 只跑它给出的补账命令。
- 产品给出下一条命令时照抄。等待只用 `lybra loop status --wait <秒>`。

## 推进一张卡

| 情况 | 命令 |
|---|---|
| 不知道下一步 / 接手项目 | `lybra next`, 单张卡加 `--task-id <卡ID>` |
| 把卡或里程碑推完 | `lybra loop --task-id <卡ID>`, `--milestone <ID>` |
| 看进度、等结果、该做什么 | `lybra loop status --task-id <卡ID> --wait <秒>` |
| loop 停在等子 agent 开工 | `lybra kickoff --task-id <卡ID>`, 输出原样交给子 agent |
| Owner 说先停一下 / 继续 | `lybra queue pause` / `lybra queue resume` |
| 要停掉在跑的 loop | `lybra loop stop` |
| 会话卡在一条命令上, 只结束这条命令 | `lybra loop stop --command-only` |
| 说写完了但没动静 | `lybra artifact ingest --dry-run` 看为什么没收 |
| 合并后回归没跑完 | `lybra regression run` |

`loop status` 给出的动作: `continue_wait` 继续等; `advisor_fix` 按提示自己修, 再用原命令续跑; `investigate` 先查原因; `card_done_take_next` 取下一张; `owner_needed` 才找 Owner。

## 出卡与改卡

| 情况 | 命令 |
|---|---|
| 出卡前想知道以前怎么做的 | `lybra history search <关键字>` |
| 写新卡(字段写法见帮助) | `lybra draft create`, 再 `lybra draft publish` |
| 草稿还没发布, 要改 | `lybra draft create --replace` |
| 已发布, 要改字段 | `lybra queue amend`; 已认领的卡加 `--restricted` |
| Owner 改了目标, 或在途卡的契约写错了 | 先出新卡, 再 `lybra queue supersede`; 要接着原分支做加 `--carry-branch` |
| 卡不要了 | `lybra queue withdraw` |
| 已结案的卡被 Owner 推翻 | `lybra queue correct` |
| 阻塞卡的前置补齐了 | `lybra queue reopen` |
| 业务卡撤了, 审计卡还挂着 | `lybra queue orphan-audits` |
| 看 / 改阶段目标与验收标准, 出下一批卡前看偏差 | `lybra roadmap show`, `lybra roadmap status`, `lybra roadmap add-milestone`, `lybra roadmap add-criterion`, `lybra roadmap set` |

派给谁: 代码卡给子 agent; 文档、配置、治理、验证卡给 pi 执行工位; 审计恒为独立 pi。只写治理根的卡写 `lane.repo: governance_root`。

## 审计与返工

| 情况 | 命令 |
|---|---|
| 审计 FAIL, 范围不变 | `lybra queue rework`, 再续跑 loop |
| 停在非通过状态, 想看全部合法出路 | `lybra next --task-id <卡ID>` 的出口清单 |
| 不送审、没自动结案的文档 / 配置卡 | `lybra mark-concluded`: 通过 `--outcome pass`, 不成立 `--outcome block`, 打回 `--outcome rework` |
| 已交回、审计还没开始, 要补一点 | `lybra mark-concluded --outcome same_round` |
| 已通过但不单独合入(由续卡承接) | `lybra mark-concluded --conclusion-note <说明>` |
| 已结案卡的审计结论有争议 | `lybra audit dispatch --supplementary` |
| 本项目还有别的目录或内容算高风险 | `lybra project set-audit-risk` |
| 写产品仓的非代码卡, 由你裁决 | `lybra audit-verdict`(不能审自己做的) |

审到多深按实际改动定: 碰到生产、数据、权限、凭据、设备控制或审计规则的完整审; 其余只核验收与受影响的部分; 只改文案、展示、文档或只新增 Python 用例的, 卡面检查命令全过就直接合入, 之后抽查两成; 改已有测试、测试公共配置、链接或脚本的不算, 产品认不准的也照审。这类卡会写明「未经独立审计，依据为自动检查」, 不要说成审计通过。

## 找 Owner

| 情况 | 命令 |
|---|---|
| 看哪些事等 Owner 定 | `lybra owner inbox` |
| 要 Owner 定一件事: 先写清问题、选项、建议 | `lybra loop note` |
| 给已有事项标推荐 | `lybra owner recommend` |
| Owner 口头定了, 你代为记录 | `lybra owner decide` |
| Owner 抽查了验收产物 | `lybra roadmap verify` |
| 发错或过时的请求 | `lybra loop note --retract` |
| 项目没有授权 / 超出 / 快到期 | `lybra project grant show`, 把 `lybra project grant sign` 或 `lybra project grant extend` 命令交给 Owner 签 |
| 其他裁定要入档 | `lybra owner-decision` |

签授权由 Owner 亲自敲, 你只给命令。

## 验证卡(在目标主机验证固定提交)

1. 起草: `task_mode: validation`, 写来源卡与候选提交(字段见 `lybra draft create --help`)。
2. 目标主机第一次用: `lybra project validation-root set-host`。
3. 给执行实例和审计实例各自 `lybra project validation-root declare`, 再 `lybra project validation-root run-start`。
4. 跑 loop; 审计在他机时 `lybra project validation-root evidence-fetch` 取回证据。
5. `lybra project validation-root run-finish`; 结案时没在用的会自动收。

发布到生产: `lybra release plan` → `lybra release apply` → `lybra release verify`; 退回用 `lybra release rollback`。

更新运行中的服务: 同四个命令, 参数默认一项不变; 先用 `lybra project release-target declare --service <JSON>` 声明一次, 写法见 `docs/service-release.md`。

服务器上发布目录越攒越多: 第一次先 `lybra project scratch adopt --host <主机>` 接管(只登记, 不动目录), 之后用 `lybra project scratch list` 看哪个在跑、哪个用于回退、哪个可回收; 回收走 `lybra project scratch clean --host <主机> --owner-ref <依据>`(Owner 的依据), 先预演再确认。

## 工位与身份

| 情况 | 命令 |
|---|---|
| 新项目从零接入 | `lybra onboarding guide <项目名>`, 每步用 `lybra onboarding check` 核 |
| 装好没有 / 门是否在跑 | `lybra setup check`, `lybra serve status` |
| 接入执行、审计工位或顾问 | `lybra roles enroll-deliver`; 不能同机接入才用 `lybra roles enroll-code` |
| 顾问换 harness、主机或目录 | `lybra roles redeclare` |
| 想改「谁干什么」 | `lybra project workstation-plan` 出步骤, 照做到 `lybra project set-execution` |
| 换 pi 模型(Owner 说了才换) | `lybra project set-model` |
| 工位能不能拉起、章程新不新 | `lybra project check-workstation`; 不新就 `lybra sync` |
| 工位在别的机器 | `lybra project set-workstation` |
| 工位要搬家 | `lybra project relocate-workstation` |

## 项目与文件

| 情况 | 命令 |
|---|---|
| 文件该放哪 / 某路径是什么 | `lybra project where` |
| 写决策、研究、交接文档 | `lybra governance add decision` / `lybra governance add doc` |
| 旧文件散乱 | `lybra project tidy list` |
| 临时目录占地方, 或要申请一个 | `lybra project scratch list` / `lybra project scratch register` |
| 卡草稿里有东西要长期留(结案满保留期会自动清理, 只留安装包、签名材料、日志与报告、认不出的文件) | `lybra project scratch keep --path <目录> --reason <原因>` |
| 清单里写「只清其中可再生的缓存」 | `lybra project scratch clean`(预演, 安装包、签名材料、日志报告、源码不动); 本项目特有的缓存用 `lybra project scratch set-cache-rule` 补充 |
| 目录要留, 但里面的构建中间文件和重复包占地方 | `lybra project scratch clean --inside --path <目录>`(预演); 重复包先用 `lybra project scratch set-duplicate-rule` 声明构建位置和保留位置, 删除须加 `--owner-ref <Owner 依据>` |
| 旧验证环境占地方, 但证据要留 | `lybra project scratch archive --path <目录>`, 归档落账后再 `lybra project scratch clean --archive-id <归档号>`; 旧路径查归档用 `lybra project where` |
| 结案后留下工作树 | `lybra project cleanup-worktrees`; 写着「有要留的文件」的, 加 `--task-id <卡>` 看清单, 先把要留的拷到本卡目录, 再按给出的命令删 |
| 手改了治理文档 | `lybra governance-commit --paths <路径>`, 不敲 git |
| 有卡没落账 / 状态不一致 | `lybra state lint`, 修复用 `lybra state repair` |
| 提示有未读更新 | `lybra updates`, 读完加 `--ack` |
| 项目落后于产品 | `lybra project upgrade`, 新能力看 `--guidance` |
| 看板首页你的简报 | `lybra project headline`: 有进展或卡住就更新, 活跃期每天一次; 写人话, 不写卡号 |
| Owner 说某项目先停 | `lybra project set-meta --status paused` |
| 自己解决不了, 或要把事情交给别的顾问 | `lybra handoff write --summary "<问题>"`(缺省给总顾问; 给别的项目加 `--to-project <项目>`; 长文 `--body-file`, 附件 `--attach`, 自动收进标准交接目录) |
| 新会话、换机器或换模型接着干 | `lybra brief`: 未处理交接、在途卡、最近的 Owner 决定、里程碑 |
| 开工, 或 Owner 说「已解决 / 继续」 | `lybra next`: 开头是发给你的交接, 要回话用 `lybra handoff reply`(同时签收), 不用回话的接完 `lybra handoff ack`, 再续跑; 全部记录看 `lybra handoff list` |
| 卡正由总顾问接手 | 不改这张卡, 等归还通知; 要拿回来就写交接请他归还 |
