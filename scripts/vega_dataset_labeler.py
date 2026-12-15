"""Vega Stage 1 候选样本离线 LLM 自动打标与时序数据集切分模块。"""

import argparse
import asyncio
import json
import logging
import os
from collections import Counter
from pathlib import Path
from typing import Any

from scripts.vega_dataset_helpers import (
    build_teacher_messages,
    dedupe_records_by_identity,
    load_jsonl,
    parse_teacher_label,
    row_identity,
    split_chronologically,
    to_fit_row,
    write_jsonl,
)
from src.db.session import async_session_factory
from src.services.billing import GLOBAL_CONFIG_CHAT_ID
from src.services.llm import LLMCompletionRequest, llm_complete
from src.services.llm_config import LLMConfigError, resolve_chat_llm_config
from src.services.llm_types import ResolvedScorerConfig

logger = logging.getLogger("chimey.vega_labeler")


async def _resolve_teacher_config(args: argparse.Namespace) -> ResolvedScorerConfig:
    if args.llm_model:
        api_key = args.llm_api_key or os.environ.get("OPENAI_API_KEY", "")
        api_base = (
            args.llm_api_base
            or os.environ.get("OPENAI_API_BASE", "").strip()
            or "https://api.openai.com/v1"
        )
        return ResolvedScorerConfig(
            model=args.llm_model,
            api_key=api_key,
            api_base=api_base,
        )
    async with async_session_factory() as session:
        try:
            cfg = await resolve_chat_llm_config(session, GLOBAL_CONFIG_CHAT_ID)
            return cfg.effective_scorer
        except LLMConfigError as exc:
            raise SystemExit(
                f"未能从数据库解析默认打分模型 ({exc})，请改用 --llm-model / --llm-api-base / --llm-api-key 指定。"
            ) from None


async def _label_one_item(
    item: dict[str, Any],
    teacher_cfg: ResolvedScorerConfig,
    sem: asyncio.Semaphore,
    timeout: float,
) -> dict[str, Any] | None:
    messages = build_teacher_messages(
        state=item["state"],
        hindsight_replies=item.get("hindsight_replies"),
        chat_title=item.get("chat_title"),
    )
    req = LLMCompletionRequest(
        protocol=teacher_cfg.protocol,
        model=teacher_cfg.model,
        messages=messages,
        api_base=teacher_cfg.api_base or "",
        api_key=teacher_cfg.api_key or "sk-dummy",
        temperature=0.1,
        max_tokens=180,
        timeout=timeout,
        reasoning_effort=teacher_cfg.reasoning_effort,
    )

    async with sem:
        try:
            resp = await llm_complete(req)
            content = resp.choices[0].message.content or ""
        except Exception as exc:
            logger.warning("LLM 打标失败 (%s:%s): %s", item["chat_id"], item["message_id"], exc)
            return None

    parsed = parse_teacher_label(content)
    if parsed is None:
        logger.warning(
            "LLM 输出 JSON 解析失败 (%s:%s): %s", item["chat_id"], item["message_id"], content
        )
        return None

    intent, conf, reason = parsed
    out = dict(item)
    out["intent"] = intent
    out["teacher_confidence"] = conf
    out["teacher_reason"] = reason
    return out


async def _run_label_batches(
    pending: list[dict[str, Any]],
    audit_path: Path,
    teacher_cfg: ResolvedScorerConfig,
    concurrency: int,
    timeout: float,
) -> int:
    sem = asyncio.Semaphore(concurrency)
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    batch_size = max(1, concurrency * 2)
    completed = 0

    with audit_path.open("a", encoding="utf-8") as fh:
        for i in range(0, len(pending), batch_size):
            chunk = pending[i : i + batch_size]
            results = await asyncio.gather(
                *[_label_one_item(item, teacher_cfg, sem, timeout) for item in chunk]
            )
            valid = [res for res in results if res is not None]
            for res in valid:
                fh.write(json.dumps(res, ensure_ascii=False) + "\n")
            fh.flush()
            completed += len(valid)
            logger.info("打标进度: %d / %d", min(i + len(chunk), len(pending)), len(pending))
    return completed


