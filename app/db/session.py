
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings

settings = get_settings()

# Пул соединений. SQLite не умеет настоящий пул (один файл) — для него только
# pre_ping. Для PostgreSQL немного расширяем пул сверх дефолтных 5+10: они
# исчерпываются, когда хендлеры держат сессию во время медленных on-chain/
# внешних вызовов, и остальные апдейты встают в очередь («подлагивает бывает»).
# ВАЖНО: на сервере max_connections=80 и этот engine делят bot + web-сервис,
# поэтому держим суммарный потолок (10+20=30 на процесс) сильно ниже лимита PG.
_engine_kwargs: dict = {"echo": False, "pool_pre_ping": True}
if not settings.database_url.startswith("sqlite"):
    _engine_kwargs.update(
        pool_size=10,        # постоянные соединения
        max_overflow=20,     # пиковые сверх пула (итого до 30 на процесс)
        pool_timeout=10,     # ждать соединение не дольше 10с, потом ошибка
        pool_recycle=1800,   # пересоздавать соединение раз в 30 мин (anti-stale)
    )
engine = create_async_engine(settings.database_url, **_engine_kwargs)
SessionLocal = async_sessionmaker(bind=engine, expire_on_commit=False, class_=AsyncSession)


