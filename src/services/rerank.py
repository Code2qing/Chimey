"""HybridSearch Stage-2 Cross-Encoder Rerank HTTP 协议适配模块（Cloudflare / DashScope / Voyage / 通用兼容）。"""

import time
from typing import Any

import httpx

from src.i18n import LOCALE_EN, normalize_locale, t
from src.services.llm.base import build_http_timeout
from src.services.llm.errors import raise_for_llm_status
from src.services.llm.factory import get_shared_http_client


def is_cloudflare_rerank(api_base: str | None, model: str | None) -> bool:
    """判断当前配置是否应使用 Cloudflare Workers AI Rerank 协议。"""
    return "api.cloudflare.com" in (api_base or "").lower() or bool(model and model.startswith("@cf/"))


def is_dashscope_rerank(api_base: str | None) -> bool:
    """判断是否使用阿里云百炼 DashScope 原生 Rerank 端点协议。"""
    base = (api_base or "").lower()
    return "dashscope.aliyuncs.com" in base and "/services/rerank/" in base


def is_voyage_rerank(api_base: str | None) -> bool:
    """判断是否使用 Voyage AI Rerank 协议。"""
    return "api.voyageai.com" in (api_base or "").lower()


def detect_rerank_protocol(api_base: str | None, model: str | None) -> str:
    """识别当前 Rerank 配置对应的上游协议类型。"""
    if is_cloudflare_rerank(api_base, model):
        return "cloudflare"
    if is_dashscope_rerank(api_base):
        return "dashscope"
    if is_voyage_rerank(api_base):
        return "voyage"
    return "standard"


def build_cloudflare_rerank_endpoint(api_base: str, model: str | None) -> str:
    """规范化 Cloudflare Workers AI /ai/run/{model} 接口路径。"""
    base = api_base.rstrip("/")
    clean_model = (model or "").strip()
    if not clean_model or base.endswith(clean_model):
        return base
    if base.endswith("/run"):
        return f"{base}/{clean_model}"
    if base.endswith("/ai"):
        return f"{base}/run/{clean_model}"
    return f"{base}/{clean_model}"


def build_standard_rerank_endpoint(api_base: str) -> str:
    """规范化标准 /rerank 端点（若已包含 /rerank 或 /reranks 则不再重复拼接）。"""
    base = api_base.strip().rstrip("/")
    low = base.lower()
    if low.endswith("/rerank") or low.endswith("/reranks"):
        return base
    return f"{base}/rerank"


def build_rerank_request(
    api_base: str,
    model: str | None,
    query: str,
    documents: list[str],
    top_n: int,
) -> tuple[str, dict[str, Any], bool]:
    """根据上游协议构造 (endpoint, payload, is_cloudflare)。"""
    protocol = detect_rerank_protocol(api_base, model)
    if protocol == "cloudflare":
        endpoint = build_cloudflare_rerank_endpoint(api_base, model)
        payload: dict[str, Any] = {
            "query": query,
            "contexts": [{"text": doc} for doc in documents],
            "top_k": top_n,
        }
        return endpoint, payload, True

    if protocol == "dashscope":
        endpoint = api_base.strip().rstrip("/")
        payload = {
            "model": model,
            "input": {"query": query, "documents": documents},
            "parameters": {"top_n": top_n, "return_documents": False},
        }
        return endpoint, payload, False

    if protocol == "voyage":
        endpoint = build_standard_rerank_endpoint(api_base)
        payload = {
            "model": model,
            "query": query,
            "documents": documents,
            "top_k": top_n,
        }
        return endpoint, payload, False

    endpoint = build_standard_rerank_endpoint(api_base)
    payload = {
        "model": model,
        "query": query,
        "documents": documents,
        "top_n": top_n,
        "return_documents": False,
    }
    return endpoint, payload, False


def _extract_raw_rerank_items(data: Any, is_cf: bool) -> Any:
    """容错提取不同厂商响应体中的评分列表（兼容 CF / Cohere / SiliconFlow / Jina / Voyage / DashScope / TEI）。"""
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return None
    if is_cf:
        res_val = data.get("result")
        return res_val.get("response") if isinstance(res_val, dict) else res_val
    for key in ("results", "data"):
        if isinstance(data.get(key), list):
            return data[key]
    output = data.get("output")
    if isinstance(output, dict) and isinstance(output.get("results"), list):
        return output["results"]
    res_val = data.get("result")
    if isinstance(res_val, dict) and isinstance(res_val.get("response"), list):
        return res_val["response"]
    if isinstance(res_val, list):
        return res_val
    return None


def _extract_item_index_and_score(item_raw: dict[str, Any], is_cf: bool) -> tuple[Any, Any]:
    if is_cf:
        idx = item_raw.get("id") if "id" in item_raw else item_raw.get("index")
        score = item_raw.get("score") if "score" in item_raw else item_raw.get("relevance_score")
        return idx, score
    idx = item_raw.get("index") if "index" in item_raw else item_raw.get("id")
    score = (
        item_raw.get("relevance_score")
        if "relevance_score" in item_raw
        else item_raw.get("score")
    )
    return idx, score


