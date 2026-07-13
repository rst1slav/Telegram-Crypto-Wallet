"""
TOML-based localization.

Тексты лежат в languages/<lang>.toml (snake-ключи, сгенерены из i18n через
scripts/gen_locales.py). Доступ:

    t.CRYPTO_SEND_TITLE                 # текущий язык (из ContextVar, ставит middleware)
    t.lang("en").CRYPTO_SEND_TITLE      # явный язык (для сообщений ДРУГИМ юзерам)
    t("crypto.send.title", "en")        # обратная совместимость (дотточный ключ)
    t.CRYPTO_SEND_TITLE.format(x=y)     # подстановка плейсхолдеров

Загрузка TOML — один раз при импорте (в память), без диск-IO на каждый доступ.
Фолбэк: выбранный язык → дефолт (ru) → сам ключ строкой.
"""
from __future__ import annotations

import tomllib
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from app.i18n_keys import DOTTED_TO_SNAKE, Translatable

_LANG_DIR = Path(__file__).resolve().parent.parent / "languages"
DEFAULT_LANG = "ru"

# lang → {snake_key: text}
_DATA: dict[str, dict[str, str]] = {}
for _p in sorted(_LANG_DIR.glob("*.toml")):
    with open(_p, "rb") as _f:
        _DATA[_p.stem] = tomllib.load(_f)

SUPPORTED_LANGS = set(_DATA.keys()) or {DEFAULT_LANG}

# Текущий язык обрабатываемого апдейта (ставит LangMiddleware / with_lang).
_current_lang: ContextVar[str] = ContextVar("current_lang", default=DEFAULT_LANG)


def set_current_lang(code: str | None) -> None:
    _current_lang.set(code if code in SUPPORTED_LANGS else DEFAULT_LANG)


def get_current_lang() -> str:
    return _current_lang.get()


def _lookup(snake: str, lang: str) -> str:
    table = _DATA.get(lang) or {}
    if snake in table:
        return table[snake]
    base = _DATA.get(DEFAULT_LANG) or {}
    if snake in base:
        return base[snake]          # фолбэк на дефолтный язык
    return snake                    # ничего не нашли — отдаём ключ (debug-friendly)


class _LangView:
    """Доступ к строкам конкретного языка: t.lang('en').SOME_KEY."""
    __slots__ = ("_lang",)

    def __init__(self, lang: str) -> None:
        self._lang = lang if lang in SUPPORTED_LANGS else DEFAULT_LANG

    def __getattr__(self, name: str) -> str:
        return _lookup(name.lower(), self._lang)

    def get(self, dotted_or_snake: str) -> str:
        snake = DOTTED_TO_SNAKE.get(dotted_or_snake, dotted_or_snake)
        return _lookup(snake, self._lang)


class Localization:
    """Глобальный `t`. Атрибут → текущий язык; .lang(code) → явный; вызов →
    обратная совместимость со старым t(key, lang, **fmt)."""

    def __getattr__(self, name: str) -> str:
        return _lookup(name.lower(), _current_lang.get())

    def lang(self, code: str | None) -> _LangView:
        return _LangView(code or DEFAULT_LANG)

    def __call__(self, key: str, lang: str | None = None, /, **fmt: Any) -> str:
        snake = DOTTED_TO_SNAKE.get(key, key)
        s = _lookup(snake, lang or _current_lang.get())
        if fmt:
            try:
                return s.format(**fmt)
            except (KeyError, IndexError):
                return s
        return s


t: Translatable = Localization()  # type: ignore[assignment]


# --- интеграция с aiogram ---------------------------------------------------

def with_lang(lang_or_fn=None):
    """Декоратор для фоновых функций (вне апдейта): ставит язык в ContextVar
    на время вызова. Использование: @with_lang («en») или @with_lang(callable→code)."""
    def deco(fn: Callable) -> Callable:
        @wraps(fn)
        async def wrapper(*args, **kwargs):
            code = lang_or_fn(*args, **kwargs) if callable(lang_or_fn) else lang_or_fn
            token = _current_lang.set(code if code in SUPPORTED_LANGS else DEFAULT_LANG)
            try:
                return await fn(*args, **kwargs)
            finally:
                _current_lang.reset(token)
        return wrapper
    return deco
