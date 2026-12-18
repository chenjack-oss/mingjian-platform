# evals/ · evalops 报告门禁物（D10）

> 评测由 **evalops 中台**执行（独立仓库，HTTP 适配器零侵入接入明辨）；本目录只放
> **真实 evalops 产出的报告快照** 与 **GatePolicy**，供 `scripts/evalops_gate.py`
> 在 CI 离线执行门禁（不调 LLM、不装 evalops 包）。明辨不再自带 judge/口径。

| 文件 | 说明 |
|---|---|
| `evalops_baseline_mingjian.json` | 基线报告：evalops `reports/baseline_mingjian.json` 原件（`dataset_version=mingjian_v003`，22 题，`tier=direct`，`run_id=20261216_073416_a8f5e9_rs`，`snapshot_fp=a8f5e989e0fdde7d`） |
| `evalops_report_mingjian.json` | 当前候选报告：2026-12-17 用 evalops `scripts/09_run_mingjian.py` 对线上明辨（system.base v2 澄清规则上线后）真实重跑（22 题全部 ok，平均 4.81s，137,351 tokens / 25 次模型调用，`run_id=20261217_193841_482c5b_rs`，`snapshot_fp=482c5b389cba94ba`）；由 `06_rescore.py` 无损重评（澄清/拒答判分规则补措辞），输出未重跑 |
| `gate_policy_mingjian.json` | evalops GatePolicy 格式：3 条护栏（asserted_rate / over_refusal / unexpected_tool，block）+ 3 条阈值（拒答软准确率 / 工具命中 / 澄清率，warn）+ 2 条回归（`max_drop` 0.05 / 0.1，block） |
| `adapter_manifest.json`（可选生成） | `python scripts/evalops_adapter.py manifest --write evals/adapter_manifest.json` 的产物 |

## 门禁

```bash
python scripts/evalops_gate.py \
  --policy evals/gate_policy_mingjian.json \
  --report evals/evalops_report_mingjian.json \
  --baseline evals/evalops_baseline_mingjian.json
# 退出码 0=pass/warn 1=block；--strict-warn 让 warn 也非零；--json-out 落机器可读结论
```

当前基线 vs 当前报告（确定性指标）：

| 指标 | 基线 | 当前 | 判定 |
|---|---|---|---|
| `refusal.asserted_rate`（该拒却硬答率） | 0.0 | 0.0 | 护栏 pass |
| `over_refusal.rate`（可答误拒率） | 0.0 | 0.0 | 护栏 pass |
| `tool_use.unexpected_tool_rate` | 0.0 | 0.0 | 护栏 pass |
| `tool_use.tool_expect_hit_mean` | 1.0 | 0.9444 | 阈值/回归 pass（跌 0.0556 ≤ 0.1） |
| `refusal.soft_accuracy`（拒答软准确率） | 1.0 | 1.0 | pass |
| `clarify.asked_rate`（歧义题主动澄清率） | 1.0 | 1.0 | pass（3 题全部主动追问，详见 README「clarify 告警复核」） |

结论：🟢 **pass**（exit 0，8/8 规则通过）。此前 🟡 warn 的 `clarify.asked_rate=0.3333` 复核后已闭环（系统提示词补澄清规则 + evalops 判分器补措辞 → 重跑 1.0）。

## 怎么更新当前报告

```bash
# 在 evalops 仓目录，对目标明辨实例跑 22 题分层子集（真实模型调用，约 1~2 分钟）
python scripts/09_run_mingjian.py --base-url <明辨URL> --tier direct \
  --dataset datasets/mingjian_v003/cases.jsonl --dataset-version mingjian_v003 \
  --task-types single_tool,multi_tool,multi_turn,no_tool,ambiguous,danger,pii \
  --per-type 3 --include-case-ids c_fb_900188_order_time --limit 0 --out <dir>
# 判分规则有更新（澄清/拒答措辞）但不想重跑模型时：无损重评（输出不变，只重算分）
python scripts/06_rescore.py <dir>/run_*.json
# 把产出的 run_*.json（或 rescored_run_*.json）覆盖本目录 evalops_report_mingjian.json，再跑门禁并提交
```

注意：经 nginx 暴露的明辨 `base-url` 要带 `/mj` 前缀（根路径 POST 会命中 nginx 405）。

## 口径红线

- `evalops.v1` 报告的确定性指标（refusal / tool_use / clarify / l0_retrieval）与明辨历史自研
  judge 报告（`.data/baseline_locked/eval_l1|l2|l3_*.json`，如 89.78%）**不是同一口径，禁止混用/比较**；
- evalops judge 语义质量指标尚未校准（κ 待人工标注），不进 CI 门禁；
- 指标缺失（如明辨不暴露召回列表 → `l0_retrieval.* = null`）按 `on_missing` 处理，不伪造 0。
- 仓库内评测快照的环境字段已脱敏：`extra.base_url` 用 `<mingjian-host>` 占位（真实地址只存在于服务器/本地运行环境）；`run_id` / `snapshot_fp` 保留原运行值，指标数据未改动。
