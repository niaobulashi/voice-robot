"""语音机器人：麦克风实时上行 → qwen-audio-4-live 全双工对话 → 扬声器播放。

用法: python robot.py  （Ctrl+C 挂断）
"""
import argparse
import base64
import json
import math
import queue
import sys
import threading
import time
import wave
from array import array
from datetime import datetime
from zoneinfo import ZoneInfo

import sounddevice as sd
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from config import BASE_DIR, IDLE_TIMEOUT_S, auth_headers, load_bot, ws_url
from live_protocol import build_session_config, send_event, wait_until_updated

INPUT_RATE = 16000
OUTPUT_RATE = 24000
FRAME_BYTES = 3200  # 100ms 的 16kHz/16bit/单声道 PCM
INPUT_BLOCK_FRAMES = FRAME_BYTES // 2  # 1600 采样 = 100ms
SPEECH_RMS_THRESHOLD = 500  # 判断"用户在说话"的音量阈值（16bit PCM 的 RMS），环境安静/麦克风增益不同可调
HIGHPASS_HZ = 80             # 降噪：高通截止频率，去掉低频电流声/空调轰鸣
NOISE_GATE_THRESHOLD = 300   # 降噪：低于该 RMS 的帧视为底噪并衰减
NOISE_GATE_FLOOR = 0.15      # 降噪：底噪帧保留的增益（0=静音，1=不处理）


class Denoiser:
    """轻量收音降噪：一阶高通去低频嗡声 + 平滑噪声门压底噪（纯标准库，逐帧 100ms 处理）。"""

    def __init__(self, threshold: int = NOISE_GATE_THRESHOLD, floor: float = NOISE_GATE_FLOOR):
        self.threshold = threshold
        self.floor = floor
        self.hp_coef = math.exp(-2 * math.pi * HIGHPASS_HZ / INPUT_RATE)
        self.prev_x = 0.0
        self.prev_y = 0.0
        self.gain = 1.0

    def process(self, raw: bytes) -> bytes:
        src = array("h")
        src.frombytes(raw)
        if not src:
            return raw
        hp = []
        px, py, coef = self.prev_x, self.prev_y, self.hp_coef
        for v in src:
            y = coef * (py + v - px)
            px = v
            py = y
            hp.append(y)
        self.prev_x, self.prev_y = px, py

        rms = math.sqrt(sum(y * y for y in hp) / len(hp))
        target = self.floor if rms < self.threshold else 1.0
        self.gain += (target - self.gain) * 0.3
        g = self.gain
        out = array("h", (max(-32768, min(32767, int(y * g))) for y in hp))
        return out.tobytes()

TOOLS = [
    {
        "type": "function",
        "name": "get_current_time",
        "description": "获取当前日期、时间和星期",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "type": "function",
        "name": "get_weather",
        "description": "查询指定城市今天的天气",
        "parameters": {
            "type": "object",
            "properties": {
                "city": {"type": "string", "description": "城市名称，例如 北京"},
            },
            "required": ["city"],
        },
    },
]


def get_current_time() -> dict:
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    return {
        "datetime": now.strftime("%Y-%m-%d %H:%M:%S"),
        "weekday": "星期" + "一二三四五六日"[now.weekday()],
    }


def get_weather(city: str) -> dict:
    # 演示数据，接入真实天气接口时替换这里
    return {"city": city, "weather": "晴", "temperature_c": 22, "note": "演示数据"}


TOOL_HANDLERS = {
    "get_current_time": get_current_time,
    "get_weather": get_weather,
}


def run_tool(name: str, arguments: str) -> dict:
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        return {"error": f"未知工具: {name}"}
    try:
        kwargs = json.loads(arguments or "{}")
        return handler(**kwargs)
    except Exception as exc:
        return {"error": str(exc)}


