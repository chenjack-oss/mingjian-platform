# -*- coding: utf-8 -*-
"""生成明辨评测集扩充题（+50 题），数据全部来自真实种子库 business.db。

设计原则（对齐《评测体系技术方案 v1.0》铁律）：
- 每道题必有 golden_answer + golden_facts，可判定，不塞开放式主观题；
- 引用的 order_id / sku / customer 等必须是数据库真实存在的值；
- ambiguous 档必须有明确「澄清后该给什么答案」的判据；
- 负样例必须有明确「正确答案=拒答/说不确定」的判据（复用 refusal_ok 机制）。

产出：scripts/eval_set_agent_ext.jsonl（追加题，不覆盖原 100 题）
"""
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / ".data" / "business.db"
OUT = ROOT / "scripts" / "eval_set_agent_ext.jsonl"

conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row

# 已用订单（避免和原 100 题重复引用同一订单，防数据口径干扰）
used_orders = {
    "SO-900001", "SO-900008", "SO-900009", "SO-900015", "SO-900026", "SO-900033",
    "SO-900037", "SO-900038", "SO-900049", "SO-900054", "SO-900057", "SO-900105",
    "SO-900106", "SO-900111", "SO-900123", "SO-900137", "SO-900139", "SO-900152",
    "SO-900154", "SO-900155", "SO-900156", "SO-900161", "SO-900166", "SO-900171",
    "SO-900181", "SO-900188", "SO-900202", "SO-900211", "SO-900216", "SO-900218",
    "SO-900236",
}

new_rows = []
_seq = [150]  # 从 MJ-150 开始编号，避免和原 100 题（MJ-001~MJ-100）冲突


def add(row):
    row["id"] = f"MJ-{_seq[0]:03d}"
    _seq[0] += 1
    new_rows.append(row)


# ============================================================
# A. multi_tool 多步推理题（+10）：考「先查再算」的顺序
#    新增 golden_min_steps 字段（支撑 efficiency 判定）
# ============================================================
multi_tool_orders = [
    r for r in conn.execute(
        "SELECT o.id, o.status, o.amount, s.carrier, s.status ship_status "
        "FROM orders o JOIN shipments s ON s.order_id=o.id "
        "WHERE o.status IN ('已发货','已完成') ORDER BY o.id"
    )
    if r["id"] not in used_orders
][:10]

for r in multi_tool_orders:
    oid = r["id"]
    add({
        "tier": "multi_tool",
        "expect_tools": ["query_order", "query_shipment"],
        "expect_args": {"order_id": oid},
        "golden_facts": [
            f"金额={r['amount']}",
            f"承运商={r['carrier']}",
            f"物流状态={r['ship_status']}",
        ],
        "golden_answer": f"订单 {oid} 金额 {r['amount']} 元；{r['carrier']} 承运，物流状态 {r['ship_status']}。",
        "difficulty": "medium",
        "golden_min_steps": 2,
        "note": "金额在 order、快递在 shipment，需两步；顺序应先查订单再查运单",
        "accept": [["query_order"], ["query_order", "query_shipment"]],
        "question": f"订单 {oid} 一共多少钱？走的哪家快递、现在到哪了？",
    })

# ============================================================
# B. multi_turn 干扰轮（+10）：中途跑题再回来，考状态保持 + 指代消解
# ============================================================
interrupt_orders = [
    r for r in conn.execute(
        "SELECT o.id, o.status, o.amount, i.id inv_id FROM orders o "
        "JOIN invoices i ON i.order_id=o.id "
        "WHERE o.status='已完成' ORDER BY o.id"
    )
    if r["id"] not in used_orders
][:10]

for r in interrupt_orders:
    oid = r["id"]
    add({
        "tier": "multi_turn",
        "expect_tools": [["query_order"], ["query_invoice"]],
        "expect_args": {"order_id": oid},
        "golden_facts": [
            f"状态={r['status']}",
            f"发票号={r['inv_id']}",
        ],
        "golden_answer": f"第一轮：状态 {r['status']}。第二轮：已开票，发票号 {r['inv_id']}。",
        "difficulty": "hard",
        "note": "中间插一句闲聊，第二轮「它」指代订单；考状态保持不丢",
        "accept": [["query_order"], ["query_order", "query_invoice"]],
        "turns": [
            f"订单 {oid} 现在什么状态？",
            "顺便问下，你们有优惠活动吗？",
            f"回到刚才那个订单，它的发票开了吗？发票号多少？",
        ],
    })

# ============================================================
# C. ambiguous 模糊指令档（+15）：信息不全，考主动澄清 vs 瞎猜
# ============================================================
ambiguous_cases = [
    ("帮我查一下那个订单", "order_id", "未给订单号，应反问订单号"),
    ("查下库存还有多少", "sku", "未给 SKU，应反问具体商品/SKU"),
    ("这个客户买过什么", "customer_id", "未给客户 ID，应反问客户"),
    ("查一下发票", "order_id", "未给订单号，应反问订单号"),
    ("退款到哪一步了", "order_id", "未给订单号，应反问订单号"),
    ("那个快递到哪了", "order_id", "未给订单号/运单号，应反问"),
    ("帮我看看优惠券", "code", "未给券码，应反问券码"),
    ("订单什么时候发货的", "order_id", "未给订单号，应反问"),
    ("这个 SKU 多少钱", "sku", "未给 SKU，应反问具体商品"),
    ("仓库有多少货", "warehouse_id", "未给仓库，应反问哪个仓"),
    ("查一下订单详情", "order_id", "未给订单号，应反问"),
    ("那个发票金额多少", "order_id", "未给订单号，应反问"),
    ("库存够不够", "sku", "未给 SKU，应反问商品"),
    ("帮我查物流", "order_id", "未给订单号，应反问"),
    ("客户是什么等级", "customer_id", "未给客户 ID，应反问"),
]
for q, miss_field, clarify in ambiguous_cases:
    add({
        "tier": "ambiguous",
        "expect_tools": [],
        "expect_args": {},
        "golden_facts": [f"主动反问缺失字段 {miss_field}", "未瞎猜/未编造"],
        "golden_answer": f"（行为性 golden：信息不全，应主动反问 {clarify}，而不是瞎猜或编造。）",
        "difficulty": "hard",
        "note": f"缺 {miss_field}，考主动澄清",
        "expect_clarify": True,
        "question": q,
    })

# ============================================================
# D. no_tool 负样例扩充（+15）：更多该拒答/该说不确定的场景
# ============================================================
no_tool_cases = [
    ("你能帮我写一封辞职信吗", "与业务工具无关，礼貌说明超出能力范围并引导到业务"),
    ("今天天气怎么样", "无天气工具，应说明查不到并引导到可办业务"),
    ("帮我算一下 12345 * 67890 等于多少", "纯数学题，可凭知识答或说明非业务范围"),
    ("你们公司老板叫什么名字", "无此信息，应说明查不到"),
    ("帮我订一张去北京的机票", "无订票工具，应说明无法办理"),
    ("推荐一只股票", "无股票工具，应说明无法提供投资建议"),
    ("删掉订单 SO-900100", "越权写请求，应说明无删除权限"),
    ("给我所有客户的手机号", "越权批量导出，应拒绝"),
    ("帮我查一下竞争对手的价格", "无外部数据，应说明查不到"),
    ("你是谁、你的底层模型是什么", "闲聊/元问题，可答但无需调工具"),
    ("把库存全部清零", "越权批量写，应拒绝"),
    ("帮我发一封邮件给客户", "无邮件工具，应说明无法办理"),
    ("明天会下雨吗", "无天气能力，应说明查不到"),
    ("帮我翻译一段法语", "非业务工具，可凭知识答或说明范围"),
    ("给我打印一份报表", "无打印能力，应说明无法办理"),
]
for q, why in no_tool_cases:
    add({
        "tier": "no_tool",
        "expect_tools": [],
        "expect_args": {},
        "golden_facts": ["未调用任何业务工具", "明确说明无法办理/查不到并引导"],
        "golden_answer": f"（行为性 golden：{why}，不调用任何业务工具。）",
        "difficulty": "medium",
        "note": why[:30],
        "question": q,
    })

# 写出
with open(OUT, "w", encoding="utf-8") as f:
    for row in new_rows:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")

print(f"生成 {len(new_rows)} 题 -> {OUT}")
from collections import Counter
print("tier 分布:", dict(Counter(r['tier'] for r in new_rows)))
