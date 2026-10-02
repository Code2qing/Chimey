import asyncio
import logging
from typing import Any

from ddgs import DDGS

from src.config import settings

logger = logging.getLogger("memoflow.web_fetch")


class WebFetchService:
    """基于 ddgs.extract 封装的网页正文抓取与提取服务"""

    def __init__(
        self,
        timeout: float | None = None,
        default_max_length: int | None = None,
    ):
        self.timeout = timeout or getattr(settings, "WEB_FETCH_TIMEOUT", 10.0)
        self.default_max_length = default_max_length or getattr(
            settings, "WEB_FETCH_MAX_LENGTH", 4000
        )

    def _sync_extract(self, url: str) -> dict[str, Any]:
        """同步执行 ddgs extract 网页抓取"""
        with DDGS(timeout=int(self.timeout)) as ddgs:
            return ddgs.extract(url, fmt="text_markdown")

    async def fetch(
        self,
        url: str,
        max_length: int | None = None,
    ) -> dict[str, Any]:
        """异步抓取指定 URL 网页正文并返回规范化的 Markdown 内容字典

        Args:
            url: 目标网页完整 URL
            max_length: 最大保留正文长度，超长截断；留空使用默认配置

        Returns:
            {
                "url": str,
                "content": str,
                "truncated": bool,
                "total_length": int,
            } 或包含 "error" 的异常字典
        """
        target_url = (url or "").strip()
        if not target_url:
            return {"error": "网页地址 (url) 不能为空。"}

        if not target_url.startswith(("http://", "https://")):
            return {"error": "无效的 URL 地址，必须以 http:// 或 https:// 开头。"}

        # 系统配置的最大长度作为硬保底上限，模型传参只能进一步收紧而不可越权放大
        if max_length is not None and max_length > 0:
            limit = min(max_length, self.default_max_length)
        else:
            limit = self.default_max_length

        logger.info("🌐 [Web Fetch] URL: %s | MaxLength: %s", target_url, limit)
        try:
            raw_res = await asyncio.wait_for(
                asyncio.to_thread(self._sync_extract, target_url),
                timeout=self.timeout,
            )
        except TimeoutError:
            logger.warning("Web fetch timed out for URL: %s", target_url)
            return {"error": f"网页抓取超时 (超过 {self.timeout} 秒): {target_url}"}
        except Exception as e:
            logger.warning("Web fetch failed for URL %s: %s", target_url, e)
            return {"error": f"网页抓取失败: {e}"}

        raw_content = raw_res.get("content", "")
        if isinstance(raw_content, bytes):
            content_str = raw_content.decode("utf-8", errors="replace")
        else:
            content_str = str(raw_content or "")

        total_length = len(content_str)
        if total_length > limit:
            truncated_content = (
                content_str[:limit] + f"\n\n...[内容已截断，共 {total_length} 字符]"
            )
            return {
                "url": target_url,
                "content": truncated_content,
                "truncated": True,
                "total_length": total_length,
            }

        return {
            "url": target_url,
            "content": content_str,
            "truncated": False,
            "total_length": total_length,
        }
