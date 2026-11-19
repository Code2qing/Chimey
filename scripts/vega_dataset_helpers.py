"""Vega Stage 1 历史语料分层抽样、状态构建、教师打标与时序切分纯逻辑模块。"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from src.services.proactive.radar import (
    DEFAULT_UTILITY_KEYWORDS_REGEX,
    is_synthetic_media_placeholder,
)
from src.services.proactive.system_one import build_stage1_state

_IGNORED_MEDIA_TYPES = frozenset({"sticker", "voice"})
_UTILITY_REGEX = re.compile(DEFAULT_UTILITY_KEYWORDS_REGEX, re.IGNORECASE)
_ASK_CMD_RE = re.compile(r"^/ask(?:@[A-Za-z0-9_]+)?(?:\s+|$)", re.IGNORECASE)
_SEMANTIC_PROBE_RE = re.compile(
    r"(?:报错|异常|失败|崩溃|卡住|打不开|连不上|登不上|挂了|超时|502|500|403|404|"
    r"bug|配置|安装|部署|升级|迁移|权限|兼容|怎么弄|咋弄|咋整|咋办|为啥|啥情况|"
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
你的唯一任务是判断【待判断消息】是否属于需要 AI 主动介入帮助的 `utility`（实用求助/历史记忆检索），还是属于不需要主动插话解答的 `chat`（普通闲聊/吐槽/反问/已有明确对话对象的私聊感叹）。

【判为 utility 的标准】
1. 群友在遇到技术/软件/生活问题、故障排查、报错求解、工具推荐或明确寻问事实答案。
2. 群友在打听或寻找群聊过去讨论过的历史事实、约定、人名/产品名、或之前发过的链接资源。
3. 即使句末没有问号或没使用“请问/怎么解决”等关键词，只要明显是在向群里发问或寻求帮助，均标为 utility。

【判为 chat 的标准】
1. 普通日常闲聊、情绪感叹、吐槽、玩梗、接话、附和、陈述个人近况。
2. 反问句、修辞性疑问或明显对某一具体人开玩笑的反讽（如“真的假的啊？”、“你确定不是在逗我？”、“为啥我这么倒霉”）。
3. 群友单纯分享信息、贴新闻或明确点名和某个群友一对一打招呼/约饭，不需要 AI 当百科或搜群记忆。

【后视镜参考说明】
下文会附带【后续真实群聊反应（仅供打标参考）】帮助你还原真实语境：
- 若后续有群友认真解答、给出排查方案、发链接或提醒以前聊过的内容，则原消息大概率是 utility。
- 若后续大家在跟着哈哈大笑、斗嘴玩梗或各自刷屏，则多半是 chat。
- 注意：不要因为后续“没人搭理”就否认它是 utility——群冷场时没人回的真实求助依然应标为 utility。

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
) -> bool:
    """与 Stage 1 线上 `is_eligible_stream_message` 对齐的消息合规过滤。"""
    if row.is_bot or row.is_self:
        return False
    if row.media_type in _IGNORED_MEDIA_TYPES:
        return False
    if isinstance(row.media_meta, dict) and "forward_origin" in row.media_meta:
        return False
    cleaned = (row.text or "").strip()
    if len(cleaned) < 4 or cleaned.startswith("/"):
        return False
    if is_synthetic_media_placeholder(row.media_type, cleaned):
        return False
    if _ASK_CMD_RE.match(cleaned):
        return False
    if bot_usernames and _contains_bot_mention(cleaned, bot_usernames):
        return False
    if bot_replied_ids and row.reply_to_message_id in bot_replied_ids:
        return False
    return True


def classify_sample_bucket(
    text: str,
    has_human_replies: bool = False,
) -> str:
    """将合规消息分入 4 个分层抽样桶，优先覆盖“正则漏网边界”。"""
    cleaned = text.strip()
    if _UTILITY_REGEX.search(cleaned):
        return "regex_hit"
    if _SEMANTIC_PROBE_RE.search(cleaned) or has_human_replies:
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


def split_chronologically(
    records: Sequence[dict[str, Any]],
    train_ratio: float = 0.60,
    cal_ratio: float = 0.20,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """严格按 `created_at` 从旧到新切分为 `train` / `cal` / `eval`，防止上下文泄漏。"""
    if not records:
        return [], [], []
    if not (0.0 < train_ratio < 1.0) or not (0.0 < cal_ratio < 1.0) or train_ratio + cal_ratio >= 1.0:
        raise ValueError("train_ratio 与 cal_ratio 必须均在 (0, 1) 内且之和小于 1.0")

    ordered = sorted(records, key=lambda r: (str(r.get("created_at") or ""), int(r.get("message_id") or 0)))
    n = len(ordered)
    train_end = max(1, int(round(n * train_ratio)))
    cal_end = max(train_end + 1, int(round(n * (train_ratio + cal_ratio))))
    if cal_end >= n:
        cal_end = max(train_end + 1, n - 1)
    return ordered[:train_end], ordered[train_end:cal_end], ordered[cal_end:]
