"""从 MemoFlow PostgreSQL 百万级 `messages` 表分层抽样、离线 LLM 打标并生成 Vega 训练集。

典型三步工作流（支持断点续跑与人工复核边界样本）:
    1. 从远端 Postgres 按时间片索引扫描，分层抽取最易踩坑的边界样本（不锁表、不扫全表）:
       uv run python scripts/build_vega_stage1_dataset.py --mode sample --target-total 2400

    2. 调用系统配置的主/打分 LLM（或显式指定 API）携带后续回复自动打标，按时间切分导出:
       uv run python scripts/build_vega_stage1_dataset.py --mode label --concurrency 8

    3. （可选）人工复核 `data/vega_stage1/low_confidence_review.jsonl` 并将修正记录追加回
       `labeled_audit.jsonl`（脚本按 `(chat_id, message_id)` 自动保留最新修订），重新切分:
       uv run python scripts/build_vega_stage1_dataset.py --mode split

    也可一步执行抽样+打标+切分:
       uv run python scripts/build_vega_stage1_dataset.py --mode all --target-total 2400
"""

import argparse
import asyncio
import logging
import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.vega_dataset_labeler import export_splits, label_candidates  # noqa: E402
from scripts.vega_dataset_sampler import sample_candidates  # noqa: E402
from src.db.session import async_session_factory, close_db_engine  # noqa: E402
from src.services.global_config import global_config_store  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build Vega Stage 1 dataset from MemoFlow PostgreSQL messages"
    )
    parser.add_argument(
        "--mode",
        choices=["sample", "label", "split", "all"],
        default="sample",
        help="执行阶段: sample(抽样) / label(LLM打标) / split(按时间切分) / all(全流程)",
    )
    parser.add_argument("--out-dir", default="data/vega_stage1", help="数据集输出目录")
    parser.add_argument("--chat-id", type=int, action="append", help="仅从指定 chat_id 抽取（可多选）")
    parser.add_argument("--active-only", action="store_true", help="仅从 is_active=true 群抽样")
    parser.add_argument("--target-total", type=int, default=2400, help="抽样总条数（默认 2400）")
    parser.add_argument("--slices-per-chat", type=int, default=24, help="每群均匀切分的时间锚点数")
    parser.add_argument("--slice-limit", type=int, default=250, help="每个时间锚点拉取的消息上限")
    parser.add_argument("--context-window", type=int, default=4, help="携带最近上文条数（对齐线上）")
    parser.add_argument("--context-minutes", type=int, default=30, help="最近上文最大时间窗（分钟）")
    parser.add_argument("--hindsight-window", type=int, default=3, help="打标参考的后续回复条数")
    parser.add_argument("--hindsight-minutes", type=int, default=15, help="后续回复参考窗口（分钟）")
    parser.add_argument("--seed", type=int, default=42, help="随机采样种子")
    parser.add_argument("--llm-model", default=None, help="可选覆盖打标模型（默认取库内全局打分模型）")
    parser.add_argument("--llm-api-base", default=None, help="可选覆盖打标 API Base URL")
    parser.add_argument("--llm-api-key", default=None, help="可选覆盖打标 API Key")
    parser.add_argument("--llm-timeout", type=float, default=30.0, help="单次打标 LLM 超时秒数")
    parser.add_argument("--concurrency", type=int, default=8, help="LLM 并发打标协程数")
    parser.add_argument("--min-teacher-confidence", type=float, default=0.75, help="低置信抽检阈值")
    parser.add_argument(
        "--drop-low-confidence",
        action="store_true",
        help="切分 train/cal/eval 时剔除低于 --min-teacher-confidence 的边界噪声样本（仍会先导出到 low_confidence_review.jsonl）",
    )
    parser.add_argument("--train-ratio", type=float, default=0.60, help="训练集时间切分比例")
    parser.add_argument("--cal-ratio", type=float, default=0.20, help="校准集时间切分比例")
    return parser


async def _run(args: argparse.Namespace) -> None:
    try:
        if args.mode in ("sample", "all"):
            try:
                await global_config_store.load(async_session_factory)
            except Exception as exc:
                logging.getLogger(__name__).warning("预热全局配置失败，使用默认值抽样: %s", exc)
            await sample_candidates(args)
        if args.mode in ("label", "all"):
            await label_candidates(args)
        if args.mode in ("split", "all"):
            export_splits(args)
    finally:
        await close_db_engine()


def main() -> None:
    args = _build_parser().parse_args()
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
