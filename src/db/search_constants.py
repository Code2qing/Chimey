"""PostgreSQL 全文检索索引与分词配置常量（单一真实来源）。"""

# dialogue_chunks 表 pg_textsearch BM25 索引名与内置配置（Python 侧 jieba 预分词存入 search_text）
BM25_CHUNKS_INDEX_NAME = "idx_chunks_search_bm25"
BM25_TEXT_CONFIG = "simple"

# messages 表 pg_bigm 复合表达式 GIN 索引名：(chat_id, lower(text) gin_bigm_ops)
BIGM_MESSAGES_INDEX_NAME = "idx_messages_chat_text_bigm"

# users 表 pg_bigm 别名检索 GIN 索引名：(alias_search_text gin_bigm_ops)
BIGM_USERS_INDEX_NAME = "idx_users_alias_search_bigm"
