"""群聊零成本定期报告核心常量、阈值与热词停用词表（Single Source of Truth）。"""

from __future__ import annotations

from src.db.report_models import (
    REPORT_ENABLED_ATTR_MAP as REPORT_ENABLED_ATTR_MAP,
)
from src.db.report_models import (
    REPORT_PERIOD_ATTR_MAP as REPORT_PERIOD_ATTR_MAP,
)

REPORT_TYPE_DAILY = "daily"
REPORT_TYPE_WEEKLY = "weekly"
REPORT_TYPE_MONTHLY = "monthly"
REPORT_TYPE_TODAY = "today"

SCHEDULED_REPORT_TYPES: tuple[str, ...] = (
    REPORT_TYPE_DAILY,
    REPORT_TYPE_WEEKLY,
    REPORT_TYPE_MONTHLY,
)
ALL_REPORT_TYPES: tuple[str, ...] = (
    REPORT_TYPE_DAILY,
    REPORT_TYPE_TODAY,
    REPORT_TYPE_WEEKLY,
    REPORT_TYPE_MONTHLY,
)

# 零点定时触发容错窗口（群本地零点起 3600 秒，兼容服务重启与零点夏令时跳时）
MIDNIGHT_TRIGGER_WINDOW_SECONDS = 3600

# Worker 与群命令节流参数
DEFAULT_REPORT_WORKER_INTERVAL_SECONDS = 30.0
REPORT_CMD_COOLDOWN_SECONDS = 30
REPORT_DELIVERY_LOCK_TTL_SECONDS = 300
REPORT_DELIVERY_LOCK_PERSIST_TTL_SECONDS = 3600

# 排行榜、热词与亮点门槛
TOP_SPEAKERS_LIMIT = 5
TOP_KEYWORDS_LIMIT = 10
MIN_KEYWORD_LEN = 2
MAX_KEYWORD_LEN = 24
MAX_WORD_COUNT_PER_MESSAGE = 2
NIGHT_OWL_HOUR_START = 0
NIGHT_OWL_HOUR_END = 5
EARLY_BIRD_HOUR_START = 6
EARLY_BIRD_HOUR_END = 9
NIGHT_OWL_MIN_MSGS = 3
EARLY_BIRD_MIN_MSGS = 3
MEDIA_SHARER_MIN_MSGS = 3
MOST_REPLIED_MIN_COUNT = 2
TOP_PAIR_MIN_INTERACTIONS = 3

# 群聊热词过滤停用词表（高频日常口语虚词，避免淹没真实话题词）
REPORT_STOPWORDS: frozenset[str] = frozenset(
    {
        # 中文日常高频虚词 / 代词 / 副词 / 语气词
        "我们", "你们", "他们", "她们", "它们", "自己", "大家", "别人", "这个", "那个",
        "这些", "那些", "这样", "那样", "这里", "那里", "什么", "怎么", "怎样", "为什么",
        "哪里", "哪个", "哪些", "多少", "几个", "可以", "可能", "应该", "需要", "必须",
        "没有", "不是", "不会", "不能", "不要", "不用", "不知", "不知道", "好像", "感觉",
        "觉得", "以为", "认为", "知道", "看到", "看见", "听到", "听说", "出来", "进来",
        "回来", "过去", "过来", "起来", "下去", "上去", "一下", "一点", "一些", "一个",
        "一样", "一直", "一起", "已经", "还是", "还有", "就是", "只是", "都是", "也是",
        "但是", "不过", "虽然", "如果", "因为", "所以", "而且", "并且", "或者", "然后",
        "接着", "最后", "其实", "确实", "真的", "真是", "非常", "特别", "比较", "有点",
        "稍微", "基本", "大概", "肯定", "一定", "完全", "直接", "突然", "刚刚", "刚才",
        "现在", "今天", "昨天", "明天", "时候", "时间", "东西", "事情", "问题", "地方",
        "方面", "情况", "意思", "样子", "哈哈", "哈哈哈", "哈哈哈哈", "呵呵", "呜呜",
        "啊啊", "哦哦", "嗯嗯", "好的", "好吧", "行吧", "是的", "对的", "没错", "确实是",
        "好像是", "是不是", "有没有", "能不能", "可不可以", "怎么了", "干嘛", "干啥",
        "啥意思", "没事", "没关系", "算了", "罢了", "看看", "试试", "说说", "聊聊",
        "问问", "想想", "搞定", "开始", "结束", "继续", "准备", "打算", "希望", "喜欢",
        "想要", "记得", "忘记", "发现", "出现", "变成", "为了", "关于", "对于", "通过",
        "按照", "根据", "除了", "包括", "以及", "另外", "结果", "原因", "办法", "方法",
        "这么", "那么", "多么", "十分", "图片", "贴纸", "视频", "语音", "文档", "语音留言",
        "未知文件",
        # 英文高频停用词
        "the", "and", "for", "that", "this", "with", "from", "have", "has", "had",
        "are", "was", "were", "been", "being", "will", "would", "could", "should",
        "can", "may", "might", "must", "shall", "not", "but", "you", "your", "yours",
        "they", "them", "their", "our", "ours", "his", "her", "hers", "its", "she",
        "him", "who", "whom", "what", "which", "when", "where", "why", "how", "all",
        "any", "both", "each", "few", "more", "most", "other", "some", "such", "only",
        "own", "same", "than", "too", "very", "just", "also", "now", "here", "there",
        "then", "once", "into", "out", "over", "under", "again", "further", "about",
        "above", "below", "after", "before", "between", "during", "through", "while",
        "because", "until", "against", "like", "really", "actually", "still", "even",
        "much", "many", "well", "good", "yeah", "yes", "nope", "okay", "ok", "lol",
        "lmao", "haha", "hahaha", "dont", "didnt", "doesnt", "cant", "wont", "im",
        "ive", "youre", "thats", "theres", "hes", "shes", "theyre", "weve",
        "http", "https", "www", "com", "org", "net",
    }
)