def parse_rerank_response(
    data: Any,
    candidates: list[dict[str, Any]],
    top_n: int,
    is_cf: bool,
) -> list[dict[str, Any]]:
    """统一解析不同 Rerank 供应商返回的索引与相关性分值，并按降序截取 top_n。"""
    raw_list = _extract_raw_rerank_items(data, is_cf)
    if not isinstance(raw_list, list):
        return candidates[:top_n]

    reranked: list[dict[str, Any]] = []
    for item_raw in raw_list:
        if not isinstance(item_raw, dict):
            continue
        idx, score = _extract_item_index_and_score(item_raw, is_cf)
        if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(candidates):
            merged = dict(candidates[idx])
            merged["relevance_score"] = float(score) if score is not None else 0.0
            reranked.append(merged)

    reranked.sort(key=lambda x: x.get("relevance_score", 0.0), reverse=True)
    return reranked[:top_n] if reranked else candidates[:top_n]


async def _post_rerank_with_compat(
    client: httpx.AsyncClient,
    endpoint: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
) -> httpx.Response:
    req_timeout = build_http_timeout(timeout)
    resp = await client.post(endpoint, json=payload, headers=headers, timeout=req_timeout)
    if resp.status_code in (400, 422) and "return_documents" in payload:
        body_low = (resp.text or "").lower()
        if any(tok in body_low for tok in ("return_documents", "extra", "unexpected", "unknown")):
            minimal = {k: v for k, v in payload.items() if k != "return_documents"}
            resp = await client.post(endpoint, json=minimal, headers=headers, timeout=req_timeout)
    return resp


def _extract_candidate_document(candidate: dict[str, Any]) -> str:
    """兼容提取候选分块文本（优先读取 content，兼容历史测试中的 raw_content）。"""
    if "content" in candidate:
        return str(candidate["content"])
    return str(candidate.get("raw_content", ""))


async def execute_rerank_request(
    api_base: str | None,
    api_key: str | None,
    model: str | None,
    query: str,
    candidates: list[dict[str, Any]],
    top_n: int = 3,
    timeout: float = 8.0,
) -> list[dict[str, Any]]:
    """发起 Rerank HTTP 请求并解析重排候选分块。"""
    clean_base = (api_base or "").strip()
    clean_key = (api_key or "").strip()
    clean_model = (model or "").strip()
    if not clean_key or not clean_base or not clean_model:
        return candidates[:top_n]
    documents = [_extract_candidate_document(c) for c in candidates]
    endpoint, payload, is_cf = build_rerank_request(clean_base, clean_model, query, documents, top_n)
    headers = {"Authorization": f"Bearer {clean_key}", "Content-Type": "application/json"}
    client = get_shared_http_client()
    resp = await _post_rerank_with_compat(client, endpoint, payload, headers, timeout)
    resp.raise_for_status()
    data = resp.json()
    return parse_rerank_response(data, candidates, top_n, is_cf)


async def test_rerank_connection(
    api_base: str | None,
    api_key: str | None,
    model: str | None,
    timeout: float = 10.0,
    *,
    locale: str | None = None,
) -> tuple[float, float]:
    """用 2 条测试文档实测 Rerank 连通性与响应解析，返回 (Top1 得分, 耗时秒数)。"""
    clean_base = (api_base or "").strip()
    clean_key = (api_key or "").strip()
    clean_model = (model or "").strip()
    if not clean_base or not clean_model:
        raise ValueError(t("ret.err.rerank_not_configured", locale))
    if not clean_key:
        raise ValueError(t("ret.err.rerank_key_missing", locale))

    is_en = normalize_locale(locale) == LOCALE_EN
    if is_en:
        samples = [
            {"id": 1, "content": "Everyone agreed to meet at 7 PM downstairs for hotpot tonight."},
            {"id": 2, "content": "PostgreSQL 18 index upgrade and backup scripts were pushed to the repo."},
        ]
        query = "What are we eating tonight?"
    else:
        samples = [
            {"id": 1, "content": "今晚大家约好七点在公司楼下吃重庆老火锅。"},
            {"id": 2, "content": "PostgreSQL 18 索引升级与备份脚本已经提交到仓库。"},
        ]
        query = "晚上吃什么？"
    endpoint, payload, is_cf = build_rerank_request(
        clean_base,
        clean_model,
        query=query,
        documents=[s["content"] for s in samples],
        top_n=2,
    )
    headers = {"Authorization": f"Bearer {clean_key}", "Content-Type": "application/json"}
    client = get_shared_http_client()
    t_start = time.perf_counter()
    resp = await _post_rerank_with_compat(client, endpoint, payload, headers, timeout)
    elapsed = time.perf_counter() - t_start
    raise_for_llm_status(resp, t("ret.err.rerank_label", locale), locale=locale)
    try:
        data = resp.json()
    except Exception as exc:
        raise ValueError(t("ret.err.rerank_non_json", locale, error=exc)) from exc
    raw_list = _extract_raw_rerank_items(data, is_cf)
    if not isinstance(raw_list, list) or not raw_list:
        raise ValueError(t("ret.err.rerank_empty_results", locale))
    parsed = parse_rerank_response(data, samples, top_n=2, is_cf=is_cf)
    top_score = float(parsed[0].get("relevance_score", 0.0)) if parsed else 0.0
    return top_score, elapsed
