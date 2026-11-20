from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.proactive.system_one import (
    STAGE1_UTILITY_QUESTIONS,
    SystemOneClient,
    build_stage1_state,
    normalize_system_one_endpoint,
    parse_system_one_response,
)


def test_normalize_system_one_endpoint():
    assert normalize_system_one_endpoint("http://127.0.0.1:8001") == "http://127.0.0.1:8001/v1/systemone"
    assert normalize_system_one_endpoint("https://api.typesafe.ai/v1/") == "https://api.typesafe.ai/v1/systemone"
    assert normalize_system_one_endpoint("https://api.typesafe.ai/v1/systemone") == "https://api.typesafe.ai/v1/systemone"


def test_build_stage1_state():
    assert build_stage1_state("Alice", "hello") == "Alice: hello"
    state = build_stage1_state("Bob", "一直502", ["Alice: 在搭反代"])
    assert "[最近上文]" in state
    assert "Alice: 在搭反代" in state
    assert "[待判断消息]" in state
    assert "Bob: 一直502" in state


def test_parse_system_one_response_jev_and_vega():
    # 1. 标准 TypeSafe Jev 响应（无 Vega 扩展字段）
    jev_resp = {
        "model": "jev-latest",
        "answers": {
            "intent": {
                "type": "choice",
                "choice": "utility",
                "confidence": 0.44,
                "probabilities": {"chat": 0.28, "utility": 0.72},
            }
        },
        "usage": {"input_tokens": 50, "output_tokens": 4},
    }
    d1 = parse_system_one_response(jev_resp, threshold=0.60)
    assert d1 is not None
    assert d1.matched is True
    assert d1.choice == "utility"
    assert d1.utility_prob == pytest.approx(0.72)

    d_low = parse_system_one_response(jev_resp, threshold=0.80)
    assert d_low is not None
    assert d_low.matched is False

    # 2. Vega 响应：abstain=True 直接否决
    vega_abstain = {
        "model": "vega-stage1",
        "answers": {
            "intent": {
                "type": "choice",
                "choice": "utility",
                "confidence": 0.5,
                "probabilities": {"chat": 0.1, "utility": 0.9},
                "x_vega_abstain": True,
                "x_vega_route": "review",
            }
        },
        "usage": {"input_tokens": 40, "output_tokens": 4},
    }
    d2 = parse_system_one_response(vega_abstain, threshold=0.60)
    assert d2 is not None
    assert d2.matched is False
    assert d2.abstain is True

    # 3. Vega 响应：outbound=True (OOD 分布外) 即使概率很高也直接否决
    vega_outbound = {
        "model": "vega-stage1",
        "answers": {
            "intent": {
                "type": "choice",
                "choice": "utility",
                "confidence": 0.9,
                "probabilities": {"chat": 0.05, "utility": 0.95},
                "x_vega_abstain": False,
                "x_vega_outbound": True,
                "x_vega_route": "review",
            }
        },
        "usage": {"input_tokens": 35, "output_tokens": 0},
    }
    d_ood = parse_system_one_response(vega_outbound, threshold=0.60)
    assert d_ood is not None
    assert d_ood.matched is False
    assert d_ood.outbound is True

    # 4. Vega 响应：route="auto" 且非 abstain/outbound 放行
    vega_auto = {
        "answers": {
            "intent": {
                "type": "choice",
                "choice": "utility",
                "probabilities": {"chat": 0.42, "utility": 0.58},
                "x_vega_abstain": False,
                "x_vega_route": "auto",
            }
        }
    }
    d3 = parse_system_one_response(vega_auto, threshold=0.60)
    assert d3 is not None
    assert d3.matched is True
    assert d3.route == "auto"


