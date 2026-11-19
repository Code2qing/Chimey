"""独立部署的纯 `vegaml` `/v1/systemone` Sidecar 服务（兼容 TypeSafe Jev 协议）。

本地启动示例（在 sidecars/vega 目录下）:
  VEGA_POLICY_DIR=./policy VEGA_THREADS=1 uvicorn server:app --host 0.0.0.0 --port 8001
"""

import asyncio
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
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
        print(f"Loaded vegaml policy from {policy_dir}: verified={policy.verified}")
        return policy.model, policy, "policy"

    model = vegaml.load(model_spec, **load_kw)
    print(f"Loaded vegaml zero-shot model: {model}")
    return model, None, "zero-shot"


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
        _run_decide(_WARMUP_STATE, STAGE1_UTILITY_QUESTIONS)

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


@app.post("/v1/systemone")
async def systemone(
    req: SystemOneRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _check_auth(authorization)
    if _runtime.model is None or _runtime.lock is None:
        raise HTTPException(status_code=503, detail="model not ready")

    loop = asyncio.get_running_loop()
    try:
        async with _runtime.lock:
            raw_result = await loop.run_in_executor(
                _infer_pool, _run_decide, req.state, req.questions
            )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    strict = os.environ.get("VEGA_JEV_STRICT", "0").strip().lower() in ("1", "true", "yes")
    return format_system_one_response(
        raw_result,
        req.questions,
        req.model or DEFAULT_MODEL_NAME,
        strict=strict,
    )
