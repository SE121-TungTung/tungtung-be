# pyrefly: ignore [missing-import]
import logging
import redis.asyncio as redis
from app.core.config import settings

logger = logging.getLogger(__name__)


class RedisManager:
    def __init__(self):
        self.redis_client = None

    async def init_redis(self):
        if settings.REDIS_URL:
            self.redis_client = redis.from_url(
                settings.REDIS_URL,
                encoding="utf-8",
                decode_responses=True,
                protocol=2,
                socket_connect_timeout=2.0,
                socket_timeout=2.0,
            )
            # Test connection
            try:
                await self.redis_client.ping()
                logger.info("Redis connected successfully")
            except Exception as e:
                logger.warning("Failed to connect to Redis: %s", e)
                self.redis_client = None

    async def close_redis(self):
        if self.redis_client:
            await self.redis_client.close()


redis_manager = RedisManager()
