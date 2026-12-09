"""pis_agent v0.4 核心测试：虚构数据，不联网。"""
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from pis_agent.core import Store, parse_due, redact_check  # noqa: E402


class PisAgentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "data")
        self.addCleanup(self.store.close)
        self.a = self.store.project_create("甲医院PIS", "A", aliases=["甲院"])["data"]
        self.b = self.store.project_create("乙医院PIS", "B", aliases=["乙院"])["data"]

    def test_alias_attribution_and_inbox(self):
        r = self.store.entry_add("甲院接口联调完成")
        self.assertEqual(r["data"]["project_id"], self.a["id"])
        self.assertEqual(r["data"]["attribution_source"], "alias_unique")
        r2 = self.store.entry_add("今天开了个会")
        self.assertIsNone(r2["data"]["project_id"])
        self.assertIn("收件箱", r2["hint"])

    def test_no_cross_project_mixing(self):
        for i in range(25):
            self.store.entry_add(f"甲院进展{i}")
            self.store.entry_add(f"乙院进展{i}")
        a_entries = self.store.entry_list(self.a["id"])["data"]
        b_entries = self.store.entry_list(self.b["id"])["data"]
        self.assertEqual(len(a_entries), 25)
        self.assertEqual(len(b_entries), 25)
        self.assertTrue(all(e["project_id"] == self.a["id"] for e in a_entries))

    def test_dedupe_and_redact(self):
        self.store.entry_add("甲院字典对照完成")
        r = self.store.entry_add("甲院字典对照完成")
        self.assertTrue(r["data"]["deduplicated"])
        blocked = self.store.entry_add("甲院患者住院号12345678")
        self.assertFalse(blocked["ok"])
        self.assertEqual(redact_check("联系电话13800138000")["verdict"], "block")

    def test_item_state_machine_and_checklist(self):
        item = self.store.item_create(self.a["id"], "接口对接", waiting_on="厂商")["data"]
        self.assertEqual(item["code"], "A-001")
        bad = self.store.item_set_status(item["id"], "resolved")
        self.assertFalse(bad["ok"])
        self.assertTrue(self.store.item_set_status(item["id"], "doing")["ok"])
        self.assertTrue(self.store.item_set_status(item["id"], "blocked", waiting_on="厂商")["ok"])
        subs = self.store.checklist_add(item["id"], [f"接口{i}" for i in range(1, 9)])["data"]
        for s in subs[:5]:
            self.store.checklist_set_status(s["id"], "done")
        listed = self.store.item_list(self.a["id"])["data"][0]
        self.assertEqual(listed["checklist_progress"], "5/8")

    def test_today_and_ping(self):
        item = self.store.item_create(
            self.a["id"], "上线阻塞问题", waiting_on="院方",
            due_date="2020-01-01", is_blocking_release=True)["data"]
        self.store.item_set_status(item["id"], "doing")
        self.store.item_set_status(item["id"], "blocked", waiting_on="院方")
        today = self.store.today_list()["data"]
        self.assertEqual(today["items"][0]["id"], item["id"])
        sent = self.store.ping_sent(item["id"])["data"]
        self.assertEqual(sent["ping_count"], 1)
        self.assertIsNotNone(sent["next_ping_at"])

    def test_report_traceability_and_version(self):
        self.store.entry_add("甲院完成培训")
        report = self.store.report_build(self.a["id"])["data"]
        self.assertIn("甲院完成培训", report["body_md"])
        self.assertTrue(self.store.report_set_status(report["id"], "confirmed")["ok"])
        self.assertTrue(self.store.report_set_status(report["id"], "sent")["ok"])
        report2 = self.store.report_build(self.a["id"])["data"]
        self.assertEqual(report2["version"], 2)

    def test_export_and_deliverable(self):
        self.store.item_create(self.a["id"], "问题一", waiting_on="研发")
        for fmt in ("md", "csv", "xlsx"):
            r = self.store.export_items(self.a["id"], fmt)
            self.assertTrue(r["ok"], r)
            self.assertTrue(Path(r["data"]["path"]).exists())
            self.assertEqual(r["data"]["count"], 1)
        d = self.store.compose_deliverable(self.a["id"])["data"]
        self.assertEqual(d["metrics"]["open_items"], 1)
        self.assertIn("【待补充：风险判断】", d["body_md"])

    def test_undo_and_backup_doctor(self):
        item = self.store.item_create(self.a["id"], "待撤销事项")["data"]
        changed = self.store.item_set_status(item["id"], "doing")["data"]
        self.assertTrue(self.store.undo(changed["change_id"])["ok"])
        self.assertEqual(self.store.item_list(self.a["id"])["data"][0]["status"], "todo")
        backup = self.store.backup()["data"]
        self.assertEqual(backup["integrity"], "ok")
        self.assertEqual(self.store.doctor()["data"]["integrity"], "ok")

    def test_ping_loop_and_escalation(self):
        item = self.store.item_create(self.a["id"], "等厂商反馈", waiting_on="厂商")["data"]
        # 新建即带等待对象时应进入催办候选，不必先手动 ping
        self.assertIsNotNone(item["next_ping_at"])
        self.assertEqual([i["id"] for i in self.store.ping_due()["data"]], [item["id"]])
        self.store.item_set_status(item["id"], "doing")
        self.store.item_set_status(item["id"], "blocked", waiting_on="厂商")
        for _ in range(3):
            sent = self.store.ping_sent(item["id"])["data"]
        self.assertEqual(sent["ping_count"], 3)
        # 第 3 次催办后顺延 5 天（升级），不是阻塞的 2 天
        from pis_agent.core import work_date_of
        from datetime import timedelta
        self.assertEqual(sent["next_ping_at"],
                         (work_date_of() + timedelta(days=5)).isoformat())

    def test_export_actually_redacts(self):
        # 直接落库构造含敏感信息标题，验证导出文件里被替换而非只计数
        item = self.store.item_create(self.a["id"], "问题一")["data"]
        self.store.conn.execute("UPDATE item SET title=? WHERE id=?",
                                ("联系电话13800138000", item["id"]))
        self.store.conn.commit()
        r = self.store.export_items(self.a["id"], "md")["data"]
        text = Path(r["path"]).read_text(encoding="utf-8")
        self.assertNotIn("13800138000", text)
        self.assertIn("***", text)
        self.assertGreaterEqual(r["redacted_count"], 1)

    def test_idempotency_replay(self):
        first = self.store.item_create(self.a["id"], "幂等事项", idempotency_key="k1")
        second = self.store.item_create(self.a["id"], "幂等事项", idempotency_key="k1")
        self.assertEqual(first["data"]["id"], second["data"]["id"])
        self.assertTrue(second.get("idempotent_replay"))
        self.assertEqual(len(self.store.item_list(self.a["id"])["data"]), 1)

    def test_report_sections_by_kind(self):
        self.store.entry_add("甲院完成培训")
        self.store.entry_add("病理申请：40", project_id=self.a["id"], kind="业务数据")
        self.store.entry_add("标签模板待发布", project_id=self.a["id"], kind="问题")
        self.store.entry_add("验收文档待签字", project_id=self.a["id"], kind="验收")
        self.store.entry_add("明日跟进发布", project_id=self.a["id"], kind="计划")
        body = self.store.report_build(self.a["id"])["data"]["body_md"]
        self.assertIn("一、当日业务运行数据\n病理申请：40", body)
        self.assertIn("二、今日完成\n1. 甲院完成培训", body)
        self.assertIn("三、项目验收\n1. 验收文档待签字", body)
        self.assertIn("四、问题与风险\n1. 标签模板待发布", body)
        self.assertIn("五、明日计划\n1. 明日跟进发布", body)

    def test_parse_due(self):
        self.assertEqual(parse_due("12月5日交付", date(2026, 12, 1))[0], "2026-12-05")
        self.assertIsNone(parse_due("月底前交付", date(2026, 12, 1))[0])
        self.assertEqual(parse_due("月底前交付", date(2026, 12, 1))[1], "月底前")

    def test_parse_due_next_week(self):
        # 2026-12-08 为周二：下周一应为 12-14，旧逻辑误算成 12-21
        self.assertEqual(parse_due("下周一", date(2026, 12, 8))[0], "2026-12-14")
        self.assertEqual(parse_due("下周二", date(2026, 12, 8))[0], "2026-12-15")
        self.assertEqual(parse_due("下周五", date(2026, 12, 8))[0], "2026-12-18")
        self.assertEqual(parse_due("下周日", date(2026, 12, 8))[0], "2026-12-20")
        # 周一基准说下周一，顺延 7 天
        self.assertEqual(parse_due("下周一", date(2026, 12, 14))[0], "2026-12-21")


if __name__ == "__main__":
    unittest.main()