@pytest.mark.asyncio
async def test_system_one_client_request_contract_and_fallback():
    client = SystemOneClient(
        enabled=True,
        endpoint_url="http://127.0.0.1:8001",
        api_key=None,
        model="vega-stage1",
        timeout=1.5,
        threshold=0.6,
    )
    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json.return_value = {
        "model": "vega-stage1",
        "answers": {
            "intent": {
                "type": "choice",
                "choice": "utility",
                "confidence": 0.7,
                "probabilities": {"chat": 0.15, "utility": 0.85},
            }
        },
        "usage": {"input_tokens": 30, "output_tokens": 0},
    }
    mock_http = AsyncMock()
    mock_http.post.return_value = mock_resp
    mock_cm = AsyncMock()
    mock_cm.__aenter__.return_value = mock_http

    with patch("src.services.proactive.system_one.httpx.AsyncClient", return_value=mock_cm):
        res = await client.evaluate_utility("Alice", "怎么装 pgvector", ["Bob: 刚装完 postgres"])

    assert res is not None
    assert res.matched is True
    call_kwargs = mock_http.post.call_args
    assert call_kwargs.args[0] == "http://127.0.0.1:8001/v1/systemone"
    assert call_kwargs.kwargs["headers"] == {"Content-Type": "application/json"}
    assert call_kwargs.kwargs["json"]["model"] == "vega-stage1"
    assert call_kwargs.kwargs["json"]["questions"] == STAGE1_UTILITY_QUESTIONS

    # 网络异常时优雅降级返回 None
    mock_http.post.side_effect = RuntimeError("connection refused")
    with patch("src.services.proactive.system_one.httpx.AsyncClient", return_value=mock_cm):
        res_err = await client.evaluate_utility("Alice", "怎么装 pgvector")
    assert res_err is None


class _StubAsyncClient:
    def __init__(self, response, recorded_headers: list[dict[str, str]]):
        self._response = response
        self._recorded_headers = recorded_headers

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, json=None, headers=None):
        self._recorded_headers.append(headers or {})
        return self._response


def test_system_one_default_timeout_review_route_and_non_dict():
    assert SystemOneClient(enabled=True, endpoint_url="http://127.0.0.1:8001").timeout == 5.0

    review_resp = {
        "answers": {
            "intent": {
                "choice": "utility",
                "probabilities": {"chat": 0.35, "utility": 0.65},
                "x_vega_route": "review",
            }
        }
    }
    assert parse_system_one_response(review_resp, threshold=0.60).matched is True
    assert parse_system_one_response(review_resp, threshold=0.70).matched is False
    assert parse_system_one_response(["not-a-dict"], threshold=0.60) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_system_one_client_auth_header_and_error_fallbacks():
    from unittest.mock import MagicMock, patch

    import httpx

    client = SystemOneClient(
        enabled=True, endpoint_url="http://127.0.0.1:8001", api_key="secret-token"
    )
    req_headers: list[dict[str, str]] = []
    resp = MagicMock()
    resp.raise_for_status.side_effect = httpx.HTTPStatusError(
        "500", request=httpx.Request("POST", "http://127.0.0.1:8001/v1/systemone"), response=resp
    )
    with patch(
        "src.services.proactive.system_one.httpx.AsyncClient",
        side_effect=lambda *a, **kw: _StubAsyncClient(resp, req_headers),
    ):
        assert await client.evaluate_utility("Alice", "怎么配置") is None
    assert req_headers == [{"Content-Type": "application/json", "Authorization": "Bearer secret-token"}]

    resp.raise_for_status = MagicMock()
    resp.json.side_effect = ValueError("bad json")
    with patch(
        "src.services.proactive.system_one.httpx.AsyncClient",
        side_effect=lambda *a, **kw: _StubAsyncClient(resp, []),
    ):
        assert await client.evaluate_utility("Alice", "怎么配置") is None


def test_vega_is_utility_triggered_handles_formatted_x_vega_keys():
    from sidecars.vega.protocol import is_utility_triggered

    assert is_utility_triggered(
        {"choice": "utility", "probabilities": {"utility": 0.4}, "x_vega_route": "auto"},
        threshold=0.9,
    ) is True
    assert is_utility_triggered(
        {"choice": "utility", "probabilities": {"utility": 0.99}, "x_vega_abstain": True},
        threshold=0.5,
    ) is False
    assert is_utility_triggered(
        {"choice": "utility", "probabilities": {"utility": 0.99}, "x_vega_outbound": True},
        threshold=0.5,
    ) is False


