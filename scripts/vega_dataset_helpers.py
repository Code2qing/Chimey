"""Vega Stage 1 历史语料分层抽样、状态构建、教师打标与时序切分纯逻辑模块。"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.services.global_config import get_global_config
from src.services.proactive.radar import (
    DEFAULT_UTILITY_KEYWORDS_REGEX,
    is_synthetic_media_placeholder,
)
from src.services.proactive.system_one import build_stage1_state

_IGNORED_MEDIA_TYPES = frozenset({"sticker", "voice"})
_UTILITY_REGEX = re.compile(DEFAULT_UTILITY_KEYWORDS_REGEX, re.IGNORECASE)
# 非纯技术群中“配置/升级/502/超时/bug”等词日常噪音高，刻意精简仅保留高判别口语求助词
_SEMANTIC_PROBE_RE = re.compile(
    r"(?:报错|异常|失败|崩溃|卡住|打不开|连不上|登不上|挂了|"
    r"怎么弄|咋弄|咋整|咋办|为啥|啥情况|"
    r"在哪|哪位|发下|发我|链接|地址|教程|文档|推荐下|求个)",
    re.IGNORECASE,
)
_QUESTION_NOISE_RE = re.compile(
    r"(?:[?？]|(?:吗|呢|嘛|啥|谁|干嘛|真的假的|不是吧|为什么)(?:[？?！!~。\s]|$))",
    re.IGNORECASE,
)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)

DEFAULT_BUCKET_RATIOS: dict[str, float] = {
    "regex_hit": 0.10,
    "semantic_probe": 0.35,
    "question_noise": 0.35,
    "casual_chatter": 0.20,
}

TEACHER_SYSTEM_PROMPT = """你是一个 Telegram 中文群聊主动交互（Stage 1 意图初筛）高质量标注员。
你的唯一任务是判断【待判断消息】是否属于需要 AI 主动介入帮助的 `utility`（实用求助/历史记忆检索），还是属于不需要主动插话解答的 `chat`（普通闲聊/吐槽/反问/群友间互问搭话）。

【判为 utility 的标准】
1. 群友明确向大众或群聊求助：技术/软件/生活问题、故障排查、报错求解、工具/方案对比推荐，或明确寻问客观事实答案。
2. 群友在打听或寻找群聊过去讨论过的历史事实、约定、人名/产品名、或之前发过的链接资源。
3. 核心准绳是“这里适合 AI 主动插话提供百科、排障或群记忆检索价值”，而不是仅仅因为句末带问号或疑问词。

【判为 chat 的标准】
1. 普通日常闲聊、情绪感叹、吐槽、玩梗、接话、附和、陈述个人近况或新闻转发评价。
2. 反问句、修辞性疑问或开玩笑的反讽（如“真的假的啊？”、“你确定不是在逗我？”、“为啥我这么倒霉”）。
3. **铁律**：群友之间针对当前对话人/事的随口追问、八卦求证、私约确认、点名找某个群友（如“小红书找到的吗”、“脸也一起拍吗？”、“老郭人呢”、“10分钟说35的吗”、“不是收费就危险吗”、“她不是没啥尺度吗”），属于正在进行的群友互动，无需 AI 插话，**一律直接高置信标为 `chat`，不要勉强标成低置信 `utility`**。

【后视镜参考说明】
下文会附带【后续真实群聊反应（仅供打标参考）】帮助你还原真实语境：
- 若后续有群友认真解答、给出排查方案、发链接或提醒以前聊过的内容，则原消息大概率是 utility。
- 若后续大家在继续八卦闲聊、哈哈大笑、斗嘴玩梗或各自刷屏，则标为 chat。
- 注意：不要因为后续“没人搭理”就否认它——只有群友真的在公开求工具/排障/翻群历史记录但没人回时，才标为 utility；若本来就是随口闲聊没人接话，依然标 chat。

