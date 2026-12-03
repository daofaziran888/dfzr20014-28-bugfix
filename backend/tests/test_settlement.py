"""结算串票回归测试：归属、月份、合同、回执、补录与待核。"""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
import unittest


class SettlementAttributionTests(unittest.TestCase):
    """每个测试使用独立临时数据库。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        db_path = str(Path(self.tmp.name) / "test.sqlite3")
        os.environ["WORKBENCH_DB"] = db_path
        from app.store import store, _txn_ctx
        from app.seed import SEED_ROWS

        _txn_ctx.set(None)
        store.path = Path(db_path)
        store.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(store.connect()) as db, db:
            db.execute("DROP TABLE IF EXISTS modules")
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )
        self.store = store

    def tearDown(self):
        from app.store import _txn_ctx
        _txn_ctx.set(None)

    # ── 构造工具 ──────────────────────────────────────────────────────────

    def contract(self, carrier, price, term="2026-01-01至2026-12-31"):
        from app.services.contract_ship import ContractShipService
        svc = ContractShipService()
        entry, missing = svc.create_entry({
            "承运商": carrier, "合同期限": term, "运费单价": str(price),
        })
        self.assertEqual(missing, [])
        svc.run_action(entry["id"], "签订合同")
        return entry

    def dispatch(self, carrier, code, departure, vehicle="沪A00001", confirm=True):
        from app.services.dispatch import DispatchService
        svc = DispatchService()
        entry, missing = svc.create_entry({
            "承运商": carrier, "分配运单": "1", "车辆编号": vehicle,
            "发车时间": departure, "登记编号": code,
        })
        self.assertEqual(missing, [])
        if confirm:
            svc.run_action(entry["id"], "下发调度")
        return entry

    def waybill(self, dispatch, loading, issue=True, dispatch_number=None):
        from app.services.waybill import WaybillService
        svc = WaybillService()
        entry, missing = svc.create_entry({
            "调度单号": str(dispatch_number if dispatch_number is not None else dispatch["id"]),
            "实际装车时间": loading, "预计到达": "2026-12-31 00:00",
        })
        self.assertEqual(missing, [])
        if issue:
            result, message = svc.run_action(entry["id"], "核发运单")
            self.assertIsNotNone(result, message)
        return entry

    def row_of(self, module, entry_id):
        return self.store.find(module, entry_id)

    # ── 场景一：甲乙、跨月串票 ────────────────────────────────────────────

    def test_cross_carrier_and_cross_month_are_not_mixed(self):
        from app.services.settlement import SettlementService

        self.contract("甲", 100)
        self.contract("乙", 200)
        jia_dec = self.dispatch("甲", "D-JIA-12", "2026-12-02 08:00")
        yi_dec = self.dispatch("乙", "D-YI-12", "2026-12-03 08:00", "沪B00001")
        jia_nov = self.dispatch("甲", "D-JIA-11", "2026-11-02 08:00", "沪A00002")
        w_jia = self.waybill(jia_dec, "2026-12-02 09:00")
        w_yi = self.waybill(yi_dec, "2026-12-03 09:00")
        w_nov = self.waybill(jia_nov, "2026-11-03 09:00")

        entry = SettlementService().compute_settlement("甲", "2026-12")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["运单数量"], 1)
        self.assertEqual(entry["出账票数"], 1)
        self.assertEqual(entry["运费总额"], "100.00元")
        self.assertEqual([d["运单ID"] for d in entry["运费明细"]], [w_jia["id"]])
        for detail in entry["运费明细"]:
            self.assertEqual(detail["实际承运商"], "甲")
            self.assertEqual(detail["结算周期"], "2026-12")
            self.assertEqual(detail["调度单号"], str(jia_dec["id"]))
        ids = [d["运单ID"] for d in entry["运费明细"]]
        self.assertNotIn(w_yi["id"], ids)
        self.assertNotIn(w_nov["id"], ids)

        receipt = SettlementService().get_receipt(entry["id"])
        self.assertEqual(receipt["本次列账票数"], 1)
        self.assertEqual(receipt["运费总额"], "100.00元")
        self.assertIn("CONT-", receipt["合同登记编号"])
        self.assertEqual(receipt["实际合同"]["承运商"], "甲")
        self.assertEqual(receipt["实际发车资料"][0]["实际承运商"], "甲")

    def test_receipt_links_dispatch_and_actual_dispatch(self):
        from app.services.settlement import SettlementService

        self.contract("甲", 100)
        dispatch = self.dispatch("甲", "D-JIA-12", "2026-12-02 08:00", "沪A88888")
        waybill = self.waybill(dispatch, "2026-12-02 09:00")

        svc = SettlementService()
        entry = svc.compute_settlement("甲", "2026-12")
        receipt = svc.get_receipt(entry["id"])
        self.assertEqual(receipt["出账票数"], 1)
        self.assertEqual(receipt["运费总额"], "100.00元")
        detail = receipt["运费明细"][0]
        self.assertEqual(detail["调度单号"], str(dispatch["id"]))
        self.assertEqual(detail["调度登记编号"], "D-JIA-12")
        self.assertEqual(detail["实际承运商"], "甲")
        self.assertEqual(detail["车辆编号"], "沪A88888")
        self.assertIn(waybill["id"], receipt["运单列表"])
        self.assertEqual(receipt["实际发车资料"][0]["调度单号"], str(dispatch["id"]))
        link = receipt["调度关联"][0]
        self.assertEqual(link["调度单号"], str(dispatch["id"]))
        self.assertEqual(link["电子运单"]["运单ID"], waybill["id"])
        self.assertEqual(link["实际发车资料"]["车辆编号"], "沪A88888")
        self.assertEqual(link["实际发车资料"]["发车时间"], "2026-12-02 08:00")

    def test_quoted_carrier_cannot_replace_actual_dispatcher(self):
        """报价/匹配承运商是乙，但实际下发是甲：必须归甲。"""
        from app.services.settlement import SettlementService

        self.contract("甲", 100)
        self.contract("乙", 200)
        dispatch = self.dispatch("甲", "D-JIA-12", "2026-12-02 08:00")
        self.waybill(dispatch, "2026-12-02 09:00")

        svc = SettlementService()
        jia = svc.compute_settlement("甲", "2026-12")
        yi = svc.compute_settlement("乙", "2026-12")
        self.assertEqual(jia["运单数量"], 1)
        self.assertEqual(jia["运费总额"], "100.00元")
        self.assertEqual(yi["运单数量"], 0)
        self.assertEqual(yi["运费总额"], "0.00元")

    def test_waybill_notes_do_not_override_dispatch_carrier(self):
        from app.services.waybill import WaybillService
        from app.services.settlement import SettlementService

        self.contract("甲", 100)
        dispatch = self.dispatch("甲", "D-JIA-12", "2026-12-02 08:00")
        waybill = self.waybill(dispatch, "2026-12-02 09:00")
        with self.store.edit("waybill"):
            for row in self.store.rows("waybill"):
                if row["id"] == waybill["id"]:
                    row["备注说明"] = "乙物流承运"
                    row["实际承运商"] = "乙"
        entry = SettlementService().compute_settlement("甲", "2026-12")
        self.assertEqual(entry["运费明细"][0]["实际承运商"], "甲")

    def test_month_comes_from_actual_loading_time(self):
        from app.services.settlement import SettlementService

        self.contract("甲", 100)
        dispatch = self.dispatch("甲", "D-JIA-12", "2026-11-30 23:00")
        waybill = self.waybill(dispatch, "2026-12-01 00:30")
        svc = SettlementService()
        dec = svc.compute_settlement("甲", "2026-12")
        nov = svc.compute_settlement("甲", "2026-11")
        self.assertEqual([d["运单ID"] for d in dec["运费明细"]], [waybill["id"]])
        self.assertEqual(nov["运单数量"], 0)

    def test_unattributed_waybill_goes_to_pending_not_current_carrier(self):
        from app.services.settlement import SettlementService

        self.contract("甲", 100)
        dispatch = self.dispatch("甲", "D-JIA-12", "2026-12-02 08:00")
        self.waybill(dispatch, "2026-12-02 09:00")
        orphan = self.waybill(None, "2026-12-28 09:00", dispatch_number="NO-SUCH-DISPATCH")

        svc = SettlementService()
        entry = svc.compute_settlement("甲", "2026-12")
        self.assertEqual(entry["运单数量"], 1)
        self.assertNotIn(
            orphan["id"], [d["运单ID"] for d in entry["运费明细"]]
        )
        pending = svc.pending_attribution()
        self.assertIn(orphan["id"], [p["运单ID"] for p in pending])
        self.assertTrue(any(p["待核原因"] for p in pending))

    # ── 场景二：同一笔月账入账票数两次变化 ────────────────────────────────

    def test_recompute_before_receipt_updates_same_bill_once(self):
        from app.services.settlement import SettlementService

        self.contract("甲", 100)
        first = self.dispatch("甲", "D-JIA-12A", "2026-12-02 08:00")
        w1 = self.waybill(first, "2026-12-02 09:00")
        svc = SettlementService()

        base = svc.compute_settlement("甲", "2026-12")
        self.assertEqual(base["结算单ID"] if "结算单ID" in base else base["id"], base["id"])
        self.assertEqual(base["运单数量"], 1)

        second = self.dispatch("甲", "D-JIA-12B", "2026-12-20 08:00", "沪A00002")
        w2 = self.waybill(second, "2026-12-20 09:00")
        updated = svc.compute_settlement("甲", "2026-12")

        # 尚未提交/生成正式回执：同一张月账重新核账，票数从 1 变 2，不产生重复账单。
        self.assertEqual(updated["id"], base["id"])
        self.assertEqual(updated["运单数量"], 2)
        self.assertEqual(updated["运费总额"], "200.00元")
        self.assertEqual(
            sorted(d["运单ID"] for d in updated["运费明细"]), sorted([w1["id"], w2["id"]])
        )
        bills = [
            r for r in self.store.rows("settlement")
            if (r.get("实际承运商") or r.get("负责人")) == "甲"
            and r.get("结算周期") == "2026-12"
            and r.get("status") != "已撤回"
        ]
        self.assertEqual(len(bills), 1)

    def test_action_on_stale_bill_uses_supplement(self):
        """直接对已出账的旧账单执行生成结算，不会把新票塞回旧回执。"""
        from app.services.settlement import SettlementService

        self.contract("甲", 100)
        d1 = self.dispatch("甲", "D-JIA-12A", "2026-12-02 08:00")
        w1 = self.waybill(d1, "2026-12-02 09:00")
        svc = SettlementService()
        base = svc.compute_settlement("甲", "2026-12")
        svc.run_action(base["id"], "生成结算")

        d2 = self.dispatch("甲", "D-JIA-12B", "2026-12-28 08:00", "沪A00002")
        w2 = self.waybill(d2, "2026-12-28 09:00")
        # compute 已经生成补录；此时再对旧账单执行生成结算，旧回执仍保持一票。
        supplement = svc.compute_settlement("甲", "2026-12")
        result, message = svc.run_action(base["id"], "生成结算")
        self.assertIsNotNone(result, message)
        self.assertEqual(result["id"], base["id"])
        receipt = svc.get_receipt(base["id"])
        self.assertEqual(receipt["本次列账运单"], [w1["id"]])
        self.assertEqual(svc.get_receipt(supplement["id"])["本次列账运单"], [w2["id"]])

    def test_action_regenerates_receipt_from_same_reconciliation(self):
        from app.services.settlement import SettlementService

        self.contract("甲", 100)
        dispatch = self.dispatch("甲", "D-JIA-12", "2026-12-02 08:00")
        waybill = self.waybill(dispatch, "2026-12-02 09:00")
        svc = SettlementService()
        entry = svc.compute_settlement("甲", "2026-12")

        # 生成结算前又有同月新票：提交动作使用的回执应包含最新票数和金额。
        late = self.dispatch("甲", "D-JIA-12B", "2026-12-21 08:00", "沪A00002")
        late_waybill = self.waybill(late, "2026-12-21 09:00")
        result, message = svc.run_action(entry["id"], "生成结算")
        self.assertIsNotNone(result, message)
        self.assertEqual(result["status"], "已确认")
        self.assertEqual(result["运单数量"], 2)
        receipt = svc.get_receipt(result["id"])
        self.assertEqual(receipt["出账票数"], 2)
        self.assertEqual(receipt["运费总额"], "200.00元")
        self.assertEqual(
            sorted(receipt["运单列表"]), sorted([waybill["id"], late_waybill["id"]])
        )
        # 动作返回的运费明细、金额、合同与随后取到的回执来自同一次核账。
        self.assertEqual(result["运费明细"], receipt["运费明细"])
        self.assertEqual(result["实际合同"], receipt["实际合同"])
        self.assertEqual(result["运费总额"], receipt["运费总额"])

    def test_late_waybill_after_receipt_goes_to_supplement_not_base(self):
        from app.services.settlement import SettlementService

        self.contract("甲", 100)
        dispatch = self.dispatch("甲", "D-JIA-12", "2026-12-02 08:00")
        w1 = self.waybill(dispatch, "2026-12-02 09:00")
        svc = SettlementService()
        base = svc.compute_settlement("甲", "2026-12")
        svc.run_action(base["id"], "生成结算")
        before = self.row_of("settlement", base["id"])

        late = self.dispatch("甲", "D-JIA-12B", "2026-12-28 08:00", "沪A00002")
        w2 = self.waybill(late, "2026-12-28 09:00")

        supplement = svc.compute_settlement("甲", "2026-12")
        self.assertNotEqual(supplement["id"], base["id"])
        self.assertEqual(supplement["批次类型"], "补录")
        self.assertEqual(supplement["运单数量"], 1)
        self.assertEqual([d["运单ID"] for d in supplement["运费明细"]], [w2["id"]])

        after = self.row_of("settlement", base["id"])
        self.assertEqual(after["运单数量"], before["运单数量"])
        self.assertEqual(after["运费总额"], "100.00元")
        self.assertEqual(after["status"], "已确认")
        base_receipt = svc.get_receipt(base["id"])
        self.assertEqual(base_receipt["运单列表"], [w1["id"]])
        self.assertEqual(base_receipt["本次列账运单"], [w1["id"]])

    def test_multiple_late_batches_stay_separable(self):
        """多次延迟核发各自成批，财务能凭回执编号区分每次列账。"""
        from app.services.settlement import SettlementService

        self.contract("甲", 100)
        d1 = self.dispatch("甲", "D-JIA-12A", "2026-12-02 08:00")
        w1 = self.waybill(d1, "2026-12-02 09:00")
        svc = SettlementService()
        base = svc.compute_settlement("甲", "2026-12")
        svc.run_action(base["id"], "生成结算")

        d2 = self.dispatch("甲", "D-JIA-12B", "2026-12-10 08:00", "沪A00002")
        w2 = self.waybill(d2, "2026-12-10 09:00")
        first_supp = svc.compute_settlement("甲", "2026-12")
        svc.run_action(first_supp["id"], "生成结算")

        d3 = self.dispatch("甲", "D-JIA-12C", "2026-12-20 08:00", "沪A00003")
        w3 = self.waybill(d3, "2026-12-20 09:00")
        second_supp = svc.compute_settlement("甲", "2026-12")
        svc.run_action(second_supp["id"], "生成结算")

        third = self.dispatch("甲", "D-JIA-12D", "2026-12-28 08:00", "沪A00004")
        w4 = self.waybill(third, "2026-12-28 09:00")
        third_supp = svc.compute_settlement("甲", "2026-12")

        bills = [
            r for r in self.store.rows("settlement")
            if (r.get("实际承运商") or r.get("负责人")) == "甲"
            and r.get("结算周期") == "2026-12"
            and r.get("status") != "已撤回"
        ]
        self.assertEqual(len(bills), 4)
        self.assertEqual(
            sorted(r.get("补录序号") for r in bills if r.get("补录")), [2, 3, 4]
        )
        self.assertEqual(self.row_of("settlement", base["id"])["运费总额"], "100.00元")
        self.assertEqual(
            [d["运单ID"] for d in self.row_of("settlement", first_supp["id"])["运费明细"]],
            [w2["id"]],
        )
        self.assertEqual(
            [d["运单ID"] for d in self.row_of("settlement", second_supp["id"])["运费明细"]],
            [w3["id"]],
        )
        expected = {w1["id"]: base["id"], w2["id"]: first_supp["id"],
                    w3["id"]: second_supp["id"], w4["id"]: third_supp["id"]}
        for waybill_id, bill_id in expected.items():
            receipt = svc.receipt_for_waybill(waybill_id)
            self.assertEqual(receipt["结算单ID"], bill_id)
            self.assertTrue(receipt["可支付"])

    def test_receipt_for_waybill_picks_bill_that_can_pay_it(self):
        from app.services.settlement import SettlementService

        self.contract("甲", 100)
        dispatch = self.dispatch("甲", "D-JIA-12", "2026-12-02 08:00")
        w1 = self.waybill(dispatch, "2026-12-02 09:00")
        svc = SettlementService()
        base = svc.compute_settlement("甲", "2026-12")
        svc.run_action(base["id"], "生成结算")

        late = self.dispatch("甲", "D-JIA-12B", "2026-12-30 08:00", "沪A00002")
        w2 = self.waybill(late, "2026-12-30 09:00")
        supplement = svc.compute_settlement("甲", "2026-12")

        base_receipt = svc.receipt_for_waybill(w1["id"])
        late_receipt = svc.receipt_for_waybill(w2["id"])
        self.assertEqual(base_receipt["结算单ID"], base["id"])
        self.assertEqual(late_receipt["结算单ID"], supplement["id"])
        self.assertTrue(late_receipt["可支付"])
        self.assertEqual(late_receipt["本次列账运单"], [w2["id"]])
        self.assertEqual(late_receipt["实际发车资料"][0]["调度登记编号"], "D-JIA-12B")
        self.assertIn(str(late["id"]), late_receipt["支付依据"] + str(late_receipt["实际发车资料"]))
        self.assertIn("依据", late_receipt)

    def test_supplement_receipt_marks_what_is_still_pending(self):
        """同月另有运单延迟核发：回执能区分本次列账票和仍待补入的费用。"""
        from app.services.settlement import SettlementService

        self.contract("甲", 100)
        d1 = self.dispatch("甲", "D-JIA-12A", "2026-12-02 08:00")
        w1 = self.waybill(d1, "2026-12-02 09:00")
        svc = SettlementService()
        first = svc.compute_settlement("甲", "2026-12")
        svc.run_action(first["id"], "生成结算")

        # 在结算单详情里，同月新核发的票应显示为“待补”，而本月账本次列账票不变。
        d2 = self.dispatch("甲", "D-JIA-12B", "2026-12-28 08:00", "沪A00002")
        w2 = self.waybill(d2, "2026-12-28 09:00")
        view = svc.get_entry(first["id"])
        self.assertEqual(view["本次列账运单"], [w1["id"]])
        self.assertEqual(view["待补运单ID"], [w2["id"]])
        self.assertEqual(view["待补票数"], 1)
        self.assertEqual(view["待补费用"], "100.00元")

        supplement = svc.compute_settlement("甲", "2026-12")
        receipt = svc.get_receipt(supplement["id"])
        self.assertEqual(receipt["本次列账运单"], [w2["id"]])
        self.assertEqual(receipt["待补运单ID"], [])
        self.assertEqual(receipt["待补票数"], 0)
        self.assertEqual(receipt["回执状态"], "待确认")
        self.assertEqual(receipt["批次类型"], "补录")

        base_receipt = svc.get_receipt(first["id"])
        self.assertEqual(base_receipt["本次列账运单"], [w1["id"]])
        self.assertEqual(base_receipt["回执状态"], "已出账")
        # 补录完成后，基础回执不再把这票当作未出账费用。
        self.assertEqual(base_receipt["待补票数"], 0)

    # ── 场景三：旧账重查与撤回 ────────────────────────────────────────────

    def test_legacy_bill_is_reconciled_from_actual_details(self):
        from app.services.settlement import SettlementService

        legacy = self.row_of("settlement", 1)
        self.assertEqual(legacy["负责人"], "快捷货运")
        self.assertFalse(legacy.get("运费明细"))
        svc = SettlementService()
        # 未出账的旧账不能直接支付，必须先按实际明细重查。
        self.assertFalse(svc.get_receipt(1)["可支付"])

        entry = svc.compute_settlement("快捷货运", "2026-10")
        self.assertIsNotNone(entry)
        # 旧账在原单据上按实际出账明细重查：同一账期仍然只有这一笔月账。
        self.assertEqual(entry["id"], 1)
        self.assertEqual(entry["运单数量"], 1)
        self.assertEqual(entry["运费总额"], "6000.00元")
        self.assertEqual(entry["运费明细"][0]["实际承运商"], "快捷货运")
        legacy_after = self.row_of("settlement", 1)
        self.assertEqual(legacy_after["运费总额"], "6000.00元")
        self.assertNotEqual(legacy_after.get("备录"), "18000元")
        receipt = svc.get_receipt(1)
        self.assertTrue(receipt["可支付"])
        self.assertEqual(receipt["本次列账运单"], [1])

        # 同承运商同周期再出现一份无明细的重复旧账时必须撤回，不能残留在待支付范围。
        with self.store.edit("settlement"):
            rows = self.store.rows("settlement")
            rows.append({
                "id": 98, "status": "待确认", "pending": True, "abnormal": False,
                "结算周期": "2026-10", "运单数量": 2, "运费总额": "12000元",
                "对账状态": "待对账", "登记编号": "SETT-0098",
                "负责人": "快捷货运", "生效版本": "v1", "备注说明": "重复旧账",
            })
        svc.compute_settlement("快捷货运", "2026-10")
        duplicate = self.row_of("settlement", 98)
        self.assertEqual(duplicate["status"], "已撤回")
        self.assertFalse(duplicate["pending"])
        payable_ids = [row["id"] for row in svc.payable_entries()]
        self.assertNotIn(98, payable_ids)
        self.assertIn(1, payable_ids)

    def test_legacy_reconciliation_keeps_waybills_off_current_carrier(self):
        from app.services.settlement import SettlementService

        # 一张旧运单能追到快捷货运，另一张只有未确认的调度单，另一张没有调度单。
        confirmed = self.dispatch("快捷货运", "D-OLD-OK", "2026-10-12 08:00")
        self.waybill(confirmed, "2026-10-12 09:00")
        revoked = self.dispatch("快捷货运", "D-OLD-REVOKED", "2026-10-13 08:00", "沪C00002")
        from app.services.dispatch import DispatchService
        DispatchService().run_action(revoked["id"], "撤回记录")
        w_draft = self.waybill(revoked, "2026-10-13 09:00")
        w_orphan = self.waybill(None, "2026-10-14 09:00", dispatch_number="MISSING")

        svc = SettlementService()
        entry = svc.compute_settlement("快捷货运", "2026-10")
        listed = [d["运单ID"] for d in entry["运费明细"]]
        self.assertNotIn(w_draft["id"], listed)
        self.assertNotIn(w_orphan["id"], listed)
        pending_ids = [p["运单ID"] for p in svc.pending_attribution()]
        self.assertIn(w_draft["id"], pending_ids)
        self.assertIn(w_orphan["id"], pending_ids)
        self.assertTrue(
            any("撤回" in p["待核原因"] for p in svc.pending_attribution())
        )

    def test_revoked_dispatch_moves_paid_ticket_to_pending(self):
        """已出账后实际调度被撤回：回执不再可付，票转入待核。"""
        from app.services.dispatch import DispatchService
        from app.services.settlement import SettlementService

        self.contract("甲", 100)
        dispatch = self.dispatch("甲", "D-JIA-12", "2026-12-02 08:00")
        waybill = self.waybill(dispatch, "2026-12-02 09:00")
        svc = SettlementService()
        entry = svc.compute_settlement("甲", "2026-12")
        svc.run_action(entry["id"], "生成结算")
        self.assertTrue(svc.get_receipt(entry["id"])["可支付"])

        DispatchService().run_action(dispatch["id"], "撤回记录")
        receipt = svc.get_receipt(entry["id"])
        self.assertFalse(receipt["可支付"])
        self.assertIn(waybill["id"], [d.get("运单ID") for d in receipt["待核运单"]])
        self.assertFalse(any(d["有效"] for d in receipt["明细核验"]))
        self.assertNotIn(entry["id"], [row["id"] for row in svc.payable_entries()])

    def test_revoked_waybill_is_flagged_in_receipt(self):
        from app.services.waybill import WaybillService
        from app.services.settlement import SettlementService

        self.contract("甲", 100)
        dispatch = self.dispatch("甲", "D-JIA-12", "2026-12-02 08:00")
        waybill = self.waybill(dispatch, "2026-12-02 09:00")
        svc = SettlementService()
        entry = svc.compute_settlement("甲", "2026-12")
        svc.run_action(entry["id"], "生成结算")
        WaybillService().run_action(waybill["id"], "撤回记录")
        receipt = svc.get_receipt(entry["id"])
        self.assertFalse(receipt["可支付"])
        self.assertIn(waybill["id"], [d.get("运单ID") for d in receipt["待核运单"]])

    def test_audit_detects_tampered_detail(self):
        from app.services.settlement import SettlementService

        self.contract("甲", 100)
        dispatch = self.dispatch("甲", "D-JIA-12", "2026-12-02 08:00")
        self.waybill(dispatch, "2026-12-02 09:00")
        svc = SettlementService()
        entry = svc.compute_settlement("甲", "2026-12")
        self.assertTrue(svc.audit_settlement(entry["id"])["一致"])

        with self.store.edit("settlement"):
            for row in self.store.rows("settlement"):
                if row["id"] == entry["id"]:
                    row["运费明细"][0]["实际承运商"] = "乙"
        audit = svc.audit_settlement(entry["id"])
        self.assertFalse(audit["一致"])
        self.assertTrue(audit["问题"])





    def test_withdraw_only_affects_target_bill(self):
        from app.services.settlement import SettlementService

        self.contract("甲", 100)
        self.contract("乙", 200)
        jia = self.dispatch("甲", "D-JIA-12", "2026-12-02 08:00")
        self.waybill(jia, "2026-12-02 09:00")
        yi = self.dispatch("乙", "D-YI-12", "2026-12-03 08:00", "沪B00001")
        self.waybill(yi, "2026-12-03 09:00")
        svc = SettlementService()
        jia_bill = svc.compute_settlement("甲", "2026-12")
        yi_bill = svc.compute_settlement("乙", "2026-12")
        svc.run_action(jia_bill["id"], "生成结算")
        svc.run_action(yi_bill["id"], "生成结算")
        svc.run_action(jia_bill["id"], "撤回记录")
        self.assertEqual(self.row_of("settlement", jia_bill["id"])["status"], "已撤回")
        self.assertEqual(self.row_of("settlement", yi_bill["id"])["status"], "已确认")
        self.assertNotIn(
            jia_bill["id"], [row["id"] for row in svc.payable_entries()]
        )
        self.assertIn(yi_bill["id"], [row["id"] for row in svc.payable_entries()])


if __name__ == "__main__":
    unittest.main()
