import logging
from typing import Any

from aiogram import Bot, Dispatcher

from app.config import Config
from app.handlers import (
    access, accounting_rename, contract_cmd, kp_callbacks, lists, start, nlp_callbacks, notifications, reports,
    salary_callbacks, tango, wml_callbacks, wml_export_cmd,
)
from app.services import NotionClient
from app.services.sheets import SheetsClient
from app.state import MemoryState, RecentModels

LOGGER = logging.getLogger(__name__)


def create_dispatcher(config: Config) -> tuple[Bot, Dispatcher, NotionClient, Any, Any]:
    """Create bot, dispatcher and services."""
    bot = Bot(token=config.telegram_bot_token)
    dp = Dispatcher()

    # Register handlers in priority order:
    dp.include_router(access.router)       # /start without access -> request to owner, /access
    dp.include_router(notifications.router) # /shoots command
    dp.include_router(tango.router)        # /tango command
    dp.include_router(reports.router)      # /reports command (salary report)
    dp.include_router(accounting_rename.router)  # /rename_month command
    dp.include_router(lists.router)        # /lists + "📋 Lists" button (overdue orders, low content)
    # Salary report "Добавить в таблицу" button (salary_add: prefixed callbacks)
    dp.include_router(salary_callbacks.router)
    # NLP callback router (handles nlp: prefixed callbacks, including report detail)
    dp.include_router(nlp_callbacks.router)
    # КП server buttons (kp: prefixed callbacks) -> signed forward to its gateway
    dp.include_router(kp_callbacks.router)
    # /contract (owner only) -> КП server contracts service via the same signed gateway
    dp.include_router(contract_cmd.router)
    # WML "Add to Notion" button (wml_add: prefixed callbacks)
    dp.include_router(wml_callbacks.router)
    # /wml_test_orders + its send button (owner only)
    dp.include_router(wml_export_cmd.router)
    # 2. Fallback router (NLP + /start) - handles all unmatched text messages
    dp.include_router(start.router)        # MUST BE LAST - catches all text via NLP

    # Create services
    notion = NotionClient(config.notion_token)
    sheets = SheetsClient(config.google_service_account_info) if config.google_service_account_info else None
    if config.redis_url:
        from app.state.redis_recent import RedisRecentModels
        from app.state.redis_state import RedisMemoryState

        memory_state = RedisMemoryState(redis_url=config.redis_url)
        recent_models = RedisRecentModels(redis_url=config.redis_url)
    else:
        memory_state = MemoryState()
        recent_models = RecentModels()

    # Inject dependencies
    dp["config"] = config
    dp["notion"] = notion
    dp["sheets"] = sheets
    dp["memory_state"] = memory_state
    dp["recent_models"] = recent_models

    router_names = [r.name or r.__class__.__name__ for r in dp.sub_routers]
    LOGGER.info("Bot dispatcher created, routers=%s", router_names)

    # Log message handler count in the fallback (start) router
    msg_handlers = start.router.message.handlers
    LOGGER.info(
        "start.router message handlers: %d entries = %s",
        len(msg_handlers),
        [type(h.callback).__name__ if hasattr(h, 'callback') else str(h) for h in msg_handlers],
    )

    return bot, dp, notion, memory_state, recent_models