class MicSender(threading.Thread):
    """持续采集麦克风并每 100ms 上行一帧 PCM。"""

    def __init__(self, ws, send_lock: threading.Lock, stop_event: threading.Event, user_wav=None,
                 audio_state=None, state_lock=None, user_segments=None, denoiser=None):
        super().__init__(daemon=True)
        self.ws = ws
        self.send_lock = send_lock
        self.stop_event = stop_event
        self.user_wav = user_wav
        self.audio_state = audio_state
        self.state_lock = state_lock
        self.user_segments = user_segments
        self.denoiser = denoiser

    def run(self):
        try:
            with sd.RawInputStream(
                samplerate=INPUT_RATE,
                channels=1,
                dtype="int16",
                blocksize=INPUT_BLOCK_FRAMES,
            ) as stream:
                while not self.stop_event.is_set():
                    data, _ = stream.read(INPUT_BLOCK_FRAMES)
                    raw = bytes(data)
                    if self.denoiser is not None:
                        raw = self.denoiser.process(raw)
                    now = time.monotonic()
                    if self.user_wav is not None:
                        self.user_wav.writeframesraw(raw)
                    if self.user_segments is not None:
                        self.user_segments.append((now, raw))
                    if self.audio_state is not None:
                        samples = array("h")
                        samples.frombytes(raw)
                        energy = sum(s * s for s in samples)
                        rms = (energy / len(samples)) ** 0.5 if samples else 0.0
                        if rms >= SPEECH_RMS_THRESHOLD:
                            with self.state_lock:
                                self.audio_state["last_voice_ts"] = now
                    if self.stop_event.is_set():
                        break
                    payload = base64.b64encode(raw).decode("ascii")
                    with self.send_lock:
                        send_event(self.ws, "session.input_audio.append", audio=payload)
        except Exception as exc:
            print(f"\n[麦克风错误] {exc}", flush=True)
            self.stop_event.set()


class Player(threading.Thread):
    """后台播放 24kHz PCM16LE 回复音频。"""

    def __init__(self):
        super().__init__(daemon=True)
        self.chunks: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.played: list = []  # (播放时间戳, 24kHz PCM)，用于混音
        self.writing = False

    def is_idle(self) -> bool:
        return self.chunks.empty() and not self.writing

    def put(self, chunk: bytes):
        self.chunks.put(chunk)

    def clear(self):
        try:
            while True:
                self.chunks.get_nowait()
        except queue.Empty:
            pass

    def stop(self):
        self.stop_event.set()
        self.chunks.put(None)

    def run(self):
        try:
            with sd.RawOutputStream(
                samplerate=OUTPUT_RATE,
                channels=1,
                dtype="int16",
                blocksize=0,
            ) as stream:
                while not self.stop_event.is_set():
                    try:
                        chunk = self.chunks.get(timeout=0.2)
                    except queue.Empty:
                        continue
                    if chunk is None:
                        break
                    self.played.append((time.monotonic(), chunk))
                    self.writing = True
                    try:
                        stream.write(chunk)
                    finally:
                        self.writing = False
        except Exception as exc:
            print(f"\n[扬声器错误] {exc}", flush=True)


def handle_frontend_call(ws, send_lock: threading.Lock, event: dict, handled: set):
    """处理前台函数调用：session.event → response.output_item.done → function_call。

    返回 (工具名, 耗时毫秒)；非函数调用返回 None。
    """
    inner = event.get("event") or {}
    item = inner.get("item") or {}
    if inner.get("type") != "response.output_item.done" or item.get("type") != "function_call":
        return None
    call_id = item.get("call_id")
    if not call_id or call_id in handled:
        return None
    handled.add(call_id)

    name = item.get("name", "")
    arguments = item.get("arguments", "{}")
    started = time.monotonic()
    result = run_tool(name, arguments)
    elapsed_ms = (time.monotonic() - started) * 1000
    print(f"\n[工具调用] {name} {arguments} ({elapsed_ms:.0f}ms)", flush=True)
    with send_lock:
        send_event(ws, "session.item.create", item={
            "type": "function_call_output",
            "call_id": call_id,
            "output": json.dumps(result, ensure_ascii=False),
        })
    return name, elapsed_ms


