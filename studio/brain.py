"""One typed (or transcribed) turn, answered by whichever AI the site has chosen."""

import json
from collections.abc import Awaitable, Callable

from agent.history import Conversation, tool_uses
from agent.llm import LlmError, make_llm

from .tools import StudioTools

MAX_ROUNDS = 8


class Brain:
    def __init__(self, config, tools: StudioTools, llm_factory=make_llm):
        self._config = config
        self._tools = tools
        self._factory = llm_factory
        self.conversation = Conversation()
        self._provider: str | None = None

    async def answer(
        self, text: str, note: bool, on_text: Callable[[str], Awaitable[None]]
    ) -> str:
        settings = self._config.settings()
        provider = self._config.get("brain")
        if provider != self._provider:
            # One provider's tool calls and thinking can't be replayed to another.
            self.conversation = _words_only(self.conversation)
            self._provider = provider
        (self.conversation.add_note if note else self.conversation.add_customer)(text)
        if not getattr(settings, f"{provider}_api_key"):
            raise LlmError(f"{provider} kaliti kiritilmagan. \"AI va ovoz\" bo'limida API kalitni kiriting.")
        llm = self._factory(settings, patient=True)
        system = [{"type": "text", "text": self._tools.prompt()}]
        said: list[str] = []
        before = len(self.conversation.messages)
        try:
            for _ in range(MAX_ROUNDS):
                reply = await llm.reply(system, self._tools.definitions, self.conversation)
                if reply.stop_reason == "refusal":
                    return "Kechirasiz, bunga yordam bera olmayman."
                content = reply.content
                if reply.stop_reason != "tool_use":
                    content = [b for b in content if b["type"] != "tool_use"]
                self.conversation.add_assistant(content)
                if words := "".join(b["text"] for b in content if b["type"] == "text").strip():
                    said.append(words)
                    await on_text(words)
                calls = tool_uses(content)
                if not calls:
                    return " ".join(said)
                results = []
                for call in calls:
                    result = await self._tools.run(call["name"], call["input"])
                    results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": call["id"],
                            "content": json.dumps(result, ensure_ascii=False, default=str),
                            "is_error": not result["ok"],
                        }
                    )
                self.conversation.add_tool_results(results)
            raise LlmError("Juda ko'p amal bajarildi, javob tugamadi.")
        except LlmError:
            if len(self.conversation.messages) == before:
                self.conversation.add_note("The reply failed.")
            raise
        finally:
            await llm.close()

    def remember(self, speaker: str, text: str) -> None:
        """Words from a live voice session, so typed chat carries on from them."""
        if speaker == "user":
            self.conversation.add_customer(text)
        else:
            self.conversation.add_assistant([{"type": "text", "text": text}])

    def recent(self, limit: int = 4000) -> str:
        lines = [
            f"{'Customer' if m['role'] == 'user' else 'Aida'}: {block['text']}"
            for m in self.conversation.messages
            for block in m["content"]
            if block["type"] == "text"
        ]
        return "\n".join(lines)[-limit:]


def _words_only(old: Conversation) -> Conversation:
    new = Conversation()
    for message in old.messages:
        for block in message["content"]:
            if block["type"] != "text":
                continue
            if message["role"] == "user":
                new.add_customer(block["text"])
            else:
                new.add_assistant([block])
    return new
