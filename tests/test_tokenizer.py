from types import SimpleNamespace

from src.utils.tokenizer import (
    clean_chunk_raw_content,
    tokenize_chunk_for_search,
    tokenize_messages_for_search,
    tokenize_query_for_search,
)


def test_clean_chunk_raw_content_strips_metadata_and_keeps_speaker_and_body():
    raw = (
        "[message_id: 1001] [reply_to: 999] [2026-09-18 10:00:00] Alice: 项目预算表怎么算？...[已截断]\n"
        "[message_id: 1002] [2026-09-18 10:01:20] Bob: 我觉得 5 万够用\n"
        "[2026-09-18 10:02:00] Charlie: 老格式也能清洗\n"
        "多行消息续行内容"
    )
    cleaned = clean_chunk_raw_content(raw)
    assert "message_id" not in cleaned
    assert "reply_to" not in cleaned
    assert "2026-09-18" not in cleaned
    assert "10:00:00" not in cleaned
    assert "[已截断]" not in cleaned
    assert "Alice: 项目预算表怎么算？" in cleaned
    assert "Bob: 我觉得 5 万够用" in cleaned
    assert "Charlie: 老格式也能清洗" in cleaned
    assert "多行消息续行内容" in cleaned


def test_tokenize_chunk_for_search_extracts_cjk_subwords_oov_and_english():
    raw = (
        "[message_id: 123] [2026-09-18 10:00:00] Alice: 预算表和项目经费怎么算？\n"
        "[message_id: 124] [2026-09-18 10:01:00] Bob: PostgreSQL 18 Docker 吃面\u3000方案"
    )
    tokens = tokenize_chunk_for_search(raw).split()
    assert "预算" in tokens
    assert "预算表" in tokens
    assert "项目" in tokens
    assert "经费" in tokens
    assert "postgresql" in tokens
    assert "docker" in tokens
    assert "吃面" in tokens
    assert "alice" in tokens
    # 剥离的元数据不应混入分词结果
    assert "message" not in tokens
    assert "2026" not in tokens
    assert "123" not in tokens
    assert "的" not in tokens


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
    index_tokens = tokenize_chunk_for_search(
        "[message_id: 1] [2026-09-18 10:00:00] Alice: 计算机预算表"
    ).split()
    assert "计算机" in index_tokens
    assert "预算" in index_tokens
    assert "预算表" in index_tokens

    query_tokens = tokenize_query_for_search("计算机 预算").split()
    assert query_tokens == ["计算机", "预算"]
    assert "算机" not in query_tokens