class Tee:
    """把控制台输出同时写入日志文件。"""

    def __init__(self, *streams):
        self.streams = streams

    def write(self, data):
        for stream in self.streams:
            try:
                stream.write(data)
                stream.flush()
            except Exception:
                pass
        return len(data)

    def flush(self):
        for stream in self.streams:
            try:
                stream.flush()
            except Exception:
                pass


def resample_16k_to_24k(raw: bytes) -> array:
    """16kHz PCM16LE → 24kHz PCM16LE（线性插值，1.5 倍升采样，避免把机器人 24k 音频降采样产生混叠噪声）。"""
    src = array("h")
    src.frombytes(raw)
    if not src:
        return array("h")
    n_out = (len(src) * 3) // 2
    out = array("h")
    for i in range(n_out):
        pos = i * (2 / 3)
        idx = int(pos)
        frac = pos - idx
        a = src[idx]
        b = src[idx + 1] if idx + 1 < len(src) else a
        out.append(int(a + (b - a) * frac))
    return out


def save_merged_wav(path, user_segments, bot_segments) -> bool:
    """按真实时间戳把用户（16kHz→24kHz）和机器人（24kHz）混成一条 24kHz 音轨。

    机器人音频保持原生 24kHz 不降采样，只对用户音频升采样，整段拼接后统一处理。
    """
    if not user_segments and not bot_segments:
        return False

    user = resample_16k_to_24k(b"".join(raw for _, raw in user_segments))
    bot = array("h")
    bot.frombytes(b"".join(raw for _, raw in bot_segments))

    starts = []
    if user_segments:
        starts.append((user_segments[0][0], user))
    if bot_segments:
        starts.append((bot_segments[0][0], bot))
    start_ts = min(ts for ts, _ in starts)

    total = 0
    for ts, seg in starts:
        end = int((ts - start_ts) * OUTPUT_RATE) + len(seg)
        if end > total:
            total = end

    mix = array("h", bytes(total * 2))
    for ts, seg in starts:
        offset = int((ts - start_ts) * OUTPUT_RATE)
        for i, value in enumerate(seg):
            j = offset + i
            if j >= total:
                break
            mixed = mix[j] + value
            if mixed > 32767:
                mixed = 32767
            elif mixed < -32768:
                mixed = -32768
            mix[j] = mixed

    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, OUTPUT_RATE, 0, "NONE", "not compressed"))
        wav.writeframes(mix.tobytes())
    return True


