from redis import Redis
from sqlalchemy import create_engine

from .settings import DATABASE_URL, REDIS_URL, STANDBY_DATABASE_URL

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
# 未单独配置备用库时，用同一 MySQL 实例上的另一套排序规则临时表模拟两边实际规则。
standby_engine = (
    create_engine(STANDBY_DATABASE_URL, pool_pre_ping=True)
    if STANDBY_DATABASE_URL
    else engine
)
cache = Redis.from_url(REDIS_URL, socket_connect_timeout=2, socket_timeout=3)
