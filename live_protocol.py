import json
import time
import uuid

from config import INSTRUCTIONS, SERVER_MODEL, VOICE


def send_event(ws, event_type: str, **payload) -> None:
    ws.send(json.dumps({
        "type": event_type,
        "event_id": uuid.uuid4().hex,
        **payload,
    }, ensure_ascii=False))


def build_session_config(voice=None, instructions=None, tools=None, idle_timeout_s=0) -> dict:
    session = {
        "model": SERVER_MODEL,
        "modalities": ["text", "audio"],
        "voice": voice or VOICE,
        "delegation": {"type": "none"},
        "instructions": INSTRUCTIONS if instructions is None else instructions,
    }
    if tools:
        session["tools"] = tools
    if idle_timeout_s:
        session["idle_timeout_s"] = idle_timeout_s
        session["wake_policy"] = {"type": "speech", "vad_threshold": 0.5}
    return session


def wait_until_updated(ws, timeout: float = 20.0) -> dict:
    """发送 session.update 后阻塞等待 session.updated，返回生效的会话配置。"""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("等待 session.updated 超时")
        event = json.loads(ws.recv(timeout=remaining))
        event_type = event.get("type")
        if event_type == "session.updated":
            return event.get("session", {})
        if event_type == "error":
            raise RuntimeError(f"会话配置失败: {event.get('error')}")
        if event_type == "session.closed":
            raise RuntimeError(f"会话被关闭: {event.get('reason')}")
