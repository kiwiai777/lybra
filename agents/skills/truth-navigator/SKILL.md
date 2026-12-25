# Skill: truth-navigator

**描述**: 治理文档互相冲突或刚接手时, 怎么找到当前有效的说法

> **示例中的尖括号为占位, 以本工位 .lybra/role 与 project.json 为准**(目录落点读 config.schema governance_structure 与 project.json 声明)。

1. 读阶段归档(`stage_archive`)最新一篇, 这是当时的全貌。没有就从项目设计文档和卡编年史(`paths.foundation_backlog`, 声明了才有)开始。
2. 读它之后的全部决策记录(`decision_log_dir`)。
3. 看文档状态头: `status: superseded` 的不再有效, 沿 `superseded_by` 找新的; 没有状态头的不当权威。
4. 仍然冲突, 以时间靠后的决策记录为准。

两个目录各放什么: 决策记录只放改变以后做法的单点决定, 当天写, 一事一篇, 内容是结论、谁定的、依据在哪; 阶段归档在一个阶段结束时写一篇, 让三个月后的人读它加其后的决策记录就能上手。进度和执行细节不进这两处。
