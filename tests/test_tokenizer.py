from types import SimpleNamespace

from src.utils.tokenizer import (
    tokenize_messages_for_search,
    tokenize_query_for_search,
)


def test_tokenize_query_for_search_handles_whitespace_punctuation_and_stopword_fallback():
    assert tokenize_query_for_search("   ") == ""
    assert tokenize_query_for_search("？！[]()   \u3000\u00a0") == ""

    q_tokens = tokenize_query_for_search("去日本旅游的预算").split()
    assert "日本" in q_tokens
    assert "旅游" in q_tokens
    assert "预算" in q_tokens
    assert "的" not in q_tokens

    # 全停用词查询回退保留原词，避免返回空串
    assert tokenize_query_for_search("哈哈") == "哈哈"


def test_tokenize_messages_for_search_obeys_single_message_max_length_without_chunk_cap():
    # 默认全局单条截断为 500 字：超过 500 字尾部不入 search_text，且不限制整块消息条数
    long_text = "前段预算表" + ("测试" * 300) + "超限尾部经费"
    orm_msg = SimpleNamespace(full_name="Alice", username="alice", text=long_text)
    dict_msg = {"full_name": "", "username": "bob_dev", "text": "Docker 18 吃面"}

    tokens = tokenize_messages_for_search([orm_msg, dict_msg]).split()
    assert "alice" in tokens
    assert "预算" in tokens
    assert "预算表" in tokens
    assert "经费" not in tokens
    assert "bob" in tokens
    assert "dev" in tokens
    assert "docker" in tokens
    assert "吃面" in tokens

    # 调大单条截断上限后，原超限尾部词即可进入 search_text
    expanded_tokens = tokenize_messages_for_search([orm_msg], max_message_length=1000).split()
    assert "经费" in expanded_tokens


def test_tokenizer_preserves_multilingual_unicode_and_uses_accurate_query_mode():
    # 日文假名、韩文、西里尔字母与重音拉丁均不被误滤（jieba 对非中文语种按字符切分）
    multi_tokens = set(tokenize_query_for_search("アニメ 한국어 привет café 预算").split())
    assert {"ア", "ニ", "メ", "한", "국", "어", "п", "caf", "é", "预算"}.issubset(multi_tokens)

    # 索引侧 cut_for_search 保留短词提高召回，查询侧精确模式避免拆出跨边界噪声词（如 "算机"）
    index_tokens = tokenize_messages_for_search(
        [SimpleNamespace(full_name="Alice", username="", text="计算机预算表")]
    ).split()
    assert "计算机" in index_tokens
    assert "预算" in index_tokens
    assert "预算表" in index_tokens

    query_tokens = tokenize_query_for_search("计算机 预算").split()
    assert query_tokens == ["计算机", "预算"]
    assert "算机" not in query_tokens
