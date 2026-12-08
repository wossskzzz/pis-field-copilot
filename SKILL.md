# PIS 实施现场副驾 — Agent 操作手册

个人 Agent 通过 `pis-agent` CLI 调用确定性工具，输出为 JSON。数据目录默认 `~/pis-data/`，可用 `--data-dir` 或环境变量 `PIS_AGENT_DATA_DIR` 指定。真实数据只存数据目录，绝不进仓库。

## 铁律

- 工具未返回 `ok: true` 时，不得向用户声称已完成。
- 归属不猜：记录未明确项目且未唯一命中别名时进收件箱，必须问用户记到哪个项目。
- 回执带项目名。跨项目查询逐条带项目名。
- 日期、超期、计数、状态迁移、脱敏判定以工具结果为准，不自行计算或编造。
- 报表每句须可溯源；无数据写待补充，不推测。
- 催办和钉钉推送只出草稿/快照，用户确认后才发送；不自动外发。
- 患者信息不进对话；工具拦截的敏感内容要求用户改述。

## 常用命令

```bash
pis-agent project-create "项目名" --code-prefix A --alias 简称
pis-agent project-list
pis-agent entry-add "随手记的一句话" --idempotency-key <唯一键>
pis-agent entry-add "病理申请：40" --kind 业务数据 --project-id <project_id>
pis-agent entry-list --inbox
pis-agent item-create <project_id> "事项标题" --waiting-on 厂商 --idempotency-key <唯一键>
pis-agent item-list <project_id>
pis-agent item-status <item_id> blocked --waiting-on 厂商
pis-agent item-merge <重复事项id> <保留事项id>
pis-agent checklist-add <item_id> 接口1 接口2 接口3
pis-agent today
pis-agent ping-due
pis-agent ping-sent <item_id> --idempotency-key <唯一键>
pis-agent report-build <project_id> --template-name 病理实施日报模板.md
pis-agent export-items <project_id> --format xlsx --exclude-closed
pis-agent deliverable <project_id>
pis-agent push <report_id>            # 默认只预览
pis-agent push <report_id> --send     # 密钥读数据目录 secrets.json（权限 600）
pis-agent doctor
pis-agent backup
```

记录分类（`entry-add --kind`）：默认「进展」进日报今日完成；「业务数据」进业务运行数据段；「问题/风险」进问题与风险段；「验收」进项目验收段；「计划」进明日计划段。写操作尽量带 `--idempotency-key` 防重复执行。

## 每日流程

早上 `today` 给防漏提醒；全天 `entry-add` 随手记；日报截止前 `report-build` 出草稿，用户确认后 `report-status <id> confirmed`，发送后标记 `sent`。钉钉群消息抓取默认关闭，待 dws 授权验证后启用。
