# voice-robot — qwen-audio-4-live 语音机器人

## 安装（conda）

```bash
cd E:\workspace\python\voice-robot
conda env create -f environment.yml
conda activate voice-robot
```

已创建过环境时直接 `conda activate voice-robot`（环境在 `E:\server\miniconda3\envs\voice-robot`）。

编辑 `.env`：`DASHSCOPE_API_KEY`、`WORKSPACE_ID`（默认 `llm-kb8cnhojfztojv7i`）、`VOICE`、`INSTRUCTIONS`、`IDLE_TIMEOUT_S`。

## 运行

```bash
# 1) 实时语音对话（默认机器人 install-service：固定开场白 + 安装流程）
python robot.py
python robot.py --bot install-service          # 指定 robots.json 里的机器人配置
python robot.py --voice yunshu --idle 30      # 30 秒空闲进入待机，语音唤醒
python robot.py --no-tools                     # 关闭前台函数
python robot.py --no-record                    # 不保存录音
python robot.py --no-denoise                   # 关闭收音降噪

# 2) 录音回放验证（对应官方 quickstart）
python record.py input.wav 5
python quickstart.py input.wav                 # 输出字幕 + reply.wav

# 3) 官方示例复现（WAV 转 PCM）
ffmpeg -i input.wav -ar 16000 -ac 1 -f s16le input.pcm
python quickstart.py input.pcm
```

## 机器人配置（每个机器人独立提示词）

- `robots.json`：每个机器人一项配置：`voice` 音色、`prompt_file` 提示词文件、`greeting` 固定开场白、`end_phrases` 命中后自动挂断的结束语、`tools` 是否启用演示函数。
- `prompts/<name>.md`：该机器人的提示词，新增机器人只需在 `robots.json` 加一项并在 `prompts/` 放一份 md。
- 默认机器人取 `.env` 的 `BOT`（当前 `install-service`），可用 `--bot` 临时切换。
- 当前 `install-service`：接通后先说固定开场白「请问你选择您需要的是安装还是维修？」，按提示词走完 产品类型 → 型号 → 电话 → 地址（省/市/区/街道）→ 地址核对 → 结束语；命中结束语（「感谢您的来电」/「转接人工客服」）且播完后自动挂断。

## 验证

- `python robot.py` 启动后打印 `会话已就绪（音色 zhixia）`，对话时输出 `[用户]` / `[机器人]` 字幕并听到回复，Ctrl+C 后打印 `[会话结束] reason=close_requested usage={...}`。
- 每轮机器人回答结束时（或挂断时）打印一行耗时：`[耗时] 首字 0.65s | 首包语音 0.82s | 语音时长 2.10s | 工具 get_current_time 1ms`。基准是检测到的用户最后一段说话时刻（`robot.py` 中 `SPEECH_RMS_THRESHOLD=500`，环境嘈杂可调高）。
- 挂断后打印 `录音已保存: E:\workspace\python\voice-robot\recordings\<时间戳>`，目录内含 `user.wav`（麦克风 16kHz）、`bot.wav`（回复 24kHz）、`merged.wav`（按真实时间对齐混音后的完整对话，24kHz，可直接播放）、`transcript.txt`（字幕文本）、`log.txt`（完整控制台日志：字幕、耗时、工具调用、会话结束等）；`--no-record` 关闭保存。
- 收音默认开启轻量降噪（`robot.py` 顶部参数可调）：一阶高通 `HIGHPASS_HZ=80` 去低频嗡声/电流声，噪声门 `NOISE_GATE_THRESHOLD=300` / `NOISE_GATE_FLOOR=0.15` 把低于阈值的底噪帧压到 15%；处理后的音频同时用于上行和录音（user.wav / merged.wav）。
- 问「现在几点」应出现 `[工具调用] get_current_time`，机器人用语音播报时间。
- `python quickstart.py input.wav` 结束打印 `已保存语音回复` 且 `reply.wav` 非空（24kHz PCM16 单声道）。

## 红线

- 必须走业务空间专属域名 `wss://{WORKSPACE_ID}.cn-beijing.maas.aliyuncs.com/api-ws/v1/live?model=qwen-audio-4-live`；API Key 与 WORKSPACE_ID 必须同地域。
- 上行 16kHz / 下行 24kHz，均为 16bit 小端单声道 PCM，无 WAV 头；`session.updated` 之后才能发音频。
- `session.delegation.type` 必须显式给 `none`（或 `client` / `responses`），`session.model` 用 `beta`。
- `.env` 已加入 `.gitignore`，不要提交 API Key。
- 用扬声器外放时麦克风会收到自己的声音导致误触发，调试时戴耳机。
