"""Lets the Telegram bot use the AI, model and instructions chosen on the site.

The site's settings are read before every reply, so a change needs no restart.
"""

import logging

from agent.history import Conversation
from agent.llm import make_llm

from .config import DATA, Config

log = logging.getLogger("aida.chat.site")

SHARED_NOTE = (
    "# The owner's database\n\nThis store's products, prices and stock are only in its "
    "connected database: use describe_databases, then query_database. The catalog, order, "
    "invoice and order-status tools described above are switched off, so never mention "
    "payment links or stock holds. Take every order with create_request: an operator then "
    "contacts the customer."
)
# The tools of the sample store that ships with the project.
SAMPLE_STORE = {"search_catalog", "check_stock", "create_order", "generate_invoice",
                "get_order_status", "notify_admin_order"}  # fmt: skip
# What Google accepts for a tool call that another AI made.
NO_SIGNATURE = {"google": {"thought_signature": "skip_thought_signature_validator"}}
USED = ("llm_provider", "gemini_model", "openai_model", "aida_model",
        "gemini_api_key", "openai_api_key", "anthropic_api_key")  # fmt: skip


def site_context(folder=DATA) -> tuple[str, frozenset[str], dict]:
    """What a phone call takes from the dashboard: extra instructions, tools to leave out,
    and the voice, language and model chosen there."""
    config = Config(folder)
    linked = config.get("telegram_link")
    extra = []
    if linked and (text := config.get("instructions")):
        extra.append(f"# The owner's instructions\n\n{text}")
    own = bool(config.get("db_url") and config.get("bot_tables"))
    if own:
        extra.append(SHARED_NOTE)
    chosen = {}
    if linked:
        site = config.settings()
        chosen = {n: getattr(site, n) for n in ("voice_language", "gemini_voice", "gemini_live_model")}
        if site.gemini_api_key:
            chosen["gemini_api_key"] = site.gemini_api_key
    return "\n\n".join(extra), frozenset(SAMPLE_STORE if own else ()), chosen


class SiteLlm:
    """The same interface as agent.llm.Claude, for whichever AI the site names."""

    def __init__(self, settings, folder=DATA, factory=make_llm):
        self._settings = settings
        self._folder = folder
        self._factory = factory
        self._llm = None
        self._made_for = None
        self._provider = settings.llm_provider
        self._current()

    def _current(self):
        """Switch AI if the site says so. Returns the old one, and Aida's extra text."""
        config = Config(self._folder)
        linked = config.get("telegram_link")
        settings = self._settings
        if linked:
            chosen = config.settings()
            settings = settings.model_copy(update={n: getattr(chosen, n) for n in USED})
        made_for = tuple(_plain(getattr(settings, name)) for name in USED)
        old = None
        if made_for != self._made_for:
            old, self._llm = self._llm, self._factory(settings, patient=True)
            self._made_for = made_for
            self._provider = settings.llm_provider
            log.info("answering with %s", self._provider)
        extra = []
        if linked and (text := config.get("instructions")):
            extra.append(f"# The owner's instructions\n\n{text}")
        self._own_data = bool(config.get("db_url") and config.get("bot_tables"))
        if self._own_data:
            extra.append(SHARED_NOTE)
        return old, [{"type": "text", "text": "\n\n".join(extra)}] if extra else []

    @property
    def has_credentials(self) -> bool:
        return self._llm.has_credentials

    @property
    def key_name(self) -> str:
        return self._llm.key_name

    async def close(self) -> None:
        await self._llm.close()

    async def warm(self, system, tools) -> None:
        await self._llm.warm(system, tools)

    async def reply(self, system, tools, conversation, on_text=lambda text: None):
        old, extra = self._current()
        if old:
            await old.close()
        if self._own_data:
            tools = [t for t in tools if t["name"] not in SAMPLE_STORE]
        fitted = _fitted(conversation, self._provider)
        return await self._llm.reply([*system, *extra], tools, fitted, on_text)


def _plain(value) -> str:
    return str(value.get_secret_value() if hasattr(value, "get_secret_value") else value)


def _fitted(conversation: Conversation, provider: str) -> Conversation:
    """The history as this provider accepts it, even if another one made part of it.

    A copy: the saved conversation keeps everything.
    """

    def block_for(block: dict) -> dict:
        if block["type"] != "tool_use":
            return block
        if provider == "gemini":
            return {"extra_content": NO_SIGNATURE, **block}
        return {k: v for k, v in block.items() if k != "extra_content"}

    out = Conversation()
    out.messages = [
        {**message, "content": [block_for(b) for b in message["content"]]}
        for message in conversation.messages
    ]
    return out
