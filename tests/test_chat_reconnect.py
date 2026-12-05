"""A chat page whose connection drops reconnects and carries on, not from the start."""

from fastapi.testclient import TestClient

from agent.history import Conversation
from agent.llm import Reply
from studio.brain import Brain, Chats
from studio.server import create_app
from tests.test_studio import HOST, Telegram, make_config


class Llm:
    """Answers with every message of the customer's it was sent."""

    def __init__(self, settings=None, patient=False):
        pass

    async def reply(self, system, tools, conversation):
        said = [
            b["text"]
            for m in conversation.messages
            if m["role"] == "user"
            for b in m["content"]
            if b["type"] == "text"
        ]
        return Reply([{"type": "text", "text": " | ".join(said)}], "end_turn")

    async def close(self):
        pass


def ask(ws, text: str) -> str:
    ws.send_json({"type": "text", "text": text})
    got = [ws.receive_json(), ws.receive_json()]
    assert got[1]["type"] == "turn_end"
    return got[0]["text"]


def test_a_reconnected_page_carries_on_with_its_own_chat(tmp_path):
    app = create_app(make_config(tmp_path), Telegram(), Llm, auth=False)
    with TestClient(app, base_url="http://localhost") as client:
        with client.websocket_connect("/ws?chat=tab-1", headers=HOST) as ws:
            assert ask(ws, "PS5 bormi?") == "PS5 bormi?"
        with client.websocket_connect("/ws?chat=tab-1", headers=HOST) as ws:
            assert ask(ws, "Slim olaman") == "PS5 bormi? | Slim olaman"
        # Another tab, and a page that sends no id, start their own.
        with client.websocket_connect("/ws?chat=tab-2", headers=HOST) as ws:
            assert ask(ws, "Salom") == "Salom"
        with client.websocket_connect("/ws", headers=HOST) as ws:
            assert ask(ws, "Salom") == "Salom"


def test_the_new_connection_may_arrive_before_the_old_one_is_seen_closing(tmp_path):
    app = create_app(make_config(tmp_path), Telegram(), Llm, auth=False)
    with TestClient(app, base_url="http://localhost") as client:
        with client.websocket_connect("/ws?chat=tab-1", headers=HOST) as old:
            ask(old, "PS5 bormi?")
            with client.websocket_connect("/ws?chat=tab-1", headers=HOST) as new:
                assert ask(new, "Slim olaman") == "PS5 bormi? | Slim olaman"
        # The old one closing last doesn't put its shorter conversation back.
        with client.websocket_connect("/ws?chat=tab-1", headers=HOST) as again:
            assert ask(again, "Qachon?") == "PS5 bormi? | Slim olaman | Qachon?"


def brain_with(*said: str) -> Brain:
    brain = Brain(None, None)
    for text in said:
        brain.conversation.add_customer(text)
        brain.conversation.add_assistant([{"type": "text", "text": "ok"}])
    return brain


def test_a_turn_cut_by_the_drop_comes_back_as_words_only():
    chats, old = Chats(), brain_with("PS5 bormi?")
    chats.attach(("ali", "t"), old)
    old.conversation.add_customer("Slim olaman")
    old.conversation.add_assistant([{"type": "tool_use", "id": "1", "name": "q", "input": {}}])
    chats.detach(("ali", "t"), old)
    new = Brain(None, None)
    chats.attach(("ali", "t"), new)
    kinds = [b["type"] for m in new.conversation.messages for b in m["content"]]
    # What the customer said stays; the call left without its result goes.
    assert kinds == ["text", "text", "text"]
    assert new.conversation.messages[-1]["content"][0]["text"] == "Slim olaman"


def test_closed_chats_are_forgotten_after_a_while_and_past_the_limit():
    now = [0.0]
    chats = Chats(minutes=30, most=2, clock=lambda: now[0])
    for name in ("a", "b", "c"):
        brain = brain_with(name)
        chats.attach(("ali", name), brain)
        chats.detach(("ali", name), brain)
    fresh = Brain(None, None)
    chats.attach(("ali", "a"), fresh)  # the oldest went when the third closed
    assert fresh.conversation.messages == []
    now[0] = 31 * 60
    late = Brain(None, None)
    chats.attach(("ali", "c"), late)
    assert late.conversation.messages == []
    assert isinstance(late.conversation, Conversation)


def test_one_login_cannot_take_another_ones_chat():
    chats, brain = Chats(), brain_with("PS5 bormi?")
    chats.attach(("ali", "t"), brain)
    chats.detach(("ali", "t"), brain)
    other = Brain(None, None)
    chats.attach(("vali", "t"), other)
    assert other.conversation.messages == []
