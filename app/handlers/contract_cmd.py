"""/contract — owner-only: a model contract PDF made on the КП server (kp-helperAI, service contracts; owner 2026-12-04).

Usage (private chat, owner only):
- `/contract <request in any words>` -> the server answers with a draft card (buttons to switch options, then PDF);
- reply `/contract` (optionally with words) to a forwarded/pasted message -> that message's text is the request;
- reply `/contract <correction>` to the server's draft card -> the draft is corrected.
The text goes to the КП gateway signed like the kp: buttons (see kp_callbacks); the server does the rest and answers itself.
"""
import json
import logging
import time

import aiohttp
from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from app.config import Config
from app.handlers.kp_callbacks import sign

LOGGER = logging.getLogger(__name__)
router = Router()

USAGE = ("Напиши условия после команды, например:\n/contract англ, 1 акк, Skrill, без 7.3, сетка 900 1000 1100\n"
         "или ответь /contract на сообщение с условиями.")


@router.message(Command("contract"))
async def cmd_contract(message: Message, command: CommandObject, config: Config) -> None:
    if message.chat.type != "private":
        return
    if not config.owner_telegram_id or not message.from_user or message.from_user.id != config.owner_telegram_id:
        return
    if not config.kp_gateway_url or not config.kp_gateway_secret:
        await message.answer("КП-сервер не настроен")
        return
    words = (command.args or "").strip()
    reply = message.reply_to_message
    body = {"user_id": message.from_user.id, "chat_id": message.chat.id, "message_id": message.message_id}
    if reply and reply.from_user and reply.from_user.id == message.bot.id:  # correction to the server's draft card
        if not words:
            await message.answer("Напиши, что поменять: /contract <что изменить>")
            return
        body.update(data="kp:c:fix", text=words, reply_to=reply.message_id)
    else:
        quoted = (reply.text or reply.caption or "") if reply else ""
        text = "\n".join(t for t in (quoted, words) if t)
        if not text:
            await message.answer(USAGE)
            return
        body.update(data="kp:c:new", text=text[:6000])
    raw = json.dumps(body, ensure_ascii=False).encode()
    ts = str(int(time.time()))
    headers = {"Content-Type": "application/json", "X-KP-Timestamp": ts,
               "X-KP-Signature": sign(config.kp_gateway_secret, ts, raw)}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
            async with session.post(config.kp_gateway_url, data=raw, headers=headers) as resp:
                ok = resp.status == 200
                if not ok:
                    LOGGER.warning("kp gateway answered %s for /contract", resp.status)
    except Exception:
        LOGGER.exception("kp gateway unreachable")
        ok = False
    await message.answer("⏳ Принято, черновик придёт через несколько секунд" if ok else "КП-сервер не отвечает, попробуй позже")
