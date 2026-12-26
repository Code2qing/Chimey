from src.db.repositories.base import BaseRepository
from src.db.repositories.chat import ChatRepository
from src.db.repositories.chunk import DialogueChunkRepository
from src.db.repositories.group_memory import GroupMemoryRepository, group_memory_repo
from src.db.repositories.llm import LLMRepository, llm_repo
from src.db.repositories.message import MessageRepository
from src.db.repositories.persona import PersonaPresetRepository, persona_repo
from src.db.repositories.report import ReportRepository, report_repo
from src.db.repositories.system_config import SystemConfigRepository, system_config_repo
from src.db.repositories.tts import TTSRepository, tts_repo
from src.db.repositories.user import UserRepository
from src.db.repositories.user_memory import UserMemoryRepository, user_memory_repo

# 单例实例，方便开箱即用
chat_repo = ChatRepository()
message_repo = MessageRepository()
chunk_repo = DialogueChunkRepository()
user_repo = UserRepository()

__all__ = [
    "BaseRepository",
    "ChatRepository",
    "DialogueChunkRepository",
    "GroupMemoryRepository",
    "LLMRepository",
    "MessageRepository",
    "PersonaPresetRepository",
    "ReportRepository",
    "SystemConfigRepository",
    "TTSRepository",
    "UserMemoryRepository",
    "UserRepository",
    "chat_repo",
    "chunk_repo",
    "group_memory_repo",
    "llm_repo",
    "message_repo",
    "persona_repo",
    "report_repo",
    "system_config_repo",
    "tts_repo",
    "user_memory_repo",
    "user_repo",
]
