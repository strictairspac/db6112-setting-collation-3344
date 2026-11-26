import os

DATABASE_URL = os.environ["DATABASE_URL"]
STANDBY_DATABASE_URL = os.environ.get("STANDBY_DATABASE_URL") or None
REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")
JWT_SECRET = os.environ["JWT_SECRET"]
DEMO_PASSWORD = os.environ["DEMO_PASSWORD"]
SEED_DEMO = os.environ.get("SEED_DEMO", "true").lower() == "true"
