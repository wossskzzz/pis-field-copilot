# PIS 实施现场副驾

单人用的 PIS 实施现场副驾：说一句话记下进展，说一句话生成日报，说一句话生成催办草稿，其余由本地工具确定性完成。

个人 Agent 通过 `pis-agent` CLI 调用本地工具，输出 JSON。日期、超期、计数、状态迁移、脱敏判定和项目归属判定都在本地代码里；模型只组织措辞，不算数、不决定事实集合。

## 功能

- 多项目数据隔离，归属不猜：未明确项目且未唯一命中别名时进收件箱
- 随手记进展/问题，敏感信息拦截，重复记录去重，写操作可带幂等键
- 事项状态机 + 一层子清单（如接口对接拆 8 个接口）
- 今日防漏提醒与催办顺延，只出草稿不代发
- 六段式病理实施日报/周报草稿，记录按类型进对应章节，每句可溯源，无数据留不编造
- 按项目导出问题清单（Excel/CSV/Markdown），导出前脱敏
- 阶段交付物草稿：工具算数字，风险/承诺/结论留人工填写
- 钉钉群机器人推送（默认只预览，确认才发）；群消息抓取默认关闭，待授权验证

## 安装

```bash
python3 -m venv .venv
.venv/bin/pip install .
```

## 使用

数据目录默认 `~/pis-data/`，可用 `--data-dir` 或环境变量 `PIS_AGENT_DATA_DIR` 指定。真实数据只存数据目录，绝不进仓库。完整命令见 [SKILL.md](SKILL.md)。

```bash
pis-agent project-create "项目名" --code-prefix A --alias 简称
pis-agent entry-add "随手记的一句话"
pis-agent today
pis-agent report-build <project_id>
pis-agent export-items <project_id> --format xlsx
pis-agent doctor
```

钉钉推送密钥放在数据目录 `secrets.json`（权限须为 600），字段为 `dingtalk_webhook_url` 和 `dingtalk_webhook_secret`，不要写进命令行或仓库。