def test_vega_sidecar_protocol_roundtrip_and_strict_mode():
    from sidecars.vega.protocol import (
        STAGE1_UTILITY_QUESTIONS as SIDECAR_QUESTIONS,
    )
    from sidecars.vega.protocol import (
        build_load_kwargs,
        format_system_one_response,
        is_utility_triggered,
        validate_model_backbone,
    )

    assert SIDECAR_QUESTIONS == STAGE1_UTILITY_QUESTIONS

    # 1. 常规非严格模式：vegaml 原始响应 -> /v1/systemone -> MemoFlow 解析
    raw_vegaml = {
        "answers": {
            "intent": {
                "choice": "utility",
                "probs": {"chat": 0.15, "utility": 0.85},
                "confidence": 0.85,
                "route": "auto",
                "abstain": False,
                "readout": "ttt",
                "prediction_set": ["utility"],
            }
        },
        "n_tokens": 48,
    }
    wire = format_system_one_response(
        raw_vegaml, STAGE1_UTILITY_QUESTIONS, "vega-stage1", strict=False
    )
    ans = wire["answers"]["intent"]
    assert ans["type"] == "choice"
    assert ans["probabilities"] == {"chat": 0.15, "utility": 0.85}
    assert ans["confidence"] == pytest.approx(0.7)
    assert ans["x_answer_confidence"] == pytest.approx(0.85)
    assert ans["x_vega_route"] == "auto"
    assert ans["x_vega_abstain"] is False
    assert wire["usage"] == {"input_tokens": 48, "output_tokens": 0}

    parsed = parse_system_one_response(wire, threshold=0.90)
    assert parsed is not None
    assert parsed.matched is True
    assert is_utility_triggered(raw_vegaml["answers"]["intent"], threshold=0.90) is True

    # 2. outbound=True OOD 样本透传并被 MemoFlow 否决
    raw_ood = {
        "answers": {
            "intent": {
                "choice": "utility",
                "probs": {"chat": 0.02, "utility": 0.98},
                "confidence": 0.98,
                "route": "review",
                "abstain": False,
                "outbound": True,
            }
        },
        "n_tokens": 12,
    }
    wire_ood = format_system_one_response(
        raw_ood, STAGE1_UTILITY_QUESTIONS, "vega-stage1", strict=False
    )
    assert wire_ood["answers"]["intent"]["x_vega_outbound"] is True
    parsed_ood = parse_system_one_response(wire_ood, threshold=0.60)
    assert parsed_ood is not None
    assert parsed_ood.matched is False
    assert parsed_ood.outbound is True
    assert is_utility_triggered(raw_ood["answers"]["intent"], threshold=0.60) is False

    # 3. 严格 Jev 模式剥离所有 x_* 扩展字段
    wire_strict = format_system_one_response(
        raw_vegaml, STAGE1_UTILITY_QUESTIONS, "vega-stage1", strict=True
    )
    strict_ans = wire_strict["answers"]["intent"]
    assert set(strict_ans.keys()) == {"type", "choice", "confidence", "probabilities"}

    # 4. vegaml.load 参数构造与校验
    kw = build_load_kwargs(
        backbone="google/gemma-3-1b-it",
        device="cpu",
        threads="4",
        quantize="int8",
        max_len="4096",
    )
    assert kw == {
        "backbone": "google/gemma-3-1b-it",
        "device": "cpu",
        "threads": 4,
        "quantize": "int8",
        "max_len": 4096,
    }
    with pytest.raises(ValueError):
        build_load_kwargs(threads="0")

    # 5. model 与 backbone 组合校验（合法配合放行，冲突立即拦截）
    validate_model_backbone(None, "google/gemma-3-1b-it")
    validate_model_backbone("4b", None)
    validate_model_backbone("4b", "/data/models/Qwen3.5-4B/")
    validate_model_backbone("./my-attach-dir", "/data/models/CustomLLM")
    with pytest.raises(ValueError, match="冲突"):
        validate_model_backbone("4b", "google/gemma-3-1b-it")
    with pytest.raises(ValueError, match="冲突"):
        validate_model_backbone("0.8b", "/data/models/my-qwen")
