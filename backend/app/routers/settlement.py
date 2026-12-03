"""结算入口与账单回执专用接口。

这些是固定路径，必须注册在通用 ``/api/{module}`` 资源路由之前，否则会被动态
路径抢先匹配。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from app.services.settlement import SettlementService

router = APIRouter(prefix="/api/settlement", tags=["运费结算"])

_service = SettlementService()


class ReconcilePayload(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    carrier: str = Field(
        validation_alias=AliasChoices("carrier", "承运商", "实际承运商", "负责人")
    )
    period: str = Field(
        validation_alias=AliasChoices("period", "结算周期", "月份", "账期")
    )
    remark: str | None = None


def _require(entry: dict | None, entry_id: int) -> dict:
    if entry is None:
        raise HTTPException(status_code=404, detail=f"结算单 {entry_id} 不存在或已归档")
    return entry


@router.post("/compute")
def compute(payload: ReconcilePayload) -> dict[str, Any]:
    """结算入口：按实际下发承运商和实际装车月份重新核账。"""
    entry = _service.compute_settlement(payload.carrier, payload.period)
    if entry is None:
        raise HTTPException(status_code=404, detail="没有可用的已确认合同，无法生成结算")
    return _require(_service.get_entry(entry["id"]), entry["id"])


@router.get("/compute")
def compute_get(
    carrier: str = Query(alias="carrier"),
    period: str = Query(alias="period"),
) -> dict[str, Any]:
    """便于财务从账单列表直接点入核账；与 POST 行为一致。"""
    entry = _service.compute_settlement(carrier, period)
    if entry is None:
        raise HTTPException(status_code=404, detail="没有可用的已确认合同，无法生成结算")
    return _require(_service.get_entry(entry["id"]), entry["id"])


@router.post("/reconcile")
def reconcile(payload: ReconcilePayload) -> dict[str, Any]:
    return compute(payload)


@router.get("/pending")
def pending() -> dict[str, Any]:
    """查不到实际下发承运商的旧运单：进入待核，不摊给当前承运商。"""
    items = _service.pending_attribution()
    return {"items": items, "total": len(items)}


@router.get("/unverified")
def unverified() -> dict[str, Any]:
    return pending()


@router.get("/receipts")
def receipts(
    carrier: str = Query(alias="carrier"),
    period: str | None = Query(default=None),
) -> dict[str, Any]:
    items = _service.list_receipts(carrier, period)
    return {"items": items, "total": len(items)}


@router.get("/waybills/{waybill_id}/receipt")
def waybill_receipt(waybill_id: int) -> dict[str, Any]:
    """哪份回执能支付这张运单，并载明调度号与依据。"""
    receipt = _service.receipt_for_waybill(waybill_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail=f"运单 {waybill_id} 尚未列入任何有效结算回执")
    return receipt


@router.post("/{entry_id}/reconcile")
def reconcile_entry(entry_id: int) -> dict[str, Any]:
    entry = _service.get_entry(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"结算单 {entry_id} 不存在或已归档")
    carrier = str(entry.get("实际承运商") or entry.get("承运商") or entry.get("负责人") or "")
    if not carrier:
        raise HTTPException(status_code=422, detail="结算单缺少承运商，无法核账")
    refreshed = _service.compute_settlement(carrier, entry.get("结算周期"))
    if refreshed is None:
        raise HTTPException(status_code=404, detail="没有可用的已确认合同，无法核账")
    return _require(_service.get_entry(refreshed["id"]), refreshed["id"])


@router.get("/{entry_id}/receipt")
def receipt(entry_id: int) -> dict[str, Any]:
    """账单详情：运费明细回执（每票归属、月份、调度号、实际发车资料）。"""
    return _require(_service.get_receipt(entry_id), entry_id)


@router.get("/{entry_id}/details")
def details(entry_id: int) -> dict[str, Any]:
    return receipt(entry_id)


@router.get("/{entry_id}/bill")
def bill(entry_id: int) -> dict[str, Any]:
    return receipt(entry_id)


@router.get("/{entry_id}/audit")
def audit(entry_id: int) -> dict[str, Any]:
    return _require(_service.audit_settlement(entry_id), entry_id)


@router.get("/{entry_id}")
def entry_detail(entry_id: int) -> dict[str, Any]:
    return _require(_service.get_entry(entry_id), entry_id)