请严格只输出一行合法 JSON，不要输出额外解释文字：
{"label": "utility" | "chat", "confidence": 0.0到1.0浮点数, "reason": "不超过40字的简要判断依据"}"""


@dataclass(slots=True)
class MessageRecord:
    """从数据库 `messages` 表读取的单条轻量消息快照。"""

    id: int
    chat_id: int
    message_id: int
    user_id: int
    speaker: str
    text: str
    reply_to_message_id: int | None
    media_type: str
    media_meta: dict[str, Any]
    created_at: datetime
    is_bot: bool
    is_self: bool


def row_identity(chat_id: int, message_id: int) -> str:
    """生成跨脚本统一的消息唯一键。"""
    return f"{chat_id}:{message_id}"


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    """按行读取 JSONL 文件（不存在时返回空列表）。"""
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def write_jsonl(path: Path, rows: Sequence[dict[str, Any]]) -> None:
    """将字典列表覆盖写入 JSONL 文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def dedupe_records_by_identity(records: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 `(chat_id, message_id)` 去重并保留后者（兼容手工二次追加修改）。"""
    merged: dict[str, dict[str, Any]] = {}
    for rec in records:
        key = row_identity(int(rec["chat_id"]), int(rec["message_id"]))
        merged[key] = rec
    return list(merged.values())


def _contains_bot_mention(text: str, bot_usernames: set[str]) -> bool:
    if not bot_usernames or "@" not in text:
        return False
    lowered = text.lower()
    return any(f"@{uname}" in lowered for uname in bot_usernames if uname)


def is_eligible_training_row(
    row: MessageRecord,
    bot_usernames: set[str] | None = None,
    bot_replied_ids: set[int] | None = None,
    max_text_length: int | None = None,
) -> bool:
    """对齐 Stage 1 过滤口径并额外排除显式 @Bot 与回复 Bot 的消息，避免主动训练集污染。"""
    if row.is_bot or row.is_self:
        return False
    if row.media_type in _IGNORED_MEDIA_TYPES:
        return False
    if isinstance(row.media_meta, dict) and "forward_origin" in row.media_meta:
        return False
    cleaned = (row.text or "").strip()
    if len(cleaned) < 4 or cleaned.startswith("/"):
        return False
    limit = (
        get_global_config().proactive_stage1_max_text_length
        if max_text_length is None
        else int(max_text_length)
    )
    if limit > 0 and len(cleaned) > limit:
        return False
    if is_synthetic_media_placeholder(row.media_type, cleaned):
        return False
    if bot_usernames and _contains_bot_mention(cleaned, bot_usernames):
        return False
    if bot_replied_ids and row.reply_to_message_id in bot_replied_ids:
        return False
    return True


def classify_sample_bucket(text: str) -> str:
    """严格按文本语义将合规消息分入 4 个分层抽样桶，避免回复链将普通评论归入 semantic_probe。"""
    cleaned = text.strip()
    if _UTILITY_REGEX.search(cleaned):
        return "regex_hit"
    if _SEMANTIC_PROBE_RE.search(cleaned):
        return "semantic_probe"
    if _QUESTION_NOISE_RE.search(cleaned):
        return "question_noise"
    return "casual_chatter"


def compute_bucket_quotas(
    total: int,
    ratios: dict[str, float] | None = None,
) -> dict[str, int]:
    """按比例把目标样本总数分配给四个分层桶。"""
    weights = ratios or DEFAULT_BUCKET_RATIOS
    if total <= 0:
        return dict.fromkeys(weights, 0)
    if total < len(weights):
        quotas = dict.fromkeys(weights, 0)
        for idx, name in enumerate(weights):
            if idx < total:
                quotas[name] = 1
        return quotas
    total_w = sum(weights.values()) or 1.0
    quotas = {
        name: max(1, int(round(total * w / total_w)))
        for name, w in weights.items()
    }
    diff = total - sum(quotas.values())
    if diff != 0:
        quotas["semantic_probe"] = max(1, quotas["semantic_probe"] + diff)
    return quotas


def build_sample_state(
    target: MessageRecord,
    preceding_rows: Sequence[MessageRecord],
) -> str:
    """按线上 `build_stage1_state` 与 `ProactiveStateManager` 完全一致的格式构造 state。"""
    recent_lines = [
        f"{item.speaker}: {item.text.strip()[:240]}"
        for item in preceding_rows
        if item.text and item.text.strip()
    ]
    return build_stage1_state(
        speaker=target.speaker,
        text=target.text,
        recent_messages=recent_lines,
    )


def format_hindsight_replies(followup_rows: Sequence[MessageRecord]) -> list[str]:
    """格式化后续群聊反应（仅供教师 LLM 参考，严禁写入最终训练 state）。"""
    return [
        f"{item.speaker}: {item.text.strip()[:240]}"
        for item in followup_rows
        if item.text and item.text.strip()
    ]


def build_teacher_messages(
    state: str,
    hindsight_replies: Sequence[str] | None = None,
    chat_title: str | None = None,
) -> list[dict[str, str]]:
    """构造供强 LLM 教师模型离线标注的对话消息列表。"""
    sections = []
    if chat_title:
        sections.append(f"【群名称】{chat_title}")
    sections.append(f"【线上输入 State】\n{state}")
    if hindsight_replies:
        joined = "\n".join(hindsight_replies)
        sections.append(f"【后续真实群聊反应（仅供打标参考，模型推理时不可见）】\n{joined}")
    else:
        sections.append("【后续真实群聊反应（仅供打标参考）】\n（短时间内无后续群聊回复）")
    return [
        {"role": "system", "content": TEACHER_SYSTEM_PROMPT},
        {"role": "user", "content": "\n\n".join(sections)},
    ]


def parse_teacher_label(raw_content: str) -> tuple[str, float, str] | None:
    """解析教师 LLM 返回的 JSON 标注结果，返回 `(intent, confidence, reason)`。"""
    text = (raw_content or "").strip()
    if not text:
        return None
    fenced = _CODE_FENCE_RE.search(text)
    if fenced:
        text = fenced.group(1).strip()
    if not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            return None
        text = text[start : end + 1]
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None

    raw_label = str(data.get("label") or data.get("intent") or "").strip().lower()
    if raw_label not in ("utility", "chat"):
        return None
    try:
        conf = float(data.get("confidence", 0.5))
    except (TypeError, ValueError):
        conf = 0.5
    conf = max(0.0, min(1.0, conf))
    reason = str(data.get("reason") or "").strip()
    return raw_label, conf, reason


def to_fit_row(record: dict[str, Any]) -> dict[str, Any]:
    """将审核记录裁剪为 `sidecars/vega/fit.py` 直接读取的标准极简 JSONL 行。"""
    intent = str(record.get("intent") or "chat").strip().lower()
    if intent not in ("utility", "chat"):
        intent = "chat"
    return {
        "state": str(record["state"]),
        "expected": {"intent": intent},
    }


def _parse_utc_timestamp(raw_created_at: Any) -> float:
    if raw_created_at is None:
        return float("-inf")
    text = str(raw_created_at).strip()
    if not text:
        return float("-inf")
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return float("-inf")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _time_sort_key(record: dict[str, Any]) -> tuple[float, int, int]:
    return (
        _parse_utc_timestamp(record.get("created_at")),
        int(record.get("chat_id") or 0),
        int(record.get("message_id") or 0),
    )


def _route_tiny_stratum(
    ordered: list[dict[str, Any]],
    splits: tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]],
    ratios: tuple[float, float, float],
) -> None:
    """对不足 3 条的极小分层，按最旧进 train + 比例缺口补齐到各集合，保留时间先后顺序。"""
    train, cal, eval_rows = splits
    if len(ordered) == 2:
        train.append(ordered[0])
        target = cal if len(cal) * ratios[2] <= len(eval_rows) * ratios[1] else eval_rows
        target.append(ordered[1])
        return

    total = max(1, len(train) + len(cal) + len(eval_rows))
    buckets = (train, cal, eval_rows)
    target_idx = max(range(3), key=lambda idx: ratios[idx] - len(buckets[idx]) / total)
    buckets[target_idx].append(ordered[0])


def _append_stratum_slices(
    ordered: list[dict[str, Any]],
    splits: tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]],
    ratios: tuple[float, float, float],
) -> None:
    m = len(ordered)
    if m < 3:
        _route_tiny_stratum(ordered, splits, ratios)
        return
    train, cal, eval_rows = splits
    train_end = min(m - 2, max(1, int(round(m * ratios[0]))))
    cal_count = max(1, int(round(m * ratios[1])))
    cal_end = min(m - 1, train_end + cal_count)
    train.extend(ordered[:train_end])
    cal.extend(ordered[train_end:cal_end])
    eval_rows.extend(ordered[cal_end:])


def split_chronologically(
    records: Sequence[dict[str, Any]],
    train_ratio: float = 0.60,
    cal_ratio: float = 0.20,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """按 `(chat_id, bucket)` 分层并在每层内严格按时间切分，兼顾防泄漏与分布均衡。"""
    if not records:
        return [], [], []
    if (
        not (0.0 < train_ratio < 1.0)
        or not (0.0 < cal_ratio < 1.0)
        or train_ratio + cal_ratio >= 1.0
    ):
        raise ValueError("train_ratio 与 cal_ratio 必须均在 (0, 1) 内且之和小于 1.0")

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for rec in records:
        key = (str(rec.get("chat_id") or ""), str(rec.get("bucket") or ""))
        grouped.setdefault(key, []).append(rec)

    train: list[dict[str, Any]] = []
    cal: list[dict[str, Any]] = []
    eval_rows: list[dict[str, Any]] = []
    ratios = (train_ratio, cal_ratio, 1.0 - train_ratio - cal_ratio)

    for key in sorted(grouped):
        _append_stratum_slices(
            sorted(grouped[key], key=_time_sort_key), (train, cal, eval_rows), ratios
        )

    return (
        sorted(train, key=_time_sort_key),
        sorted(cal, key=_time_sort_key),
        sorted(eval_rows, key=_time_sort_key),
    )
