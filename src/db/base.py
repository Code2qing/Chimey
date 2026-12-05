"""SQLAlchemy ORM 声明基类（供各领域模型模块共享，避免循环导入）。"""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass
