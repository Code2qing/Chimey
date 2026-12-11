from src.db.repositories.base import BaseRepository
from src.db.repositories.bot import BotRepository, bot_repo
from src.db.repositories.chat import ChatRepository
from src.db.repositories.chunk import DialogueChunkRepository
from src.db.repositories.llm import LLMRepository, llm_repo
from src.db.repositories.message import MessageRepository
from src.db.repositories.persona import PersonaPresetRepository, persona_repo
from src.db.repositories.system_config import SystemConfigRepository, system_config_repo
from src.db.repositories.tts import TTSRepository, tts_repo
from src.db.repositories.user import UserRepository

# 单例实例，方便开箱即用
chat_repo = ChatRepository()
message_repo = MessageRepository()
chunk_repo = DialogueChunkRepository()
user_repo = UserRepository()

__all__ = [
    "BaseRepository",
    "BotRepository",
    "ChatRepository",
    "DialogueChunkRepository",
    "LLMRepository",
    "MessageRepository",
    "PersonaPresetRepository",
    "SystemConfigRepository",
    "TTSRepository",
    "UserRepository",
    "bot_repo",
    "chat_repo",
    "chunk_repo",
    "llm_repo",
    "message_repo",
    "persona_repo",
    "system_config_repo",
    "tts_repo",
    "user_repo",
]