async def label_candidates(args: argparse.Namespace) -> Path:
    """读取 `candidates.jsonl`，使用教师 LLM 断点续标并追加写入 `labeled_audit.jsonl`。"""
    out_dir = Path(args.out_dir)
    candidates_path = out_dir / "candidates.jsonl"
    audit_path = out_dir / "labeled_audit.jsonl"

    candidates = load_jsonl(candidates_path)
    if not candidates:
        raise SystemExit(f"未找到候选样本文件 {candidates_path}，请先执行 --mode sample。")

    existing = dedupe_records_by_identity(load_jsonl(audit_path))
    done_keys = {row_identity(int(r["chat_id"]), int(r["message_id"])) for r in existing}
    pending = [
        item
        for item in candidates
        if row_identity(int(item["chat_id"]), int(item["message_id"])) not in done_keys
    ]
    if not pending:
        logger.info("所有 %d 条样本均已打标完成，直接进入切分阶段。", len(candidates))
        return audit_path

    teacher_cfg = await _resolve_teacher_config(args)
    logger.info(
        "使用教师模型 %s 开始打标（待处理 %d / 已缓存 %d，并发=%d）",
        teacher_cfg.model,
        len(pending),
        len(existing),
        args.concurrency,
    )
    completed = await _run_label_batches(
        pending, audit_path, teacher_cfg, args.concurrency, args.llm_timeout
    )
    logger.info("本次新增打标 %d 条 -> %s", completed, audit_path)
    return audit_path


def _safe_confidence(record: dict[str, Any]) -> float:
    raw = record.get("teacher_confidence")
    if raw is None:
        return 1.0
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 1.0


def _validate_audit_records(records: list[dict[str, Any]]) -> None:
    for idx, rec in enumerate(records, start=1):
        missing = [k for k in ("chat_id", "message_id", "state") if rec.get(k) is None]
        if missing:
            raise SystemExit(
                f"labeled_audit.jsonl 第 {idx} 条有效记录缺少必填字段 {missing}，请修正后重试。"
            )


def _log_split_summary(
    records: list[dict[str, Any]],
    split_source: list[dict[str, Any]],
    train_raw: list[dict[str, Any]],
    cal_raw: list[dict[str, Any]],
    eval_raw: list[dict[str, Any]],
    low_conf_count: int,
    drop_low_conf: bool,
) -> None:
    raw_utility = sum(1 for r in records if r.get("intent") == "utility")
    dist = Counter(r.get("intent", "chat") for r in split_source)
    logger.info(
        "切分导出完成：raw=%d(utility=%d) -> total=%d(分布=%s, 已过滤低置信=%s) | "
        "train=%d(utility=%d) | cal=%d(utility=%d) | eval=%d(utility=%d) | 待复核低置信=%d",
        len(records),
        raw_utility,
        len(split_source),
        dict(dist),
        drop_low_conf,
        len(train_raw),
        sum(1 for r in train_raw if r.get("intent") == "utility"),
        len(cal_raw),
        sum(1 for r in cal_raw if r.get("intent") == "utility"),
        len(eval_raw),
        sum(1 for r in eval_raw if r.get("intent") == "utility"),
        low_conf_count,
    )


def export_splits(args: argparse.Namespace) -> None:
    """将 `labeled_audit.jsonl` 按 `(chat_id, bucket)` 分层内时序切分为训练/校准/测试集。"""
    out_dir = Path(args.out_dir)
    audit_path = out_dir / "labeled_audit.jsonl"
    raw_records = load_jsonl(audit_path)
    if not raw_records:
        raise SystemExit(f"未找到已打标文件 {audit_path}，请先执行 --mode label。")

    _validate_audit_records(raw_records)
    records = dedupe_records_by_identity(raw_records)
    low_conf = [r for r in records if _safe_confidence(r) < args.min_teacher_confidence]
    write_jsonl(out_dir / "low_confidence_review.jsonl", low_conf)

    drop_low_conf = bool(getattr(args, "drop_low_confidence", False))
    split_source = (
        [r for r in records if _safe_confidence(r) >= args.min_teacher_confidence]
        if drop_low_conf
        else records
    )
    if not split_source:
        raise SystemExit(
            "过滤低置信样本后无剩余记录，请降低 --min-teacher-confidence 或关闭 --drop-low-confidence。"
        )

    train_raw, cal_raw, eval_raw = split_chronologically(
        split_source, train_ratio=args.train_ratio, cal_ratio=args.cal_ratio
    )
    write_jsonl(out_dir / "train.jsonl", [to_fit_row(r) for r in train_raw])
    write_jsonl(out_dir / "cal.jsonl", [to_fit_row(r) for r in cal_raw])
    write_jsonl(out_dir / "eval.jsonl", [to_fit_row(r) for r in eval_raw])
    _log_split_summary(
        records, split_source, train_raw, cal_raw, eval_raw, len(low_conf), drop_low_conf
    )
