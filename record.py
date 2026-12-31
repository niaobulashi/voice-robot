"""录一段 16kHz 单声道 WAV。用法: python record.py input.wav 5"""
import sys
import wave

import sounddevice as sd

RATE = 16000


def main():
    output = sys.argv[1] if len(sys.argv) > 1 else "input.wav"
    seconds = float(sys.argv[2]) if len(sys.argv) > 2 else 5

    print(f"开始录音 {seconds} 秒，请说话...", flush=True)
    frames = int(seconds * RATE)
    data = sd.rec(frames, samplerate=RATE, channels=1, dtype="int16")
    sd.wait()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(RATE)
        wav.writeframes(data.tobytes())
    print("已保存", output)


if __name__ == "__main__":
    main()
