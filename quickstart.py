"""按官方 quickstart 回放一段录音：终端打印字幕，语音回复保存为 reply.wav。

用法: python quickstart.py input.wav   (16kHz 单声道 16bit；也支持裸 PCM)
"""
import argparse
import base64
import json
import time
import wave
from pathlib import Path

from websockets.sync.client import connect

from config import auth_headers, ws_url
from live_protocol import build_session_config, send_event, wait_until_updated

INPUT_RATE = 16000
OUTPUT_RATE = 24000
FRAME_BYTES = 3200  # 100ms 的 16kHz/16bit/单声道 PCM
SILENCE_SECONDS = 3
REPLY_TIMEOUT_SECONDS = 12


def load_pcm(path: Path) -> bytes:
    if path.suffix.lower() == ".wav":
        with wave.open(str(path), "rb") as wav:
            if wav.getnchannels() != 1 or wav.getsampwidth() != 2 or wav.getframerate() != INPUT_RATE:
                raise SystemExit("input.wav 需为 16kHz 单声道 16bit，请先执行: ffmpeg -i input.wav -ar 16000 -ac 1 input.wav")
            pcm = wav.readframes(wav.getnframes())
    else:
        pcm = path.read_bytes()
    if not pcm or len(pcm) % 2:
        raise SystemExit("输入音频必须是非空、偶数字节的 16 位 PCM")
    return pcm


def main():
    parser = argparse.ArgumentParser(description="回放录音，跑通 qwen-audio-4-live")
    parser.add_argument("audio", help="16kHz 单声道 16bit 的 .wav 或 .pcm")
    parser.add_argument("-o", "--output", default="reply.wav")
    args = parser.parse_args()

    audio = load_pcm(Path(args.audio))
    with connect(ws_url(), additional_headers=auth_headers(), close_timeout=2) as ws:
        send_event(ws, "session.update", session=build_session_config())
        wait_until_updated(ws)

        audio += bytes(INPUT_RATE * 2 * SILENCE_SECONDS)
        bytes_per_second = INPUT_RATE * 2
        start = time.monotonic()
        offset = 0
        deadline = start + len(audio) / bytes_per_second + REPLY_TIMEOUT_SECONDS
        closed = False

        with wave.open(args.output, "wb") as reply:
            reply.setparams((1, 2, OUTPUT_RATE, 0, "NONE", "not compressed"))
            while time.monotonic() < deadline:
                if offset < len(audio) and time.monotonic() >= start + offset / bytes_per_second:
                    frame = audio[offset:offset + FRAME_BYTES]
                    send_event(ws, "session.input_audio.append",
                               audio=base64.b64encode(frame).decode("ascii"))
                    offset += len(frame)
                try:
                    event = json.loads(ws.recv(timeout=0.02 if offset < len(audio) else 0.25))
                except TimeoutError:
                    continue

                event_type = event.get("type")
                if event_type == "session.output_audio.delta":
                    reply.writeframesraw(base64.b64decode(event["delta"]))
                elif event_type == "session.output_transcript.delta":
                    print(event["delta"], end="", flush=True)
                elif event_type == "session.input_transcript.delta":
                    print(f"\n[用户] {event['delta']}", end="", flush=True)
                elif event_type == "error":
                    raise RuntimeError(event.get("error"))
                elif event_type == "session.closed":
                    closed = True
                    break

            if not closed:
                send_event(ws, "session.close")
                close_deadline = time.monotonic() + 8
                while time.monotonic() < close_deadline:
                    try:
                        event = json.loads(ws.recv(timeout=max(0.0, close_deadline - time.monotonic())))
                    except TimeoutError:
                        break
                    if event.get("type") == "session.closed":
                        closed = True
                        break

        if not closed:
            raise TimeoutError("未收到 session.closed")
        if not reply.getnframes():
            raise RuntimeError("未收到语音回复")

    print(f"\n已保存语音回复: {Path(args.output).resolve()}")


if __name__ == "__main__":
    main()
