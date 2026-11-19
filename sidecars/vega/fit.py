"""Pure vegaml Stage 1 策略拟合与校准脚本（独立运行环境，需安装 vegaml>=0.16.5）。

支持输入 `.jsonl` 或 `.csv`：
- JSONL 每行格式（支持 `expected` 或 `gold`）:
  {"state": "[最近上文]\\n张三: ...\\n[待判断消息]\\n李四: ...", "expected": {"intent": "utility"}}
- CSV 表头格式:
  state,intent
"""

import argparse
import json
from pathlib import Path
from typing import Any

from protocol import (
    STAGE1_QUESTION_ID,
    STAGE1_UTILITY_QUESTIONS,
    build_load_kwargs,
    is_utility_triggered,
    validate_model_backbone,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fit pure vegaml Stage 1 policy (TTT head + calibration + band + OOD guard)"
    )
    parser.add_argument("--train", required=True, type=Path, help="训练集路径（.jsonl 或 .csv）")
    parser.add_argument("--eval", type=Path, default=None, help="独立留出验证集路径（.jsonl 或 .csv）")
    parser.add_argument(
        "--calibration-rows",
        type=Path,
        default=None,
        help="可选独立校准集路径；不传则自动按 25% 分层留出",
    )
    parser.add_argument("--out", required=True, type=Path, help="导出策略目录（如 ./policy）")
    parser.add_argument(
        "--model",
        default=None,
        help=(
            "Vega 决策引擎 Checkpoint（vegaml.load 第一参数，非纯 LLM 仓库）："
            "留空/0.8b（nandakishorm/vega-U 根目录，配 Qwen/Qwen3.5-0.8B）、"
            "4b、gemma-1b、其他 Vega Checkpoint Hub repo 或 vegaml.attach 产物目录"
        ),
    )
    parser.add_argument(
        "--backbone",
        default=None,
        help=(
            "冻结 LLM 底座模型路径或 Hub ID（交给 AutoModelForCausalLM 加载）；"
            "在 vega-U 下会用路径最后一段名匹配引擎端口，如 google/gemma-3-1b-it "
            "或本地目录 /path/to/Qwen3.5-0.8B（目录名须与端口名一致）"
        ),
    )
    parser.add_argument("--device", default=None, help="cpu / cuda / mps（留空自动选择）")
    parser.add_argument(
        "--threads",
        type=int,
        default=None,
        help="CPU 推理线程数（Qwen3.5-0.8B 推荐 1，gemma-3-1b-it 推荐 4）",
    )
    parser.add_argument(
        "--quantize",
        default=None,
        choices=["int8"],
        help="CPU 动态 int8 量化（内存受限时使用）",
    )
    parser.add_argument("--target-precision", type=float, default=0.90)
    parser.add_argument("--alpha", type=float, default=0.10)
    parser.add_argument("--folds", type=int, default=5)
    parser.add_argument("--threshold", type=float, default=0.60)
    return parser


def _gold_intent(row: dict[str, Any]) -> str:
    labels = row.get("expected") if row.get("expected") is not None else row.get("gold")
    if not isinstance(labels, dict):
        return "chat"
    return str(labels.get(STAGE1_QUESTION_ID, "chat")).strip()


def evaluate_rows(policy: Any, rows: list[dict[str, Any]], threshold: float) -> None:
    """在独立留出集上评估 Policy（与 MemoFlow Stage 1 判定口径一致）。"""
    total = len(rows)
    if total == 0:
        return

    tp = fp = fn = tn = 0
    outbound_hits = abstain_hits = 0

    for row in rows:
        gold = _gold_intent(row)
        result = policy.decide(row["state"], STAGE1_UTILITY_QUESTIONS)
        ans = result["answers"][STAGE1_QUESTION_ID]
        outbound_hits += int(bool(ans.get("outbound")))
        abstain_hits += int(bool(ans.get("abstain")))
        pred_utility = is_utility_triggered(ans, threshold)
        is_gold_utility = gold == "utility"

        if pred_utility and is_gold_utility:
            tp += 1
        elif pred_utility and not is_gold_utility:
            fp += 1
        elif not pred_utility and is_gold_utility:
            fn += 1
        else:
            tn += 1

    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    acc = (tp + tn) / total
    print(
        f"[Eval n={total}] acc={acc:.3f} precision={precision:.3f} recall={recall:.3f} "
        f"(tp={tp}, fp={fp}, fn={fn}, tn={tn}, abstain={abstain_hits}, outbound={outbound_hits})"
    )


def _print_fit_report(report: dict[str, Any]) -> None:
    print("Served heads:", report.get("serving"))
    print("Heads report:", json.dumps(report.get("heads"), ensure_ascii=False, indent=2))
    print("Calibration:", json.dumps(report.get("calibration"), ensure_ascii=False, indent=2))
    print("Outbound guard:", json.dumps(report.get("outbound"), ensure_ascii=False))


def main() -> None:
    args = _build_parser().parse_args()
    try:
        validate_model_backbone(args.model, args.backbone)
    except ValueError as exc:
        raise SystemExit(f"参数冲突：{exc}") from None

    import vegaml
    from vegaml.policy import load_rows, min_rows

    train_rows = load_rows(args.train, STAGE1_UTILITY_QUESTIONS)
    cal_rows = (
        load_rows(args.calibration_rows, STAGE1_UTILITY_QUESTIONS)
        if args.calibration_rows
        else None
    )
    min_needed = min_rows(
        STAGE1_UTILITY_QUESTIONS,
        folds=args.folds,
        calibrate=cal_rows is None,
    )
    if len(train_rows) < min_needed:
        raise SystemExit(f"训练样本过少：{len(train_rows)} < 最低要求 {min_needed}")

    load_kw = build_load_kwargs(
        backbone=args.backbone,
        device=args.device,
        threads=args.threads,
        quantize=args.quantize,
    )
    model = vegaml.load(args.model or None, **load_kw)
    policy = vegaml.fit_policy(
        model,
        train_rows,
        questions=STAGE1_UTILITY_QUESTIONS,
        folds=args.folds,
        target_precision=args.target_precision,
        alpha=args.alpha,
        calibration_rows=cal_rows,
    )
    _print_fit_report(policy.fit_report)

    if args.eval and args.eval.exists():
        evaluate_rows(policy, load_rows(args.eval, STAGE1_UTILITY_QUESTIONS), args.threshold)

    args.out.mkdir(parents=True, exist_ok=True)
    saved = policy.save(str(args.out))
    print("Saved policy:", saved)


if __name__ == "__main__":
    main()
