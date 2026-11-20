"""独立部署的纯 `vegaml` `/v1/systemone` Sidecar 服务（兼容 TypeSafe Jev 协议）。

本地启动示例（在 sidecars/vega 目录下）:
  VEGA_POLICY_DIR=./policy VEGA_THREADS=1 uvicorn server:app --host 0.0.0.0 --port 8001
"""

import asyncio
import json
import logging
import os
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from protocol import (
    DEFAULT_MODEL_NAME,
    STAGE1_UTILITY_QUESTIONS,
    build_load_kwargs,
    format_system_one_response,
    validate_model_backbone,
)
from pydantic import BaseModel

_WARMUP_STATE = "预热测试消息：请问这个报错怎么排查？"


def _setup_logger() -> logging.Logger:
    log = logging.getLogger("vega.sidecar")
    if not log.handlers and not logging.getLogger().handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        log.addHandler(handler)
        log.propagate = False
    raw_level = os.environ.get("VEGA_LOG_LEVEL", "INFO").strip().upper()
    log.setLevel(getattr(logging, raw_level, logging.INFO))
    return log


logger = _setup_logger()


@dataclass
class _RuntimeState:
    model: Any = None
    policy: Any = None
    lock: asyncio.Lock | None = None
    mode: str = "zero-shot"


_runtime = _RuntimeState()
_infer_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vega-sidecar")


class SystemOneRequest(BaseModel):
    model: str = DEFAULT_MODEL_NAME
    state: Any
    questions: dict[str, dict[str, Any]]


def _check_auth(authorization: str | None) -> None:
    expected = os.environ.get("VEGA_API_KEY", "").strip()
    if not expected:
        return
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    token = authorization.removeprefix("Bearer ").strip()
    if not secrets.compare_digest(token, expected):
        raise HTTPException(status_code=403, detail="invalid bearer token")


def _parse_policy_verify(raw: str) -> bool | str:
    value = raw.strip().lower()
    if value == "signed":
        return "signed"
    if value in ("0", "false", "no", "off"):
        return False
    return True


def _verify_policy_reader(policy: Any) -> None:
    """防止通用引擎（vega-U）因共享 engine.safetensors 而绕过底座一致性校验。"""
    mismatches: list[str] = []
    cal = getattr(policy, "calibration", None)
    if cal is not None and hasattr(cal, "mismatches"):
        mismatches.extend(cal.mismatches(policy.model))

    expected_reader = (getattr(policy, "manifest", None) or {}).get("reader")
    eng_cfg = getattr(getattr(policy.model, "engine", None), "cfg", None) or {}
    loaded_reader = eng_cfg.get("backbone_name")
    if expected_reader and loaded_reader and expected_reader != loaded_reader:
        msg = f"policy trained on reader {expected_reader!r}, loaded reader is {loaded_reader!r}"
        if msg not in mismatches:
            mismatches.append(msg)

    if mismatches:
        raise RuntimeError(
            "Policy 与当前加载的底座模型不匹配（请通过 VEGA_MODEL 或 VEGA_BACKBONE 显式指定训练时所用的底座）: "
            + "; ".join(mismatches)
        )


def _load_runtime() -> tuple[Any, Any, str]:
    import vegaml

    # VEGA_MODEL -> vegaml.load(repo_or_path): Vega 决策引擎 Checkpoint / 预设变体（非纯 LLM 仓库）
    model_spec = os.environ.get("VEGA_MODEL", "").strip() or None
    # VEGA_BACKBONE -> vegaml.load(..., backbone=...): 冻结 LLM 底座模型（AutoModelForCausalLM）
    backbone = os.environ.get("VEGA_BACKBONE", "").strip() or None
    validate_model_backbone(model_spec, backbone)
    policy_dir = os.environ.get("VEGA_POLICY_DIR", "").strip()
    verify = _parse_policy_verify(os.environ.get("VEGA_POLICY_VERIFY", "true"))

    load_kw = build_load_kwargs(
        backbone=backbone,
        device=os.environ.get("VEGA_DEVICE"),
        threads=os.environ.get("VEGA_THREADS"),
        quantize=os.environ.get("VEGA_QUANTIZE"),
        max_len=os.environ.get("VEGA_MAX_LEN"),
    )

    if policy_dir:
        explicit_model = vegaml.load(model_spec, **load_kw) if (model_spec or backbone) else None
        policy_kw = {} if explicit_model is not None else load_kw
        policy = vegaml.load_policy(
            policy_dir,
            model=explicit_model,
            verify=verify,
            **policy_kw,
        )
        if verify:
            _verify_policy_reader(policy)
        logger.info("Loaded vegaml policy from %s: verified=%s", policy_dir, policy.verified)
        return policy.model, policy, "policy"

    model = vegaml.load(model_spec, **load_kw)
    logger.info("Loaded vegaml zero-shot model: %s", model)
    return model, None, "zero-shot"


def _extract_target_preview(state: Any, limit: int = 60) -> str:
    text = str(state or "").strip()
    marker = "[待判断消息]\n"
    if marker in text:
        text = text.split(marker)[-1]
    single_line = " ".join(text.splitlines()).strip()
    if len(single_line) <= limit:
        return single_line
    return f"{single_line[:limit]}..."


