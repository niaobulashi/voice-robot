import json
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv(BASE_DIR / ".env")

API_KEY = os.environ.get("DASHSCOPE_API_KEY", "")
WORKSPACE_ID = os.environ.get("WORKSPACE_ID", "")
REGION = os.environ.get("REGION", "cn-beijing")
MODEL = os.environ.get("MODEL", "qwen-audio-4-live")
VOICE = os.environ.get("VOICE", "zhixia")
INSTRUCTIONS = os.environ.get("INSTRUCTIONS", "你是语音助手。请用简短自然的中文回答。")
IDLE_TIMEOUT_S = int(os.environ.get("IDLE_TIMEOUT_S", "0") or 0)
DEFAULT_BOT = os.environ.get("BOT", "install-service")

# qwen-audio-4-live 的 session.model 固定为 beta；3.1-live 为 qwen-audio-4.0-realtime-preview
SERVER_MODEL = "beta" if MODEL == "qwen-audio-4-live" else "qwen-audio-4.0-realtime-preview"


def ws_url() -> str:
    if not WORKSPACE_ID:
        raise SystemExit("缺少 WORKSPACE_ID，请在 .env 中配置")
    return f"wss://{WORKSPACE_ID}.{REGION}.maas.aliyuncs.com/api-ws/v1/live?model={MODEL}"


def auth_headers() -> dict:
    if not API_KEY:
        raise SystemExit("缺少 DASHSCOPE_API_KEY，请在 .env 中配置")
    return {"Authorization": f"Bearer {API_KEY}"}


def load_bot(name: str | None = None) -> dict:
    """加载 robots.json 中某个机器人的配置（音色 / 提示词文件 / 开场白 / 结束语触发词）。

    每个机器人一份配置，提示词放 prompts/ 下独立文件，互不覆盖。
    """
    name = name or DEFAULT_BOT
    path = BASE_DIR / "robots.json"
    if not path.exists():
        raise SystemExit(f"缺少机器人配置文件: {path}")
    bots = json.loads(path.read_text(encoding="utf-8"))
    if name not in bots:
        raise SystemExit(f"未知机器人 '{name}'，可选: {', '.join(bots)}")

    cfg = {
        "name": name,
        "voice": VOICE,
        "instructions": INSTRUCTIONS,
        "greeting": "",
        "end_phrases": [],
        "tools": False,
    }
    cfg.update(bots[name])
    prompt_file = cfg.get("prompt_file")
    if prompt_file:
        prompt_path = BASE_DIR / prompt_file
        if not prompt_path.exists():
            raise SystemExit(f"提示词文件不存在: {prompt_path}")
        cfg["instructions"] = prompt_path.read_text(encoding="utf-8").strip()
    return cfg
