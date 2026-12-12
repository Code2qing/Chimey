"""HybridSearch Stage-2 Cross-Encoder Rerank HTTP 协议适配模块（Cohere / Cloudflare 兼容）。"""

from typing import Any

import httpx


def is_cloudflare_rerank(api_base: str | None, model: str | None) -> bool:
    """判断当前配置是否应使用 Cloudflare Workers AI Rerank 协议。"""
    return "api.cloudflare.com" in (api_base or "") or bool(model and model.startswith("@cf/"))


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


def build_rerank_request(
    api_base: str,
    model: str | None,
    query: str,
    documents: list[str],
    top_n: int,
) -> tuple[str, dict[str, Any], bool]:
    """根据上游协议构造 (endpoint, payload, is_cloudflare)。"""
    if is_cloudflare_rerank(api_base, model):
        endpoint = build_cloudflare_rerank_endpoint(api_base, model)
        payload = {"query": query, "contexts": [{"text": doc} for doc in documents]}
        return endpoint, payload, True

    endpoint = f"{api_base.rstrip('/')}/rerank"
    payload = {
        "model": model,
        "query": query,
        "documents": documents,
        "top_n": top_n,
        "return_documents": False,
    }
    return endpoint, payload, False


def _extract_raw_rerank_items(data: dict[str, Any], is_cf: bool) -> Any:
    """从 Cloudflare 或标准 Cohere/SiliconFlow/TEI 响应体提取评分列表。"""
    if not is_cf:
        return data.get("results")
    res_val = data.get("result")
    return res_val.get("response") if isinstance(res_val, dict) else res_val


def parse_rerank_response(
    data: dict[str, Any],
    candidates: list[dict[str, Any]],
    top_n: int,
    is_cf: bool,
) -> list[dict[str, Any]]:
    """统一解析不同 Rerank 供应商返回的索引与相关性分值，并按降序截取 top_n。"""
    raw_list = _extract_raw_rerank_items(data, is_cf)
    if not isinstance(raw_list, list):
        return candidates[:top_n]
    idx_key = "id" if is_cf else "index"
    score_key = "score" if is_cf else "relevance_score"

    reranked: list[dict[str, Any]] = []
    for item_raw in raw_list:
        if not isinstance(item_raw, dict):
            continue
        idx, score = item_raw.get(idx_key), item_raw.get(score_key)
        if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(candidates):
            merged = dict(candidates[idx])
            merged["relevance_score"] = float(score) if score is not None else 0.0
            reranked.append(merged)

    reranked.sort(key=lambda x: x.get("relevance_score", 0.0), reverse=True)
    return reranked[:top_n] if reranked else candidates[:top_n]


async def execute_rerank_request(
    api_base: str | None,
    api_key: str | None,
    model: str | None,
    query: str,
    candidates: list[dict[str, Any]],
    top_n: int = 3,
) -> list[dict[str, Any]]:
    """发起 Rerank HTTP 请求并解析重排候选分块。"""
    clean_base = (api_base or "").strip()
    clean_key = (api_key or "").strip()
    clean_model = (model or "").strip()
    if not clean_key or not clean_base or not clean_model:
        return candidates[:top_n]
    documents = [c["raw_content"] for c in candidates]
    endpoint, payload, is_cf = build_rerank_request(clean_base, clean_model, query, documents, top_n)
    headers = {"Authorization": f"Bearer {clean_key}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=8.0) as client:
        resp = await client.post(endpoint, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
    return parse_rerank_response(data, candidates, top_n, is_cf)