def main():
    parser = argparse.ArgumentParser(description="qwen-audio-4-live 实时语音机器人")
    parser.add_argument("--bot", default=None, help="robots.json 中的机器人配置名，默认读 .env 的 BOT")
    parser.add_argument("--voice", default=None, help="音色 ID，覆盖机器人配置")
    parser.add_argument("--instructions", default=None, help="提示词，覆盖机器人配置的 prompt_file")
    parser.add_argument("--idle", type=int, default=None, help="空闲待机秒数 5-60，0 关闭；默认读 .env")
    parser.add_argument("--no-tools", action="store_true", help="不注册演示函数")
    parser.add_argument("--no-record", action="store_true", help="不保存本次对话录音")
    parser.add_argument("--no-denoise", action="store_true", help="关闭收音降噪（默认开启：高通+噪声门）")
    args = parser.parse_args()

    bot = load_bot(args.bot)
    idle = IDLE_TIMEOUT_S if args.idle is None else args.idle
    session = build_session_config(
        voice=args.voice or bot["voice"],
        instructions=args.instructions or bot["instructions"],
        tools=TOOLS if (bot.get("tools") and not args.no_tools) else None,
        idle_timeout_s=idle,
    )

    record_dir = None
    user_wav = None
    bot_wav = None
    log_file = None
    user_segments: list = []
    if not args.no_record:
        record_dir = BASE_DIR / "recordings" / time.strftime("%Y%m%d-%H%M%S")
        record_dir.mkdir(parents=True, exist_ok=True)
        user_wav = wave.open(str(record_dir / "user.wav"), "wb")
        user_wav.setparams((1, 2, INPUT_RATE, 0, "NONE", "not compressed"))
        bot_wav = wave.open(str(record_dir / "bot.wav"), "wb")
        bot_wav.setparams((1, 2, OUTPUT_RATE, 0, "NONE", "not compressed"))
        log_file = open(record_dir / "log.txt", "w", encoding="utf-8")
        sys.stdout = Tee(sys.__stdout__, log_file)
        print(f"录音目录: {record_dir.resolve()}", flush=True)

    transcript_lines: list = []
    current = {"speaker": None, "text": []}

    def flush_transcript():
        if current["text"]:
            transcript_lines.append(f"{current['speaker']}: {''.join(current['text'])}")
            current["text"].clear()

    stop_event = threading.Event()
    send_lock = threading.Lock()
    player = Player()
    player.start()

    audio_state = {"last_voice_ts": None}
    state_lock = threading.Lock()
    turn = {"active": False, "baseline": None, "first_text": None, "first_audio": None,
            "audio_bytes": 0, "tools": []}

    def start_turn():
        turn.update(active=True, baseline=None, first_text=None, first_audio=None,
                    audio_bytes=0, tools=[])

    def mark_baseline():
        if turn["baseline"] is None:
            with state_lock:
                turn["baseline"] = audio_state["last_voice_ts"]
        return turn["baseline"]

    def end_turn():
        if not turn["active"]:
            return
        parts = []
        base = turn["baseline"]
        if base is not None and turn["first_text"] is not None:
            parts.append(f"首字 {turn['first_text'] - base:.2f}s")
        if base is not None and turn["first_audio"] is not None:
            parts.append(f"首包语音 {turn['first_audio'] - base:.2f}s")
        if turn["audio_bytes"]:
            parts.append(f"语音时长 {turn['audio_bytes'] / (OUTPUT_RATE * 2):.2f}s")
        if turn["tools"]:
            parts.append("工具 " + ", ".join(f"{n} {ms:.0f}ms" for n, ms in turn["tools"]))
        if parts:
            print(f"\n[耗时] " + " | ".join(parts), flush=True)
        turn.update(active=False, baseline=None, first_text=None, first_audio=None,
                    audio_bytes=0, tools=[])

    with connect(ws_url(), additional_headers=auth_headers(), close_timeout=2) as ws:
        send_event(ws, "session.update", session=session)
        wait_until_updated(ws)
        print(f"会话已就绪（机器人 {bot['name']} / 音色 {session['voice']}），Ctrl+C 挂断\n", flush=True)

        if bot.get("greeting"):
            # 触发开场白：给模型一个“通话已接通”的提示，让它按提示词说出固定开场白
            send_event(ws, "session.item.create", item={
                "role": "user",
                "type": "message",
                "content": [{"type": "input_text", "text": "（通话已接通）"}],
            })

        end_phrases = bot.get("end_phrases") or []
        pending_end = None
        last_audio_ts = 0.0

        sender = MicSender(ws, send_lock, stop_event, user_wav=user_wav,
                           audio_state=audio_state, state_lock=state_lock,
                           user_segments=user_segments,
                           denoiser=None if args.no_denoise else Denoiser())
        sender.start()
        handled_calls: set = set()
        closed = False

        try:
            while True:
                try:
                    event = json.loads(ws.recv(timeout=0.3))
                except TimeoutError:
                    if stop_event.is_set():
                        break
                    if pending_end is not None and player.is_idle() and time.monotonic() - max(pending_end, last_audio_ts) > 1.5:
                        print("\n[流程结束，自动挂断]", flush=True)
                        break
                    continue

                event_type = event.get("type")
                if event_type == "session.output_audio.delta":
                    last_audio_ts = time.monotonic()
                    raw = base64.b64decode(event["delta"])
                    if not turn["active"]:
                        start_turn()
                    if turn["first_audio"] is None:
                        mark_baseline()
                        turn["first_audio"] = time.monotonic()
                    turn["audio_bytes"] += len(raw)
                    if bot_wav is not None:
                        bot_wav.writeframesraw(raw)
                    player.put(raw)
                elif event_type == "session.output_audio.interrupted":
                    player.clear()
                elif event_type == "session.input_transcript.delta":
                    if current["speaker"] != "用户":
                        flush_transcript()
                        current["speaker"] = "用户"
                        if turn["active"]:
                            end_turn()
                        print("\n[用户] ", end="", flush=True)
                    current["text"].append(event["delta"])
                    print(event["delta"], end="", flush=True)
                elif event_type == "session.output_transcript.delta":
                    if current["speaker"] != "机器人":
                        flush_transcript()
                        current["speaker"] = "机器人"
                        print("\n[机器人] ", end="", flush=True)
                    if not turn["active"]:
                        start_turn()
                    if turn["first_text"] is None:
                        mark_baseline()
                        turn["first_text"] = time.monotonic()
                    current["text"].append(event["delta"])
                    print(event["delta"], end="", flush=True)
                    if end_phrases and pending_end is None:
                        spoken = "".join(current["text"])
                        if any(phrase in spoken for phrase in end_phrases):
                            pending_end = time.monotonic()
                elif event_type == "session.event":
                    timing = handle_frontend_call(ws, send_lock, event, handled_calls)
                    if timing:
                        if not turn["active"]:
                            start_turn()
                        turn["tools"].append(timing)
                elif event_type == "session.paused":
                    print("\n[待机中，说话即可唤醒]", flush=True)
                elif event_type == "session.resumed":
                    print("\n[已唤醒]", flush=True)
                elif event_type == "error":
                    print(f"\n[错误] {event.get('error')}", flush=True)
                elif event_type == "session.closed":
                    closed = True
                    print(f"\n\n[会话结束] reason={event.get('reason')} usage={event.get('usage')}", flush=True)
                    break

                if pending_end is not None and player.is_idle() and time.monotonic() - max(pending_end, last_audio_ts) > 1.5:
                    print("\n[流程结束，自动挂断]", flush=True)
                    break
        except KeyboardInterrupt:
            print("\n正在挂断...", flush=True)
        except ConnectionClosed as exc:
            print(f"\n[连接断开] {exc}", flush=True)
        finally:
            stop_event.set()
            sender.join(timeout=1.0)
            if not closed:
                try:
                    with send_lock:
                        send_event(ws, "session.close")
                    close_deadline = time.monotonic() + 8
                    while time.monotonic() < close_deadline:
                        try:
                            event = json.loads(ws.recv(timeout=max(0.0, close_deadline - time.monotonic())))
                        except TimeoutError:
                            break
                        if event.get("type") == "session.closed":
                            print(f"[会话结束] reason={event.get('reason')} usage={event.get('usage')}", flush=True)
                            break
                except ConnectionClosed:
                    pass
            player.stop()
            flush_transcript()
            end_turn()
            if bot_wav is not None:
                bot_wav.close()
            if user_wav is not None:
                user_wav.close()
            if record_dir is not None:
                text = "\n".join(transcript_lines)
                (record_dir / "transcript.txt").write_text(text + ("\n" if text else ""), encoding="utf-8")
                if save_merged_wav(record_dir / "merged.wav", user_segments, player.played):
                    print(f"录音已保存: {record_dir.resolve()} (user.wav / bot.wav / merged.wav / transcript.txt / log.txt)", flush=True)
                else:
                    print(f"录音已保存: {record_dir.resolve()} (user.wav / bot.wav / transcript.txt / log.txt)", flush=True)
            if log_file is not None:
                sys.stdout = sys.__stdout__
                log_file.close()


if __name__ == "__main__":
    main()
