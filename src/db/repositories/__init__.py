from src.db.repositories.base import BaseRepository
from src.db.repositories.chat import ChatRepository
from src.db.repositories.chunk import DialogueChunkRepository
from src.db.repositories.message import MessageRepository
from src.db.repositories.user import UserRepository

# 单例实例，方便开箱即用
chat_repo = ChatRepository()
message_repo = MessageRepository()
chunk_repo = DialogueChunkRepository()
user_repo = UserRepository()

__all__ = [
    "BaseRepository",
    "ChatRepository",
    "DialogueChunkRepository",
    "MessageRepository",
    "UserRepository",
    "chat_repo",
    "chunk_repo",
    "message_repo",
    "user_repo",
]
