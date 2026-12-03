"""确定性业务测试：覆盖18个模块的创建、校验、跨模块联动和业务规则。"""
from __future__ import annotations

import importlib
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
import unittest


class TestServicesRealDB(unittest.TestCase):
    """每个测试方法使用独立临时数据库。"""

    @classmethod
    def setUpClass(cls):
        """Ensure store singleton is initialized with test DB path."""
        pass

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(self.tmp.name) / "test.sqlite3")
        os.environ["WORKBENCH_DB"] = db_path
        # Directly modify the existing singleton (services hold a reference to it)
        from app.store import store, _txn_ctx
        _txn_ctx.set(None)
        store.path = Path(db_path)
        store.path.parent.mkdir(parents=True, exist_ok=True)
        # Recreate the database with fresh seed data
        from contextlib import closing
        import json
        from app.seed import SEED_ROWS
        with closing(store.connect()) as db, db:
            db.execute("DROP TABLE IF EXISTS modules")
            db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )

    def tearDown(self):
        from app.store import _txn_ctx
        _txn_ctx.set(None)
        self.tmp.cleanup()

    # ── 单模块创建与校验 ──

    def test_shipment_create(self):
        from app.services.shipment import ShipmentService
        svc = ShipmentService()
        entry, missing = svc.create_entry({
            "货物品名": "水泥", "起运地": "南京", "目的地": "合肥",
            "要求到达日期": "2027-06-15",
        })
        self.assertEqual(missing, [])
        self.assertIsNotNone(entry)
        self.assertEqual(entry["status"], "草稿")

    def test_shipment_past_date(self):
        from app.services.shipment import ShipmentService
        svc = ShipmentService()
        entry, missing = svc.create_entry({
            "货物品名": "水泥", "起运地": "南京", "目的地": "合肥",
            "要求到达日期": "2020-01-01",
        })
        self.assertIsNone(entry)
        self.assertIn("今天", missing[0])

    def test_shipment_missing(self):
        from app.services.shipment import ShipmentService
        svc = ShipmentService()
        entry, missing = svc.create_entry({"货物品名": "水泥"})
        self.assertIsNone(entry)
        self.assertIn("起运地", missing)
        self.assertIn("目的地", missing)

    def test_carrier_create(self):
        from app.services.carrier import CarrierService
        svc = CarrierService()
        entry, missing = svc.create_entry({
            "公司名称": "极速物流", "运力规模": "1000", "信用评级": "A"
        })
        self.assertEqual(missing, [])
        self.assertIsNotNone(entry)
        self.assertEqual(entry["status"], "草稿")

    def test_carrier_bad_rating(self):
        from app.services.carrier import CarrierService
        svc = CarrierService()
        entry, missing = svc.create_entry({
            "公司名称": "差评物流", "运力规模": "500", "信用评级": "Z"
        })
        self.assertIsNone(entry)
        self.assertIn("信用评级", missing[0])

    def test_carrier_rating_score(self):
        from app.services.carrier import CarrierService
        svc = CarrierService()
        svc.create_entry({"公司名称": "快马", "运力规模": "200", "信用评级": "B"})
        svc.create_entry({"公司名称": "慢牛", "运力规模": "200", "信用评级": "C"})
        self.assertEqual(svc.get_rating_score("快马"), 80.0)
        self.assertEqual(svc.get_rating_score("慢牛"), 65.0)
        self.assertEqual(svc.get_rating_score("不存在"), 50.0)

    def test_bid_create(self):
        from app.services.carrier import CarrierService
        from app.services.bid import BidService
        CarrierService().create_entry({"公司名称": "快马", "运力规模": "200", "信用评级": "B"})
        svc = BidService()
        entry, missing = svc.create_entry({
            "承运商": "快马", "投标运单": "1", "报价金额": 5000.0, "承诺时效": "3"
        })
        self.assertEqual(missing, [])
        self.assertIsNotNone(entry)

    def test_bid_unknown_carrier(self):
        from app.services.bid import BidService
        svc = BidService()
        entry, missing = svc.create_entry({
            "承运商": "幽灵物流", "投标运单": "1", "报价金额": 5000.0, "承诺时效": "3"
        })
        self.assertIsNone(entry)
        self.assertIn("不存在", missing[0])

    def test_bid_bad_price(self):
        from app.services.carrier import CarrierService
        from app.services.bid import BidService
        CarrierService().create_entry({"公司名称": "快马", "运力规模": "200", "信用评级": "B"})
        svc = BidService()
        entry, missing = svc.create_entry({
            "承运商": "快马", "投标运单": "1", "报价金额": 0, "承诺时效": "3"
        })
        self.assertIsNone(entry)
        self.assertIn("报价金额", missing[0])

    def test_match_confirm(self):
        from app.services.match import MatchService
        from app.store import store
        svc = MatchService()
        entry, m = svc.create_entry({
            "推荐承运商": "快捷货运", "综合评分": "88.5", "报价排名": "1/2"
        })
        self.assertEqual(m, [])
        entry_id = entry["id"]
        result, msg = svc.run_action(entry_id, "确认匹配")
        self.assertIsNotNone(result)
        self.assertEqual(result["status"], "已确认")

    def test_dispatch_create(self):
        from app.services.dispatch import DispatchService
        svc = DispatchService()
        entry, missing = svc.create_entry({
            "承运商": "快捷货运", "分配运单": "1", "车辆编号": "沪A12345",
            "发车时间": "2026-12-01 08:00",
        })
        self.assertEqual(missing, [])
        self.assertIsNotNone(entry)

    def test_waybill_create(self):
        from app.services.waybill import WaybillService
        svc = WaybillService()
        entry, missing = svc.create_entry({
            "调度单号": "DISP-001", "实际装车时间": "2026-12-01 09:00",
            "预计到达": "2026-12-05 18:00",
        })
        self.assertEqual(missing, [])
        self.assertIsNotNone(entry)

    def test_tracking_create_last(self):
        from app.services.tracking import TrackingService
        svc = TrackingService()
        entry, _ = svc.create_entry({
            "关联运单": "1", "当前坐标": "南京", "到达时间": "2026-12-02 10:00"
        })
        self.assertEqual(entry["status"], "草稿")
        last = svc.get_last_tracking(1)
        self.assertIsNotNone(last)
        self.assertEqual(last["当前坐标"], "南京")

    def test_receipt_create(self):
        from app.services.receipt import ReceiptService
        svc = ReceiptService()
        entry, missing = svc.create_entry({
            "运单号": "1", "收货人": "张三", "签收时间": "2026-12-10 14:00"
        })
        self.assertEqual(missing, [])
        self.assertIsNotNone(entry)

    def test_incident_type_validation(self):
        from app.services.incident import IncidentService
        svc = IncidentService()
        entry, _ = svc.create_entry({
            "事件类型": "延误", "关联运单": "1", "发生时间": "2026-12-03 08:00"
        })
        self.assertIsNotNone(entry)

        entry, missing = svc.create_entry({
            "事件类型": "车祸", "关联运单": "1", "发生时间": "2026-12-03 08:00"
        })
        self.assertIsNone(entry)
        self.assertIn("事件类型", missing[0])

    def test_incident_count(self):
        from app.services.incident import IncidentService
        svc = IncidentService()
        svc.create_entry({"事件类型": "延误", "关联运单": "99", "发生时间": "2026-12-01 08:00"})
        svc.create_entry({"事件类型": "货损", "关联运单": "99", "发生时间": "2026-12-02 08:00"})
        self.assertEqual(svc.count_incidents(99), 2)

    def test_settlement_compute(self):
        from app.services.contract_ship import ContractShipService
        from app.services.dispatch import DispatchService
        from app.services.waybill import WaybillService
        from app.services.settlement import SettlementService
        ct_e, _ = ContractShipService().create_entry({
            "承运商": "快马", "合同期限": "2026-01至2026-12", "运费单价": "6000"
        })
        ContractShipService().run_action(ct_e["id"], "签订合同")
        dispatch, _ = DispatchService().create_entry({
            "承运商": "快马", "分配运单": "1", "车辆编号": "沪A00001",
            "发车时间": "2026-12-01 08:00",
        })
        DispatchService().run_action(dispatch["id"], "下发调度")
        wb_svc = WaybillService()
        for i in range(5):
            wb, _ = wb_svc.create_entry({
                "调度单号": str(dispatch["id"]), "实际装车时间": "2026-12-01 09:00",
                "预计到达": "2026-12-05 18:00",
            })
            wb_svc.run_action(wb["id"], "核发运单")
        result = SettlementService().compute_settlement("快马", "2026-12")
        self.assertIsNotNone(result)
        # 只应计入快马 2026-12 的 5 票，不能把种子数据里快捷货运 10 月的运单串进来。
        self.assertEqual(result["运单数量"], 5)
        self.assertIn("30000", str(result["运费总额"]))

    def test_rating_composite(self):
        from app.services.rating import RatingService
        svc = RatingService()
        svc.create_entry({"承运商": "快马", "准时率": "95.0", "完好率": "98.0"})
        score = svc.get_composite_score("快马")
        self.assertAlmostEqual(score, 91.5, places=1)

    def test_rating_out_of_range(self):
        from app.services.rating import RatingService
        svc = RatingService()
        entry, missing = svc.create_entry({
            "承运商": "某物流", "准时率": "120", "完好率": "95"
        })
        self.assertIsNone(entry)
        self.assertIn("准时率", missing[0])

    def test_route_lookup(self):
        from app.services.route import RouteService
        svc = RouteService()
        entry, _ = svc.create_entry({
            "起点城市": "北京", "终点城市": "天津", "标准里程": "120"
        })
        self.assertIsNotNone(entry)
        svc.run_action(entry["id"], "维护线路")
        info = svc.get_route_info("北京", "天津")
        self.assertIsNotNone(info)

    def test_cargo_audit(self):
        from app.services.cargo_audit import CargoAuditService
        svc = CargoAuditService()
        entry, _ = svc.create_entry({
            "运单号": "1", "品名对照": "一致", "数量核对": 100, "包装状况": "完好"
        })
        self.assertIsNotNone(entry)
        entry, missing = svc.create_entry({
            "运单号": "1", "品名对照": "一致", "数量核对": 100, "包装状况": "粉碎"
        })
        self.assertIsNone(entry)
        self.assertIn("包装状况", missing[0])
        entry, missing = svc.create_entry({
            "运单号": "1", "品名对照": "一致", "数量核对": 0
        })
        self.assertIsNone(entry)

    def test_insurance_premium(self):
        from app.services.insurance import InsuranceService
        svc = InsuranceService()
        self.assertEqual(svc.compute_premium(100000, 2.5), 250.0)
        self.assertEqual(svc.compute_premium(500000, 3.0), 1500.0)

    def test_insurance_create(self):
        from app.services.insurance import InsuranceService
        svc = InsuranceService()
        entry, _ = svc.create_entry({
            "运单号": "1", "货值金额": 500000, "保费费率": "2.5"
        })
        self.assertIsNotNone(entry)
        self.assertIn("INS-", entry["保单号"])

    def test_contract_ship(self):
        from app.services.contract_ship import ContractShipService
        svc = ContractShipService()
        entry, _ = svc.create_entry({
            "承运商": "快马", "合同期限": "2026-01至2027-12",
            "运费单价": "6500", "结算方式": "月结"
        })
        self.assertIsNotNone(entry)
        entry, missing = svc.create_entry({
            "承运商": "慢牛", "合同期限": "2026-01至2026-12",
            "运费单价": "5000", "结算方式": "周结"
        })
        self.assertIsNone(entry)
        self.assertIn("结算方式", missing[0])

    def test_contract_unit_price(self):
        from app.services.contract_ship import ContractShipService
        svc = ContractShipService()
        entry, _ = svc.create_entry({
            "承运商": "快马", "合同期限": "2026-01至2027-12", "运费单价": "6500"
        })
        eid = entry["id"]
        svc.run_action(eid, "签订合同")
        price = svc.get_unit_price("快马")
        self.assertEqual(price, 6500.0)

    def test_return_goods(self):
        from app.services.return_goods import ReturnGoodsService
        svc = ReturnGoodsService()
        entry, _ = svc.create_entry({
            "原运单号": "1", "退货原因": "运输损坏", "退货数量": 5
        })
        self.assertIsNotNone(entry)
        entry, missing = svc.create_entry({
            "原运单号": "1", "退货原因": "不想要了", "退货数量": 5
        })
        self.assertIsNone(entry)

    def test_performance_evaluate(self):
        from app.services.rating import RatingService
        from app.services.performance import PerformanceService
        RatingService().create_entry({"承运商": "快马", "准时率": "95.0", "完好率": "98.0"})
        result = PerformanceService().evaluate_carrier("快马", "2026-Q3")
        self.assertIsNotNone(result)
        self.assertGreaterEqual(result["综合得分"], 80)

    def test_urge_auto_count(self):
        from app.services.urge import UrgeService
        svc = UrgeService()
        e1, _ = svc.create_entry({"被催运单": "99", "催办原因": "超时未发车"})
        self.assertEqual(e1["催办次数"], "1")
        e2, _ = svc.create_entry({"被催运单": "99", "催办原因": "在途延迟"})
        self.assertEqual(e2["催办次数"], "2")

    def test_urge_invalid_reason(self):
        from app.services.urge import UrgeService
        svc = UrgeService()
        entry, missing = svc.create_entry({
            "被催运单": "1", "催办原因": "心情不好"
        })
        self.assertIsNone(entry)

    # ── 跨模块业务流程 ──

    def test_full_bidding_workflow(self):
        from app.services.shipment import ShipmentService
        from app.services.carrier import CarrierService
        from app.services.bid import BidService
        from app.services.match import MatchService
        from app.services.dispatch import DispatchService
        from app.services.rating import RatingService
        from app.services.receipt import ReceiptService
        from app.store import store

        ship_svc = ShipmentService()
        shipment, _ = ship_svc.create_entry({
            "货物品名": "钢材", "起运地": "上海", "目的地": "武汉", "要求到达日期": "2027-06-15"
        })
        ship_svc.run_action(shipment["id"], "发布需求")

        carrier_svc = CarrierService()
        carrier_svc.create_entry({"公司名称": "顺达物流", "运力规模": "500", "信用评级": "A"})
        carrier_svc.create_entry({"公司名称": "快捷货运", "运力规模": "300", "信用评级": "B"})

        RatingService().create_entry({"承运商": "顺达物流", "准时率": "95.0", "完好率": "98.0"})
        RatingService().create_entry({"承运商": "快捷货运", "准时率": "88.0", "完好率": "92.0"})

        bid_svc = BidService()
        bid1, _ = bid_svc.create_entry({
            "承运商": "顺达物流", "投标运单": str(shipment["id"]),
            "报价金额": 10000.0, "承诺时效": "5",
        })
        bid_svc.run_action(bid1["id"], "提交报价")
        bid2, _ = bid_svc.create_entry({
            "承运商": "快捷货运", "投标运单": str(shipment["id"]),
            "报价金额": 8500.0, "承诺时效": "4",
        })
        bid_svc.run_action(bid2["id"], "提交报价")

        match_result = MatchService().run_matching(shipment["id"])
        self.assertIsNotNone(match_result)
        self.assertGreater(match_result["综合评分"], 0)
        MatchService().run_action(match_result["id"], "确认匹配")

        disp, _ = DispatchService().create_entry({
            "承运商": match_result["推荐承运商"],
            "分配运单": str(shipment["id"]),
            "车辆编号": "沪A12345",
            "发车时间": "2026-12-01 08:00",
        })
        DispatchService().run_action(disp["id"], "下发调度")

        waybill_rows = store.rows("waybill")
        self.assertGreater(len(waybill_rows), 0)

    def test_carrier_rating_affects_matching(self):
        from app.services.shipment import ShipmentService
        from app.services.carrier import CarrierService
        from app.services.bid import BidService
        from app.services.match import MatchService
        from app.services.rating import RatingService

        CarrierService().create_entry({"公司名称": "A级物流", "运力规模": "500", "信用评级": "A"})
        CarrierService().create_entry({"公司名称": "D级物流", "运力规模": "500", "信用评级": "D"})
        RatingService().create_entry({"承运商": "A级物流", "准时率": "95.0", "完好率": "98.0"})
        RatingService().create_entry({"承运商": "D级物流", "准时率": "60.0", "完好率": "70.0"})

        shipment, _ = ShipmentService().create_entry({
            "货物品名": "建材", "起运地": "杭州", "目的地": "南京", "要求到达日期": "2027-06-15"
        })

        bid_svc = BidService()
        bid1, _ = bid_svc.create_entry({
            "承运商": "A级物流", "投标运单": str(shipment["id"]),
            "报价金额": 5000.0, "承诺时效": "3",
        })
        bid_svc.run_action(bid1["id"], "提交报价")
        bid2, _ = bid_svc.create_entry({
            "承运商": "D级物流", "投标运单": str(shipment["id"]),
            "报价金额": 5000.0, "承诺时效": "3",
        })
        bid_svc.run_action(bid2["id"], "提交报价")

        result = MatchService().run_matching(shipment["id"])
        self.assertIsNotNone(result)
        self.assertEqual(result["推荐承运商"], "A级物流")

    def test_settlement_calculation(self):
        from app.services.contract_ship import ContractShipService
        from app.services.dispatch import DispatchService
        from app.services.waybill import WaybillService
        from app.services.settlement import SettlementService

        ct_e, _ = ContractShipService().create_entry({
            "承运商": "快马", "合同期限": "2026全年", "运费单价": "6000"
        })
        ContractShipService().run_action(ct_e["id"], "签订合同")
        dispatch, _ = DispatchService().create_entry({
            "承运商": "快马", "分配运单": "1", "车辆编号": "沪A00002",
            "发车时间": "2026-12-01 08:00",
        })
        DispatchService().run_action(dispatch["id"], "下发调度")
        wb_svc = WaybillService()
        for i in range(5):
            wb, _ = wb_svc.create_entry({
                "调度单号": str(dispatch["id"]), "实际装车时间": "2026-12-01 09:00",
                "预计到达": "2026-12-05 18:00",
            })
            wb_svc.run_action(wb["id"], "核发运单")
        result = SettlementService().compute_settlement("快马", "2026-12")
        self.assertIsNotNone(result)
        # 只应计入快马 2026-12 的 5 票，不能把种子数据里快捷货运 10 月的运单串进来。
        self.assertEqual(result["运单数量"], 5)
        self.assertIn("30000", str(result["运费总额"]))

    def test_incident_marks_abnormal(self):
        from app.services.waybill import WaybillService
        from app.services.incident import IncidentService
        from app.store import store

        wb, _ = WaybillService().create_entry({
            "调度单号": "D-001", "实际装车时间": "2026-12-01 09:00",
            "预计到达": "2026-12-05 18:00",
        })
        inc, _ = IncidentService().create_entry({
            "事件类型": "货损", "关联运单": str(wb["id"]),
            "发生时间": "2026-12-03 10:00",
        })
        IncidentService().run_action(inc["id"], "提交事件")
        wb_after = store.find("waybill", wb["id"])
        self.assertTrue(wb_after.get("abnormal"))

    def test_tracking_updates_eta(self):
        from app.services.waybill import WaybillService
        from app.services.tracking import TrackingService
        from app.store import store

        wb, _ = WaybillService().create_entry({
            "调度单号": "D-001", "实际装车时间": "2026-12-01 09:00",
            "预计到达": "2026-12-05 18:00",
        })
        tr, _ = TrackingService().create_entry({
            "关联运单": str(wb["id"]), "当前坐标": "服务区A",
            "到达时间": "2026-12-03 14:00",
        })
        TrackingService().run_action(tr["id"], "上报位置")
        wb_after = store.find("waybill", wb["id"])
        self.assertNotEqual(wb_after["预计到达"], "2026-12-05 18:00")

    def test_return_marks_abnormal(self):
        from app.services.waybill import WaybillService
        from app.services.return_goods import ReturnGoodsService
        from app.store import store

        wb, _ = WaybillService().create_entry({
            "调度单号": "D-001", "实际装车时间": "2026-12-01 09:00",
            "预计到达": "2026-12-05 18:00",
        })
        ret, _ = ReturnGoodsService().create_entry({
            "原运单号": str(wb["id"]), "退货原因": "质量问题", "退货数量": 3,
        })
        ReturnGoodsService().run_action(ret["id"], "处理退货")
        wb_after = store.find("waybill", wb["id"])
        self.assertTrue(wb_after.get("abnormal"))

    def test_shipment_status_flow(self):
        from app.services.shipment import ShipmentService
        svc = ShipmentService()
        entry, _ = svc.create_entry({
            "货物品名": "水泥", "起运地": "南京", "目的地": "合肥",
            "要求到达日期": "2027-06-15",
        })
        self.assertEqual(entry["status"], "草稿")
        eid = entry["id"]
        svc.run_action(eid, "提交确认")
        entry2 = svc.get_entry(eid)
        self.assertIsNotNone(entry2)
        self.assertEqual(entry2["status"], "待确认")
        svc.run_action(eid, "发布需求")
        entry3 = svc.get_entry(eid)
        self.assertIsNotNone(entry3)
        self.assertEqual(entry3["status"], "已确认")
        svc.run_action(eid, "撤回记录")
        entry4 = svc.get_entry(eid)
        self.assertIsNotNone(entry4)
        self.assertEqual(entry4["status"], "已撤回")

    def test_discoverable_actions(self):
        from app.services.shipment import ShipmentService
        from app.services.carrier import CarrierService
        from app.services.bid import BidService
        from app.services.match import MatchService
        from app.services.dispatch import DispatchService
        from app.services.waybill import WaybillService
        from app.services.tracking import TrackingService
        from app.services.receipt import ReceiptService
        from app.services.incident import IncidentService
        from app.services.settlement import SettlementService
        from app.services.rating import RatingService
        from app.services.route import RouteService
        from app.services.cargo_audit import CargoAuditService
        from app.services.insurance import InsuranceService
        from app.services.contract_ship import ContractShipService
        from app.services.return_goods import ReturnGoodsService
        from app.services.performance import PerformanceService
        from app.services.urge import UrgeService

        services = [
            ShipmentService(), CarrierService(), BidService(), MatchService(),
            DispatchService(), WaybillService(), TrackingService(), ReceiptService(),
            IncidentService(), SettlementService(), RatingService(), RouteService(),
            CargoAuditService(), InsuranceService(), ContractShipService(),
            ReturnGoodsService(), PerformanceService(), UrgeService(),
        ]
        for svc in services:
            self.assertTrue(hasattr(svc, "ACTION_RULES"))
            self.assertTrue(hasattr(svc, "LIST_FIELDS"))
            self.assertTrue(len(svc.LIST_FIELDS) > 3)