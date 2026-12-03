# 物流承运商招标调度服务

货主发布运输需求，承运商参与竞标报价，系统根据报价时效和运力评分自动匹配中标方并生成调度指令，衔接电子运单和签收对账。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 运费结算

运费只按实际发车归属：电子运单用 `调度单号` 关联调度单，取调度单上的承运商和
发车资料，再按电子运单的实际装车时间确定月份。报价承运商、匹配推荐承运商、
合同抬头和运单备注都不能替代实际下发承运商。追不到实际调度单的运单进入待核，
不会摊给当前承运商。

```sh
# 结算入口：按承运商 + 月份核账
curl -X POST http://127.0.0.1:8000/api/settlement/compute \
  -H 'Content-Type: application/json' -d '{"carrier":"甲","period":"2026-12"}'

# 账单详情：运费明细回执（每票归属、调度号、实际发车资料、合同与金额）
curl http://127.0.0.1:8000/api/settlement/{entry_id}/receipt

# 哪份回执能支付这张运单
curl http://127.0.0.1:8000/api/settlement/waybills/{waybill_id}/receipt

# 待核运单（查不到实际归属）
curl http://127.0.0.1:8000/api/settlement/pending
```

同一承运商同一周期只出账一次：未确认的月账可重复核账；已出账后新核发的运单
进入 `补录` 批次，原回执的金额和运单列表保持不变。旧账没有实际出账明细时不能
支付，重新核账会将其撤回；回执中的 `待补运单` 表示同月仍待补入的费用。
