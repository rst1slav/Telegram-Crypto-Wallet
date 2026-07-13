"""
Разовая рассылка о переезде бота на @SegmnBot.

⚠️ ЗАПУСКАТЬ НА СЕРВЕРЕ СО СТАРЫМ ТОКЕНОМ (@CarbonWalletBot) ДО смены токена!
Новый бот не может писать юзерам, которые его ещё не стартовали — поэтому
объявление о переезде должно уйти от СТАРОГО бота, у которого все юзеры в чате.

Использование (из корня проекта, venv активирован):
    python -m scripts.broadcast_move --dry-run        # ничего не шлёт, считает аудиторию
    python -m scripts.broadcast_move --test 123456789 # шлёт только указанному tg_id
    python -m scripts.broadcast_move                   # боевая рассылка всем

Идемпотентность: успешно отправленные telegram_id пишутся в
scripts/.broadcast_sent.log. Повторный запуск пропускает их — можно безопасно
перезапускать после обрыва/флуда.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

from aiogram import Bot
from aiogram.exceptions import (
    TelegramForbiddenError,
    TelegramRetryAfter,
    TelegramBadRequest,
)
from sqlalchemy import select

from app.config import get_settings
from app.db.models import User
from app.db.session import SessionLocal

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("broadcast_move")

SENT_LOG = os.path.join(os.path.dirname(__file__), ".broadcast_sent.log")

# Тексты по языкам. Первая строка — жирная (новость), дальше — тело.
MESSAGES: dict[str, str] = {
    "ru": (
        "<b>Время переезжать в лучшее будущее!</b>\n\n"
        "Наш бот переехал в @SegmnBot с новым названием и новыми силами "
        "продолжать разработку. Все ваши данные будут автоматически перенесены, "
        "в случае если это не случится, просим вас обратиться в поддержку."
    ),
    "en": (
        "<b>Time to move to a brighter future!</b>\n\n"
        "Our bot has moved to @SegmnBot with a new name and renewed energy to "
        "keep developing. All your data will be transferred automatically; if "
        "for some reason it isn't, please contact support."
    ),
    "uk": (
        "<b>Час переїжджати в краще майбутнє!</b>\n\n"
        "Наш бот переїхав до @SegmnBot з новою назвою та новими силами "
        "продовжувати розробку. Усі ваші дані буде перенесено автоматично; "
        "якщо цього не станеться, будь ласка, зверніться до підтримки."
    ),
}


def _text_for(lang: str | None) -> str:
    return MESSAGES.get((lang or "").lower(), MESSAGES["en"])


def _load_sent() -> set[int]:
    if not os.path.exists(SENT_LOG):
        return set()
    out: set[int] = set()
    with open(SENT_LOG, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line.isdigit():
                out.add(int(line))
    return out


def _mark_sent(tg_id: int) -> None:
    with open(SENT_LOG, "a", encoding="utf-8") as f:
        f.write(f"{tg_id}\n")


async def _fetch_recipients() -> list[tuple[int, str | None]]:
    async with SessionLocal() as db:
        rows = (await db.execute(
            select(User.telegram_id, User.language)
        )).all()
    return [(int(r[0]), r[1]) for r in rows if r[0]]


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="не отправлять, только посчитать")
    ap.add_argument("--test", type=int, default=None, help="отправить только этому telegram_id")
    ap.add_argument("--rate", type=float, default=20.0, help="сообщений в секунду (default 20)")
    args = ap.parse_args()

    settings = get_settings()
    recipients = await _fetch_recipients()

    if args.test is not None:
        # В тест-режиме язык берём из БД, если юзер есть; иначе ru.
        lang = next((l for (tid, l) in recipients if tid == args.test), "ru")
        recipients = [(args.test, lang)]

    sent = _load_sent() if args.test is None else set()
    todo = [(tid, lang) for (tid, lang) in recipients if tid not in sent]

    by_lang: dict[str, int] = {}
    for _tid, lang in todo:
        key = (lang or "en").lower()
        by_lang[key] = by_lang.get(key, 0) + 1
    log.info(
        "recipients total=%d, already_sent=%d, to_send=%d, by_lang=%s",
        len(recipients), len(sent), len(todo), by_lang,
    )

    if args.dry_run:
        log.info("dry-run: ничего не отправлено")
        return

    bot = Bot(token=settings.bot_token)
    try:
        me = await bot.get_me()
        log.info("sending as @%s (id=%s)", me.username, me.id)
        delay = 1.0 / max(1.0, args.rate)
        ok = blocked = failed = 0
        for tid, lang in todo:
            try:
                await bot.send_message(
                    tid, _text_for(lang),
                    parse_mode="HTML", disable_web_page_preview=True,
                )
                ok += 1
                if args.test is None:
                    _mark_sent(tid)
            except TelegramForbiddenError:
                # Юзер заблокировал бота / удалил чат — считаем «доставлено в архив».
                blocked += 1
                if args.test is None:
                    _mark_sent(tid)
            except TelegramRetryAfter as exc:
                log.warning("flood wait %ss on %s — sleeping", exc.retry_after, tid)
                await asyncio.sleep(exc.retry_after + 0.5)
                try:
                    await bot.send_message(
                        tid, _text_for(lang),
                        parse_mode="HTML", disable_web_page_preview=True,
                    )
                    ok += 1
                    if args.test is None:
                        _mark_sent(tid)
                except Exception as exc2:
                    failed += 1
                    log.warning("retry failed for %s: %r", tid, exc2)
            except TelegramBadRequest as exc:
                failed += 1
                log.warning("bad request for %s: %r", tid, exc)
            except Exception as exc:
                failed += 1
                log.warning("send failed for %s: %r", tid, exc)
            if (ok + blocked + failed) % 200 == 0:
                log.info("progress: ok=%d blocked=%d failed=%d", ok, blocked, failed)
            await asyncio.sleep(delay)
        log.info("DONE: ok=%d blocked=%d failed=%d", ok, blocked, failed)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