def _log_system_one_decision(
    req_state: Any,
    formatted: dict[str, Any],
    raw_result: dict[str, Any],
    latency_ms: float,
) -> None:
    answers = formatted.get("answers") or {}
    first_ans = next(iter(answers.values()), {}) if isinstance(answers, dict) else {}
    if not isinstance(first_ans, dict):
        first_ans = {}
    tokens = (formatted.get("usage") or {}).get("input_tokens")
    logger.info(
        "[systemone] mode=%s model=%s latency=%.1fms tokens=%s choice=%s probs=%s "
        "readout=%s route=%s abstain=%s outbound=%s target=%r",
        _runtime.mode,
        formatted.get("model"),
        latency_ms,
        tokens,
        first_ans.get("choice"),
        first_ans.get("probabilities"),
        first_ans.get("x_vega_readout"),
        first_ans.get("x_vega_route"),
        first_ans.get("x_vega_abstain"),
        first_ans.get("x_vega_outbound"),
        _extract_target_preview(req_state),
    )
    _append_answer_log(req_state, raw_result, formatted, latency_ms)


def _append_answer_log(
    req_state: Any,
    raw_result: dict[str, Any],
    formatted: dict[str, Any],
    latency_ms: float,
) -> None:
    raw_path = os.environ.get("VEGA_ANSWER_LOG_PATH", "").strip()
    if not raw_path:
        return
    record = {
        "ts": datetime.now(UTC).isoformat(),
        "mode": _runtime.mode,
        "model": formatted.get("model"),
        "latency_ms": round(latency_ms, 2),
        "n_tokens": raw_result.get("n_tokens"),
        "state": req_state,
        "answers": raw_result.get("answers"),
        "formatted_answers": formatted.get("answers"),
    }
    try:
        target = Path(raw_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as exc:
        logger.warning("写入 Vega 推理审计日志失败 (%s): %s", raw_path, exc)


def _run_decide(state: Any, questions: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if _runtime.policy is not None:
        return _runtime.policy.decide(state, questions)

    from vegaml.policy import normalise_questions

    normalized = normalise_questions(questions)
    return _runtime.model.decide(state, normalized)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    model, policy, mode = _load_runtime()
    _runtime.model = model
    _runtime.policy = policy
    _runtime.mode = mode
    _runtime.lock = asyncio.Lock()

    if os.environ.get("VEGA_WARMUP", "1").strip().lower() not in ("0", "false", "no"):
        try:
            _run_decide(_WARMUP_STATE, STAGE1_UTILITY_QUESTIONS)
        except Exception as exc:
            logger.warning("Vega 预热推理失败，跳过预热继续启动: %s", exc)

    try:
        yield
    finally:
        _infer_pool.shutdown(wait=False)


app = FastAPI(title="MemoFlow Vega System-One Sidecar", lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "loaded": _runtime.model is not None,
        "mode": _runtime.mode,
    }


@app.get("/v1/model")
async def model_info(
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _check_auth(authorization)
    if _runtime.model is None:
        raise HTTPException(status_code=503, detail="model not ready")

    eng = getattr(_runtime.model, "engine", None)
    cfg = getattr(eng, "cfg", {}) or {}
    policy = _runtime.policy
    return {
        "mode": _runtime.mode,
        "backbone": cfg.get("backbone_name"),
        "max_len": cfg.get("max_len"),
        "threads": getattr(eng, "threads", None),
        "quantized": getattr(getattr(eng, "perc", None), "quantized", None),
        "heads": sorted(getattr(_runtime.model, "heads", {})),
        "policy": (
            None
            if policy is None
            else {
                "source": policy.source,
                "verified": policy.verified,
                "outbound": policy.thresholds().get("outbound"),
            }
        ),
    }


def _infer_timeout_seconds() -> float | None:
    raw = os.environ.get("VEGA_INFER_TIMEOUT", "30.0").strip()
    if not raw:
        return None
    try:
        val = float(raw)
        return val if val > 0 else None
    except ValueError:
        return 30.0


@app.post("/v1/systemone")
async def systemone(
    req: SystemOneRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _check_auth(authorization)
    if _runtime.model is None or _runtime.lock is None:
        raise HTTPException(status_code=503, detail="model not ready")

    loop = asyncio.get_running_loop()
    start_t = time.perf_counter()
    timeout_s = _infer_timeout_seconds()
    try:
        async with _runtime.lock:
            coro = loop.run_in_executor(_infer_pool, _run_decide, req.state, req.questions)
            raw_result = await asyncio.wait_for(coro, timeout=timeout_s)
    except TimeoutError as exc:
        logger.warning(
            "[systemone] 推理超时 (mode=%s, timeout=%ss, target=%r)",
            _runtime.mode,
            timeout_s,
            _extract_target_preview(req.state),
        )
        raise HTTPException(status_code=504, detail="vega inference timeout") from exc
    except (ValueError, RuntimeError) as exc:
        logger.warning(
            "[systemone] 推理异常 (mode=%s, target=%r): %s",
            _runtime.mode,
            _extract_target_preview(req.state),
            exc,
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    latency_ms = (time.perf_counter() - start_t) * 1000.0
    strict = os.environ.get("VEGA_JEV_STRICT", "0").strip().lower() in ("1", "true", "yes")
    formatted = format_system_one_response(
        raw_result,
        req.questions,
        req.model or DEFAULT_MODEL_NAME,
        strict=strict,
    )
    _log_system_one_decision(req.state, formatted, raw_result, latency_ms)
    return formatted
