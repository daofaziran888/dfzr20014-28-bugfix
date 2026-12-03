"""运费结算领域服务。

结算的归属链只有一条：

    电子运单 --调度单号--> 调度单 --承运商--> 实际下发承运商

报价承运商、匹配推荐承运商、合同抬头或运单备注都不能替代实际发车方。运单所属
月份按电子运单的实际装车时间确定，缺失时才回退到调度单的发车时间。

一次核账会把「实际合同、合同单价、运单明细、运费总额、回执」作为同一份快照写
入结算单。未确认的月账可以重新核账（仍只包含同一承运商、同一月份的有效运单）；
月账确认后再核发的新运单只会进入补录批次，不会改动已出账的金额和运单列表，也
不会重复计入其他承运商或其他月份。
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import re
from typing import Any

from app.services.base import BaseModuleService
from app.services.contract_ship import ContractShipService
from app.store import store


_PERIOD_RE = re.compile(r"(\d{4})\s*[-/年.]?\s*(\d{1,2})")
_AMOUNT_RE = re.compile(r"-?\d+(?:\.\d+)?")
_MONTH_VALUE_RE = re.compile(r"^\d{4}-\d{2}$")


def normalize_period(period: Any) -> str:
    """把 2026-12 / 2026-12-01 / 2026年12月 / 202612 统一为 YYYY-MM。"""
    text = str(period or "").strip()
    match = _PERIOD_RE.search(text)
    if not match:
        return text
    year, month = int(match.group(1)), int(match.group(2))
    if not 1 <= month <= 12:
        return text
    return f"{year:04d}-{month:02d}"


def parse_amount(value: Any) -> float:
    text = str(value if value is not None else "0").replace(",", "")
    match = _AMOUNT_RE.search(text)
    if not match:
        return 0.0
    try:
        return float(match.group())
    except (TypeError, ValueError):
        return 0.0


def format_amount(value: Any) -> str:
    return f"{round(parse_amount(value), 2):.2f}元"


def _detail_id(detail: dict[str, Any]) -> str:
    return str(detail.get("运单ID", detail.get("id", "")))


class SettlementService(BaseModuleService):
    MODULE = "settlement"
    ENTITY = "结算单"
    OPERATION_TERM = "生成结算"
    ACTION_HOLD = None
    LIST_FIELDS = ["结算周期", "运单数量", "运费总额", "对账状态", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["结算周期", "运单数量", "运费总额"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"生成结算": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ── 归属解析 ──────────────────────────────────────────────────────────

    @staticmethod
    def _dispatch_index() -> tuple[dict[str, dict], dict[str, list[dict]]]:
        by_id: dict[str, dict] = {}
        by_code: dict[str, list[dict]] = {}
        for dispatch in store.rows("dispatch"):
            by_id[str(dispatch.get("id", ""))] = dispatch
            code = str(dispatch.get("登记编号") or "").strip()
            if code:
                by_code.setdefault(code, []).append(dispatch)
        return by_id, by_code

    @staticmethod
    def _resolve_dispatch(
        waybill: dict[str, Any],
        by_id: dict[str, dict],
        by_code: dict[str, list[dict]],
    ) -> tuple[dict | None, str | None]:
        number = str(waybill.get("调度单号") or "").strip()
        if not number:
            return None, "运单缺少调度单号"
        if number in by_id:
            return by_id[number], None
        matches = by_code.get(number) or []
        if len(matches) == 1:
            return matches[0], None
        if len(matches) > 1:
            return None, f"调度单号{number}对应多条调度记录"
        return None, f"调度单号{number}没有对应的实际发车记录"

    @classmethod
    def attribute_waybill(
        cls,
        waybill: dict[str, Any],
        by_id: dict[str, dict] | None = None,
        by_code: dict[str, list[dict]] | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """把有效运单追到实际下发承运商和月份。

        返回 (归属信息, 待核原因)。无法追到实际调度单的运单不会归入任何承运商，
        而是进入待核列表。
        """
        if by_id is None or by_code is None:
            by_id, by_code = cls._dispatch_index()
        dispatch, reason = cls._resolve_dispatch(waybill, by_id, by_code)
        if dispatch is None:
            return None, reason

        dispatch_status = str(dispatch.get("status") or "")
        dispatch_label = dispatch.get("登记编号") or dispatch.get("id")
        if dispatch_status == "已撤回":
            return None, f"调度单{dispatch_label}已撤回，不能作为实际发车依据"
        if dispatch_status != "已确认":
            return None, f"调度单{dispatch_label}尚未完成下发，不能作为实际发车依据"

        carrier = str(dispatch.get("承运商") or "").strip()
        if not carrier:
            return None, f"调度单{dispatch.get('登记编号') or dispatch.get('id')}缺少实际承运商"

        loading = waybill.get("实际装车时间")
        departure = dispatch.get("发车时间")
        period = normalize_period(loading if loading not in (None, "") else departure)
        if not _MONTH_VALUE_RE.match(period):
            return None, "无法从实际装车时间或发车时间确定运单所属月份"

        declared = str(waybill.get("实际承运商") or waybill.get("承运商") or "").strip()
        return {
            "运单": waybill,
            "调度单": dispatch,
            "实际承运商": carrier,
            "结算周期": period,
            "申报承运商": declared,
            "承运商一致": (not declared) or declared == carrier,
        }, None

    @classmethod
    def _all_attributions(cls) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        by_id, by_code = cls._dispatch_index()
        attributed: list[dict[str, Any]] = []
        unattributed: list[dict[str, Any]] = []
        for waybill in store.rows("waybill"):
            if waybill.get("status") != "已确认":
                continue
            attribution, reason = cls.attribute_waybill(waybill, by_id, by_code)
            if attribution is None:
                unattributed.append({
                    "id": waybill.get("id"),
                    "运单ID": waybill.get("id"),
                    "运单号": str(waybill.get("id", "")),
                    "运单登记编号": waybill.get("登记编号", ""),
                    "调度单号": waybill.get("调度单号", ""),
                    "实际装车时间": waybill.get("实际装车时间", ""),
                    "运单状态": waybill.get("status", ""),
                    "待核原因": reason or "无法确认归属",
                    "原因": reason or "无法确认归属",
                })
            else:
                attributed.append(attribution)
        return attributed, unattributed

    @staticmethod
    def _contract_for(carrier: str, period: str) -> dict[str, Any] | None:
        contract_svc = ContractShipService()
        contract = contract_svc.find_contract(carrier, period)
        if contract is not None:
            return contract
        rows = [
            row for row in store.rows("contract_ship")
            if row.get("承运商") == carrier
        ]
        # 没有已确认的适用合同时，允许使用该承运商仍在流程中的合同；期限能解析
        # 时必须覆盖该月，期限无法解析（如“2026全年”）时按年份兜底。
        covering = [row for row in rows if contract_svc.covers_period(row, period)]
        if covering:
            return max(covering, key=lambda row: int(row.get("id", 0)))
        year = str(period)[:4]
        unparseable = [
            row for row in rows
            if not contract_svc._periods_in(row.get("合同期限"))
            and (
                year in str(row.get("合同期限") or "")
                or not re.search(r"\d{4}", str(row.get("合同期限") or ""))
            )
        ]
        return max(unparseable, key=lambda row: int(row.get("id", 0))) if unparseable else None

    @staticmethod
    def _contract_no(contract: dict[str, Any]) -> str:
        number = str(contract.get("登记编号") or "").strip()
        if number:
            return number
        cid = contract.get("id")
        return f"CONT-{int(cid):04d}" if isinstance(cid, int) or str(cid).isdigit() else ""

    @classmethod
    def _detail(cls, attribution: dict[str, Any], contract: dict[str, Any]) -> dict[str, Any]:
        waybill = attribution["运单"]
        dispatch = attribution["调度单"]
        carrier = attribution["实际承运商"]
        period = attribution["结算周期"]
        price = parse_amount(contract.get("运费单价"))
        dispatch_no = str(waybill.get("调度单号") or dispatch.get("id") or "")
        dispatch_code = str(dispatch.get("登记编号") or "")
        waybill_code = str(waybill.get("登记编号") or waybill.get("id") or "")
        vehicle = str(dispatch.get("车辆编号") or "未登记")
        departure = str(dispatch.get("发车时间") or "未登记")
        loading = str(waybill.get("实际装车时间") or "未登记")
        contract_no = cls._contract_no(contract) or str(contract.get("id") or "")
        basis = (
            f"电子运单{waybill_code}经调度单{dispatch_code or dispatch_no}实际下发，"
            f"承运商{carrier}，车辆{vehicle}，发车时间{departure}；"
            f"运单实际装车时间{loading}，归属{period}；"
            f"适用合同{contract_no}，单价{format_amount(price)}"
        )
        return {
            "id": waybill.get("id"),
            "运单ID": waybill.get("id"),
            "运单号": str(waybill.get("id", "")),
            "运单编号": str(waybill.get("id", "")),
            "运单登记编号": waybill_code,
            "运单状态": str(waybill.get("status") or ""),
            "调度单号": dispatch_no,
            "调度登记编号": dispatch_code,
            "调度单ID": dispatch.get("id"),
            "调度状态": str(dispatch.get("status") or ""),
            "实际承运商": carrier,
            "承运商": carrier,
            "申报承运商": str(attribution.get("申报承运商") or ""),
            "车辆编号": str(dispatch.get("车辆编号") or ""),
            "发车时间": str(dispatch.get("发车时间") or ""),
            "实际装车时间": str(waybill.get("实际装车时间") or ""),
            "预计到达": str(waybill.get("预计到达") or ""),
            "结算周期": period,
            "月份": period,
            "合同登记编号": contract_no,
            "合同编号": contract.get("id"),
            "合同期限": str(contract.get("合同期限") or ""),
            "合同单价": format_amount(price),
            "单价": price,
            "运费": format_amount(price),
            "金额": format_amount(price),
            "金额数值": round(price, 2),
            "依据": basis,
        }

    @staticmethod
    def _actual_dispatch(detail: dict[str, Any]) -> dict[str, Any]:
        return {
            "调度单号": str(detail.get("调度单号") or ""),
            "调度登记编号": str(detail.get("调度登记编号") or ""),
            "实际承运商": str(detail.get("实际承运商") or ""),
            "车辆编号": str(detail.get("车辆编号") or ""),
            "发车时间": str(detail.get("发车时间") or ""),
            "运单ID": detail.get("运单ID"),
            "运单号": str(detail.get("运单号") or detail.get("运单ID") or ""),
            "电子运单号": str(detail.get("运单号") or detail.get("运单ID") or ""),
            "运单登记编号": str(detail.get("运单登记编号") or ""),
            "实际装车时间": str(detail.get("实际装车时间") or ""),
            "依据": str(detail.get("依据") or ""),
        }

    @classmethod
    def _receipt(
        cls,
        *,
        carrier: str,
        period: str,
        details: list[dict[str, Any]],
        contract: dict[str, Any],
        receipt_no: str,
        settlement_id: int,
        pending_details: list[dict[str, Any]],
        unverified: list[dict[str, Any]],
        batch_kind: str,
        generated_at: str,
    ) -> dict[str, Any]:
        amount = round(sum(d.get("单价", 0.0) for d in details), 2)
        return {
            "回执编号": receipt_no,
            "结算单ID": settlement_id,
            "结算单登记编号": f"SETT-{settlement_id:04d}",
            "承运商": carrier,
            "实际承运商": carrier,
            "结算周期": period,
            "月份": period,
            "账单键": f"{carrier}|{period}",
            "批次类型": batch_kind,
            "运单数量": len(details),
            "出账票数": len(details),
            "运费总额": format_amount(amount),
            "运费总额数值": amount,
            "本次列账运单": [d.get("运单ID") for d in details],
            "本次列账票数": len(details),
            "出账票数": len(details),
            "运费明细": details,
            "运费明细回执": details,
            "运单列表": [d.get("运单ID") for d in details],
            "实际发车资料": [cls._actual_dispatch(d) for d in details],
            # 按调度号把每份电子运单和实际发车资料钉在一起，供财务逐票核对。
            "调度关联": [
                {
                    "调度单号": d.get("调度单号", ""),
                    "调度登记编号": d.get("调度登记编号", ""),
                    "电子运单": {
                        "运单ID": d.get("运单ID"),
                        "运单号": d.get("运单号", ""),
                        "运单登记编号": d.get("运单登记编号", ""),
                        "实际装车时间": d.get("实际装车时间", ""),
                        "结算周期": d.get("结算周期", ""),
                    },
                    "实际发车资料": cls._actual_dispatch(d),
                    "运费金额": d.get("运费", d.get("金额", "")),
                    "依据": d.get("依据", ""),
                }
                for d in details
            ],
            "本次列账费用": format_amount(amount),
            "待补运单": pending_details,
            "待补运单ID": [d.get("运单ID") for d in pending_details],
            "待补票数": len(pending_details),
            "待补费用": format_amount(sum(d.get("单价", 0.0) for d in pending_details)),
            "待核运单": unverified,
            "待核票数": len(unverified),
            "合同": deepcopy(contract),
            "实际合同": deepcopy(contract),
            "合同登记编号": cls._contract_no(contract),
            "合同单价": contract.get("运费单价") or "",
            "核账时间": generated_at,
            "依据": (
                f"{carrier}在{period}实际下发并已确认核发的运单{len(details)}票，"
                f"适用合同{cls._contract_no(contract) or contract.get('id')}"
                f"（{contract.get('合同期限') or '期限未登记'}），单价"
                f"{contract.get('运费单价') or '0'}，合计{format_amount(amount)}"
            ),
        }

    @staticmethod
    def _entry_receipt_no(entry_id: int, batch_no: int = 0) -> str:
        suffix = f"-{batch_no:02d}" if batch_no else ""
        return f"RCPT-{entry_id:04d}{suffix}"

    @classmethod
    def _apply_receipt(
        cls,
        entry: dict[str, Any],
        *,
        carrier: str,
        period: str,
        details: list[dict[str, Any]],
        contract: dict[str, Any],
        pending_details: list[dict[str, Any]],
        unverified: list[dict[str, Any]],
        batch_kind: str,
        batch_no: int = 0,
    ) -> dict[str, Any]:
        amount = round(sum(d.get("单价", 0.0) for d in details), 2)
        generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        receipt = cls._receipt(
            carrier=carrier,
            period=period,
            details=details,
            contract=contract,
            receipt_no=cls._entry_receipt_no(int(entry["id"]), batch_no),
            settlement_id=int(entry["id"]),
            pending_details=pending_details,
            unverified=unverified,
            batch_kind=batch_kind,
            generated_at=generated_at,
        )
        previous = entry.get("回执")
        if previous:
            history = list(entry.get("回执历史") or [])
            history.append({**deepcopy(previous), "已取代": True})
            entry["回执历史"] = history[-20:]

        entry.update({
            "结算周期": period,
            "运单数量": len(details),
            "运费总额": format_amount(amount),
            "运费总额数值": amount,
            "对账状态": "已对账" if details else "待对账",
            "负责人": carrier,
            "承运商": carrier,
            "实际承运商": carrier,
            "结算月份": period,
            "月份": period,
            "账单键": f"{carrier}|{period}",
            "批次类型": batch_kind,
            "补录": batch_kind == "补录",
            "运费明细": details,
            "本次列账运单": [d.get("运单ID") for d in details],
            "本次列账票数": len(details),
            "出账票数": len(details),
            "运单列表": [d.get("运单ID") for d in details],
            "本次列账费用": format_amount(amount),
            "待补运单": pending_details,
            "待补运单ID": [d.get("运单ID") for d in pending_details],
            "待补票数": len(pending_details),
            "待补费用": format_amount(sum(d.get("单价", 0.0) for d in pending_details)),
            "待核运单": unverified,
            "待核票数": len(unverified),
            "合同": deepcopy(contract),
            "实际合同": deepcopy(contract),
            "合同登记编号": cls._contract_no(contract),
            "合同单价": contract.get("运费单价") or "",
            "回执编号": receipt["回执编号"],
            "回执": receipt,
            "运费明细回执": details,
            "核账时间": generated_at,
            "备注说明": (
                f"承运商{carrier}周期{period}{batch_kind}结算，"
                f"列账{len(details)}票，合同{cls._contract_no(contract) or contract.get('id')}"
            ),
        })
        return entry

    @staticmethod
    def _same_bill(row: dict[str, Any], carrier: str, period: str) -> bool:
        if row.get("账单键"):
            return row.get("账单键") == f"{carrier}|{period}"
        return (
            str(row.get("负责人") or "") == carrier
            and normalize_period(row.get("结算周期")) == period
        )

    @staticmethod
    def _covered_ids(rows: list[dict[str, Any]]) -> set[str]:
        covered: set[str] = set()
        for row in rows:
            if row.get("status") == "已撤回":
                continue
            for detail in row.get("运费明细") or []:
                covered.add(_detail_id(detail))
        return covered

    @classmethod
    def _detail_issues(cls, details: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """按当前调度资料复核已出账明细，无法归属的票要转入待核而不是继续挂账。"""
        by_id, by_code = cls._dispatch_index()
        issues: list[dict[str, Any]] = []
        for detail in details:
            waybill = store.find("waybill", detail.get("运单ID"))
            if waybill is None:
                issues.append({**detail, "待核原因": "运单不存在或已归档"})
                continue
            if waybill.get("status") != "已确认":
                issues.append({
                    **detail,
                    "待核原因": f"运单状态为{waybill.get('status') or '未知'}，不是有效核发票",
                })
                continue
            attribution, reason = cls.attribute_waybill(waybill, by_id, by_code)
            if attribution is None:
                issues.append({**detail, "待核原因": reason or "无法确认归属"})
                continue
            if attribution["实际承运商"] != (detail.get("实际承运商") or ""):
                issues.append({
                    **detail,
                    "待核原因": (
                        f"实际下发承运商为{attribution['实际承运商']}，"
                        f"与出账时的{detail.get('实际承运商')}不一致"
                    ),
                })
                continue
            if attribution["结算周期"] != detail.get("结算周期"):
                issues.append({
                    **detail,
                    "待核原因": (
                        f"实际装车月份为{attribution['结算周期']}，"
                        f"与出账时的{detail.get('结算周期')}不一致"
                    ),
                })
        return issues

    @staticmethod
    def _withdraw(entry: dict[str, Any], new_id: int, reason: str) -> None:
        entry["status"] = "已撤回"
        entry["pending"] = False
        entry["abnormal"] = True
        entry["对账状态"] = "已撤回"
        entry["superseded_by"] = new_id
        entry["备注说明"] = reason

    # ── 核对逻辑（必须在 store.edit 事务内调用） ───────────────────────────

    def _reconcile(self, carrier: str, month: str, anchor: dict | None = None) -> dict[str, Any] | None:
        rows = store.rows(self.MODULE)
        contract = self._contract_for(carrier, month)
        if contract is None:
            return None

        attributed, unverified = self._all_attributions()
        target = [
            item for item in attributed
            if item["实际承运商"] == carrier and item["结算周期"] == month
        ]
        target.sort(key=lambda item: int(item["运单"].get("id", 0)))
        target_ids = {str(item["运单"].get("id")) for item in target}

        def active_bills() -> list[dict[str, Any]]:
            return [
                row for row in rows
                if row.get("status") != "已撤回" and self._same_bill(row, carrier, month)
            ]

        # 同承运商同周期、没有实际出账明细的旧账不能继续待支付。尚未出账的草稿
        # 旧账保留一条作为重新核账的对象（财务看到的还是同一张月账），其余撤回。
        next_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
        current = active_bills()
        stale = [
            row for row in current
            if not (row.get("运费明细") and row.get("回执"))
        ]
        has_real_bill = len(stale) < len(current)
        reusable = [
            row for row in stale
            if not has_real_bill and row.get("status") in ("草稿", "待确认")
        ]
        reuse = min(reusable, key=lambda r: int(r.get("id", 0))) if reusable else None
        target_id = int(reuse.get("id", 0)) if reuse is not None else 0
        for row in stale:
            if row is reuse:
                continue
            self._withdraw(
                row, target_id,
                "旧账缺少可核对的实际出账明细，已撤回并不再纳入待支付范围"
                + (f"（由结算单{target_id}重新核账）" if target_id else "（需按结算入口重新核账）"),
            )
        active = active_bills()

        covered = self._covered_ids(active)
        uncovered = [item for item in target if str(item["运单"].get("id")) not in covered]

        def build(entry: dict[str, Any], include_ids: set[str], batch_kind: str, batch_no: int) -> dict[str, Any]:
            details = [
                self._detail(item, contract)
                for item in target if str(item["运单"].get("id")) in include_ids
            ]
            remaining = [
                self._detail(item, contract)
                for item in target if str(item["运单"].get("id")) not in include_ids
            ]
            return self._apply_receipt(
                entry, carrier=carrier, period=month, details=details,
                contract=contract, pending_details=remaining, unverified=unverified,
                batch_kind=batch_kind, batch_no=batch_no,
            )

        mutable = [row for row in active if row.get("status") in ("草稿", "待确认")]
        chosen = None
        if anchor is not None and any(row is anchor for row in mutable):
            chosen = anchor
        elif reuse is not None and any(row is reuse for row in mutable):
            chosen = reuse
        elif mutable:
            chosen = max(mutable, key=lambda r: int(r.get("id", 0)))

        if chosen is not None:
            # 尚未拿到最终回执：在原来那张账单上重新核账。基础月账吸收本周期
            # 全部有效票；补录批次只吸收自己的票和本次新核发的票，避免重复。
            is_base = chosen.get("批次类型", "基础") == "基础" and not chosen.get("补录")
            if is_base and len(active) == 1:
                include_ids = set(target_ids)
            else:
                include_ids = {
                    _detail_id(detail)
                    for detail in (chosen.get("运费明细") or [])
                    if _detail_id(detail) in target_ids
                }
                include_ids |= {str(item["运单"].get("id")) for item in uncovered}
            return build(
                chosen, include_ids,
                chosen.get("批次类型", "基础"),
                int(chosen.get("补录序号", 0) or 0),
            )

        if not active:
            entry = self._new_entry(rows)
            return build(entry, set(target_ids), "基础", 0)

        # 已有出账回执：新票只进入补录批次，已出账账单的金额和运单列表保持原样。
        if not uncovered:
            return max(active, key=lambda r: int(r.get("id", 0)))

        entry = self._new_entry(rows)
        base_entries = [row for row in active if not row.get("补录")]
        # 补录序号按“基础批次之后第几批”递增，已生成的补录（含已出账的）也要计入。
        batch_no = 1 + len(base_entries) + len(
            [row for row in active if row.get("补录")]
        )
        base_ids = [int(row.get("id", 0)) for row in base_entries]
        entry["补录"] = True
        entry["批次类型"] = "补录"
        entry["补录序号"] = batch_no
        entry["月账单ID"] = min(base_ids) if base_ids else min(
            int(r.get("id", 0)) for r in active
        )
        return build(
            entry,
            {str(item["运单"].get("id")) for item in uncovered},
            "补录",
            batch_no,
        )

    # ── 结算入口 ──────────────────────────────────────────────────────────

    def compute_settlement(self, carrier_name: str, period: str) -> dict[str, Any] | None:
        """按实际下发承运商和实际装车月份汇总运单并生成/更新月度结算。

        - 只统计「已确认」且能按调度单号追到该承运商的运单；
        - 只统计实际装车时间属于该周期的运单；
        - 同一承运商同一周期只保留一条基础月账；未确认时可重新核账，
          已确认后的新票进入补录批次，绝不重复计入已出账费用。
        """
        carrier = str(carrier_name or "").strip()
        month = normalize_period(period)
        if not carrier or not _MONTH_VALUE_RE.match(month):
            return None
        with store.edit(self.MODULE):
            return self._reconcile(carrier, month)

    # 语义化别名，便于财务入口调用。
    def reconcile(self, carrier_name: str, period: str) -> dict[str, Any] | None:
        return self.compute_settlement(carrier_name, period)

    def generate_settlement(self, carrier_name: str, period: str) -> dict[str, Any] | None:
        return self.compute_settlement(carrier_name, period)

    @staticmethod
    def _new_entry(rows: list[dict[str, Any]]) -> dict[str, Any]:
        entry_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
        entry = {
            "id": entry_id,
            "登记编号": f"SETT-{entry_id:04d}",
            "生效版本": "v1",
            "status": "草稿",
            "pending": True,
            "abnormal": False,
        }
        rows.append(entry)
        return entry

    def _sync_target(self, entry, target):
        """动作（生成结算/提交确认）前按实际资料重新核账，回执与账载一致。"""
        if target == "已撤回":
            return entry
        if entry.get("status") not in ("草稿", "待确认"):
            # 已出账的账单不能借动作把新票塞回旧回执；新票走补录批次。
            return entry
        carrier = str(entry.get("实际承运商") or entry.get("承运商") or entry.get("负责人") or "")
        month = normalize_period(entry.get("结算周期"))
        if not carrier or not _MONTH_VALUE_RE.match(month):
            return entry
        rows = store.rows(self.MODULE)
        if entry not in rows:
            return entry
        # 设计上的补录分支只会在 _reconcile 内改动已传入的那一条记录，因此这里
        # 始终能把动作对象与回执对齐。
        refreshed = self._reconcile(carrier, month, anchor=entry)
        if refreshed is not None and refreshed.get("id") == entry.get("id"):
            return refreshed
        return entry

    # ── 回执与账单详情 ────────────────────────────────────────────────────

    def get_entry(self, entry_id):
        """返回结算单；同月新核发的运单会以实时待补/待核信息展示。"""
        row = store.find(self.MODULE, entry_id)
        if row is None:
            return None
        return self._with_live_state(row)

    def _decorate(self, entry):
        # 动作返回体与账单详情使用同一份核验视图。
        return self._with_live_state(entry)

    def _with_live_state(self, row: dict[str, Any]) -> dict[str, Any]:
        view = deepcopy(row)
        carrier = str(view.get("实际承运商") or view.get("承运商") or view.get("负责人") or "")
        period = normalize_period(view.get("结算周期"))
        contract = view.get("合同") or self._contract_for(carrier, period)
        if not carrier or not _MONTH_VALUE_RE.match(period) or not contract:
            return view

        attributed, unverified = self._all_attributions()
        target = [
            item for item in attributed
            if item["实际承运商"] == carrier and item["结算周期"] == period
        ]
        target.sort(key=lambda item: int(item["运单"].get("id", 0)))
        # 待补是相对整个账期而言的：已被同月任一份有效账单列账的运单都不算待补。
        covered = self._covered_ids([
            row for row in store.rows(self.MODULE)
            if row.get("status") != "已撤回" and self._same_bill(row, carrier, period)
        ])
        details = view.get("运费明细") or []
        pending = [
            self._detail(item, contract)
            for item in target
            if str(item["运单"].get("id")) not in covered
        ]
        issues = self._detail_issues(details)
        verified_ids = {str(d.get("运单ID")) for d in details} - {
            str(d.get("运单ID")) for d in issues
        }
        view["明细核验"] = [
            dict(detail, 有效=str(detail.get("运单ID")) in verified_ids)
            for detail in details
        ]
        unverified_all = list(unverified)
        known = {str(p.get("运单ID")) for p in unverified_all}
        for issue in issues:
            if str(issue.get("运单ID")) not in known:
                unverified_all.append(issue)
                known.add(str(issue.get("运单ID")))
        view["待补运单"] = pending
        view["待补运单ID"] = [d.get("运单ID") for d in pending]
        view["待补票数"] = len(pending)
        view["待补费用"] = format_amount(sum(d.get("单价", 0.0) for d in pending))
        view["待核运单"] = unverified_all
        view["待核票数"] = len(unverified_all)
        view["可支付"] = (
            view.get("status") != "已撤回"
            and bool(view.get("回执") and view.get("运费明细"))
            and not issues
        )
        if view.get("status") != "已撤回" and not view.get("运费明细"):
            view["可支付"] = False
            view["说明"] = "该旧账没有实际出账明细，不能支付；请通过结算入口重新核账。"
        if issues:
            view["可支付"] = False
            view["说明"] = (
                "运费明细中有"
                f"{len(issues)}票无法按实际发车资料确认归属，已转入待核，不能支付"
            )
        if view.get("回执"):
            receipt = deepcopy(view["回执"])
            receipt["回执状态"] = "已出账" if view.get("status") == "已确认" else "待确认"
            receipt["待补运单"] = pending
            receipt["待补运单ID"] = [d.get("运单ID") for d in pending]
            receipt["待补票数"] = len(pending)
            receipt["待补费用"] = format_amount(sum(d.get("单价", 0.0) for d in pending))
            receipt["待核运单"] = view["待核运单"]
            receipt["待核票数"] = view["待核票数"]
            receipt["明细核验"] = view["明细核验"]
            receipt["可支付"] = view["可支付"]
            if view.get("说明"):
                receipt["说明"] = view["说明"]
            view["回执"] = receipt
        return view

    def get_receipt(self, entry_id: int) -> dict[str, Any] | None:
        """按结算单取运费明细回执。旧账没有回执时按已保存的出账明细重查。"""
        view = self.get_entry(entry_id)
        if view is None:
            return None
        if view.get("回执"):
            return deepcopy(view["回执"])

        carrier = str(view.get("负责人") or view.get("承运商") or "")
        period = normalize_period(view.get("结算周期"))
        details = deepcopy(view.get("运费明细") or [])
        ids = [str(x) for x in (view.get("运单列表") or [])]
        if not details and ids:
            by_id = {str(item["运单"].get("id")): item for item in self._all_attributions()[0]}
            contract = self._contract_for(carrier, period)
            if contract:
                details = [
                    self._detail(by_id[wid], contract)
                    for wid in ids if wid in by_id
                    and by_id[wid]["实际承运商"] == carrier
                    and by_id[wid]["结算周期"] == period
                ]
        issues = self._detail_issues(details)
        verified_ids = {str(d.get("运单ID")) for d in details} - {
            str(d.get("运单ID")) for d in issues
        }
        unverified_all = list(view.get("待核运单") or [])
        known = {str(p.get("运单ID")) for p in unverified_all}
        for issue in issues:
            if str(issue.get("运单ID")) not in known:
                unverified_all.append(issue)
                known.add(str(issue.get("运单ID")))
        return {
            "回执编号": view.get("回执编号") or f"LEGACY-{entry_id:04d}",
            "结算单ID": entry_id,
            "结算单登记编号": view.get("登记编号", ""),
            "承运商": carrier,
            "结算周期": period,
            "运单数量": view.get("运单数量", len(details)),
            "运费总额": view.get("运费总额", ""),
            "运费明细": details,
            "运费明细回执": details,
            "运单列表": ids or [d.get("运单ID") for d in details],
            "实际发车资料": [self._actual_dispatch(d) for d in details],
            "调度关联": [
                {
                    "调度单号": d.get("调度单号", ""),
                    "调度登记编号": d.get("调度登记编号", ""),
                    "电子运单": {
                        "运单ID": d.get("运单ID"),
                        "运单号": d.get("运单号", ""),
                        "运单登记编号": d.get("运单登记编号", ""),
                        "实际装车时间": d.get("实际装车时间", ""),
                        "结算周期": d.get("结算周期", ""),
                    },
                    "实际发车资料": self._actual_dispatch(d),
                    "运费金额": d.get("运费", d.get("金额", "")),
                    "依据": d.get("依据", ""),
                }
                for d in details
            ],
            "待补运单": view.get("待补运单", []),
            "待核运单": unverified_all,
            "明细核验": [
                dict(detail, 有效=str(detail.get("运单ID")) in verified_ids)
                for detail in details
            ],
            "可支付": bool(view.get("可支付") and details and not issues),
            "回执状态": "已出账" if view.get("status") == "已确认" else "待确认",
            "旧账": True,
            "说明": (
                "旧账没有实际出账明细，不能支付；请通过结算入口重新核账。"
                if not details
                else "旧账按结算单保存的实际出账明细重查；无明细的运单不作归属推定。"
            ),
        }

    # 兼容不同调用方命名。
    def get_bill_details(self, entry_id: int) -> dict[str, Any] | None:
        return self.get_receipt(entry_id)

    def bill_details(self, entry_id: int) -> dict[str, Any] | None:
        return self.get_receipt(entry_id)

    def lookup_receipt(self, entry_id: int) -> dict[str, Any] | None:
        return self.get_receipt(entry_id)

    def list_receipts(self, carrier_name: str, period: str | None = None) -> list[dict[str, Any]]:
        month = normalize_period(period) if period else None
        receipts = []
        for row in store.rows(self.MODULE):
            carrier = str(row.get("实际承运商") or row.get("承运商") or row.get("负责人") or "")
            if carrier != carrier_name:
                continue
            if month and normalize_period(row.get("结算周期")) != month:
                continue
            if row.get("status") == "已撤回":
                continue
            receipt = self.get_receipt(int(row["id"]))
            if receipt:
                receipts.append(receipt)
        receipts.sort(key=lambda r: (r.get("结算周期", ""), r.get("结算单ID", 0)))
        return receipts

    def receipt_for_waybill(self, waybill_id: int) -> dict[str, Any] | None:
        """返回能够支付该运单的那份回执（按调度号关联实际发车资料）。"""
        target = str(waybill_id)
        candidates = []
        for row in store.rows(self.MODULE):
            if row.get("status") == "已撤回":
                continue
            for detail in row.get("运费明细") or []:
                if _detail_id(detail) == target:
                    candidates.append(row)
                    break
        if not candidates:
            return None
        row = max(candidates, key=lambda r: int(r.get("id", 0)))
        receipt = self.get_receipt(int(row["id"]))
        if receipt is None:
            return None
        receipt["可支付"] = bool(receipt.get("可支付"))
        receipt["支付依据"] = (
            f"运单{waybill_id}已列入结算单{row.get('登记编号') or row.get('id')}"
            f"（{row.get('实际承运商') or row.get('负责人')}，{row.get('结算周期')}），"
            f"回执{receipt.get('回执编号')}载明调度单号与实际发车资料"
        )
        if not receipt["可支付"]:
            receipt["支付依据"] = (
                f"运单{waybill_id}所在结算单{row.get('登记编号') or row.get('id')}"
                "当前不可支付：运费明细无法按实际发车资料确认，已转待核"
            )
        return receipt

    def find_receipt_for_waybill(self, waybill_id: int) -> dict[str, Any] | None:
        return self.receipt_for_waybill(waybill_id)

    def get_waybill_receipt(self, waybill_id: int) -> dict[str, Any] | None:
        return self.receipt_for_waybill(waybill_id)

    def waybill_receipt(self, waybill_id: int) -> dict[str, Any] | None:
        return self.receipt_for_waybill(waybill_id)

    def pending_attribution(self) -> list[dict[str, Any]]:
        """所有查不到实际下发承运商的旧运单，进入待核而不是摊给当前承运商。"""
        return self._all_attributions()[1]

    def pending_waybills(self) -> list[dict[str, Any]]:
        return self.pending_attribution()

    def unverified_waybills(self) -> list[dict[str, Any]]:
        return self.pending_attribution()

    def payable_entries(self) -> list[dict[str, Any]]:
        """待支付范围：排除已撤回、无回执的旧串票和已转待核的明细。"""
        rows = []
        for row in store.rows(self.MODULE):
            if row.get("status") == "已撤回" or not row.get("回执"):
                continue
            view = self.get_entry(int(row["id"]))
            if view is not None and view.get("可支付"):
                rows.append(view)
        return rows

    def audit_settlement(self, entry_id: int) -> dict[str, Any] | None:
        """按实际调度资料复核一份结算单的每票归属、月份和合同。"""
        view = self.get_entry(entry_id)
        if view is None:
            return None
        details = view.get("运费明细") or []
        if not details:
            return {
                "结算单ID": entry_id,
                "一致": False,
                "问题": ["缺少实际出账明细，无法按运费明细回执重查"],
                "待核运单": view.get("待核运单", []),
            }
        by_id, by_code = self._dispatch_index()
        issues = []
        for detail in details:
            waybill = store.find("waybill", detail.get("运单ID"))
            if waybill is None:
                issues.append(f"运单{detail.get('运单ID')}不存在")
                continue
            attribution, reason = self.attribute_waybill(waybill, by_id, by_code)
            if attribution is None:
                issues.append(f"运单{detail.get('运单ID')}：{reason}")
                continue
            if attribution["实际承运商"] != detail.get("实际承运商"):
                issues.append(f"运单{detail.get('运单ID')}归属承运商已变化")
            if attribution["结算周期"] != detail.get("结算周期"):
                issues.append(f"运单{detail.get('运单ID')}归属月份已变化")
        return {
            "结算单ID": entry_id,
            "一致": not issues,
            "问题": issues,
            "运费明细": details,
            "待核运单": view.get("待核运单", []),
        }
