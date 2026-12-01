# Epsilon

A **100% local, AI Assistant** full desktop automation, local screen vision, and zero paid APIs.

Built around a lightweight standby supervisor (Vosk wake-word + double-clap detection) that spins up a disposable awake worker (Silero VAD v6 + Faster-Whisper + Ollama + Pocket-TTS / Kokoro / Piper) and unloads heavy models automatically when you put it to sleep.

---

## Features

- **Natural voice & barge-in:** Speak over replies to interrupt immediately; say *"stop"* to cancel.
- **Full Windows control:** Open/close/switch/snap apps, write & save documents or code (`.txt`, `.docx`, `.py`, `.cpp`, etc.), compile & run code, control Spotify/media/volume/brightness/dark mode, manage files, reminders, and long-term memory.
- **Local screen vision:** Ask *"what's on my screen?"* or *"what does this error mean?"* — uses a local Ollama vision model (`qwen3-vl:4b-instruct`). Screenshots never leave your PC.
- **Multiple local TTS engines:** **Kyutai Pocket-TTS** (CPU streaming + optional zero-shot voice cloning), **Kokoro-82M**, or **Piper**.
- **Group & call mode:** Say *"group mode on"* (only responds when addressed by name) or *"join the call"* (listens to Discord/Zoom via Windows loopback; remote voices are conversation-only and cannot trigger PC actions).
- **Optional Google integration:** Voice control for Google Calendar, Gmail, and Tasks (destructive actions like sending/deleting always require spoken confirmation).
- **Fact-checked answers:** Questions about the world ("who sang Lemon?", "is today a holiday?") are looked up in Wikipedia, web results and public-holiday data, answered only from what the sources say, and every name, title, date and number is checked against them before Epsilon speaks. If nothing supports an answer, it says so instead of guessing. Ask *"source?"* to hear where an answer came from.
- **Long-term memory:** Remembers verified facts (with their sources), summaries of older conversations, and things you tell it about yourself — all in a local `memory.db`.

---

## Fact-Checked Answers & Long-Term Memory

Small local models sound confident even when they are wrong. Epsilon therefore routes each request three ways: **PC actions**, **checked facts**, or **conversation** (opinions, jokes, advice and creative writing stay instant).

For a factual question:
1. *"Let me check, sir."* plays immediately, while the lookup runs (it starts in parallel with routing, so it is often already finished).
2. Wikipedia, DuckDuckGo results and — for holidays — the [Nager.Date](https://date.nager.at) public-holiday data for your Windows region are read in parallel (about 1–2 s). Result pages are read only if the first pass isn't enough.
3. The local model answers **only from those sources**; a checker then removes any sentence whose names, titles, dates or numbers don't appear in them (and catches an actor given as a character). Unsupported → a short *"I couldn't verify that"*.
4. Verified answers are stored in long-term memory with their sources, so asking again is answered in about a second without going online. Time-sensitive facts expire after a day.

| Say | What happens |
| --- | --- |
| *"Source?"* / *"Where did you get that?"* | Names the sources; *"open the source"* opens the page |
| *"That's wrong"* | The old claim is marked wrong, forgotten, and re-checked with fresh sources |
| *"Remember that …"* / *"Forget that …"* | Stores / removes a fact about you |
| *"What do you remember about me?"* | Lists what Epsilon has stored |

Only the public search words leave your PC — never your conversation, email, screen or overheard speech. Expect 2–4 s for a first-time factual answer. This reduces made-up answers substantially but cannot guarantee every answer is right; sources can be wrong too.

---

## Requirements

- **OS:** Windows 10 / 11
- **Python:** 3.12 (recommended)
- **GPU:** NVIDIA CUDA GPU with **6–8 GB+ VRAM** recommended (tested on RTX 3050 8 GB / 24 GB RAM; CPU fallback is supported)
- **Ollama:** [Install Ollama](https://ollama.com/download)

---

## Quick Start (5 Steps)

### 1. Clone the repository
```powershell
git clone https://github.com/AstraStasis/Epsilon.git
cd Epsilon
```

### 2. Create a virtual environment & install dependencies
```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```
*(If you have an NVIDIA GPU and want CUDA acceleration for Whisper/Kokoro, install the CUDA build of PyTorch from [pytorch.org](https://pytorch.org/get-started/locally/).)*

### 3. Download the wake-word model & pull the local LLM
```powershell
.\.venv\Scripts\python.exe setup_epsilon.py
ollama pull qwen3:4b-instruct-2507-q4_K_M
```
*(Optional, for screen vision: `ollama pull qwen3-vl:4b-instruct`)*

### 4. Create your config file
```powershell
copy epsilon.example.json epsilon.json
```
Edit `epsilon.json` if you want to pick a specific microphone (`--list-devices`), change the voice, or adjust timeouts. After your first awake run downloads the speech models into your local cache, you can set `"offline_models": true` in `epsilon.json` for strict offline mode.

### 5. Launch Epsilon
- Double-click **`run_epsilon.vbs`** (no console window), **or**
- Double-click **`run_epsilon.bat`** (with console logs), **or**
- Run `.\.venv\Scripts\python.exe main.py` (add `--awake` to skip standby on launch).

---

## Controls & Hotkeys

| Action | Voice / Gesture | Hotkey |
| --- | --- | --- |
| Wake from standby | *"Hey Epsilon"*, *"Wake up"*, or **double-clap** | `Ctrl+Alt+Space` |
| Interrupt / cancel | Start speaking over a reply, or say *"stop"* | — |
| Hide / show orb (stay awake) | *"Hide"* / *"Show yourself"* or **double-clap** | `Ctrl+Alt+H` |
| Standby (unload models) | *"Go to sleep"* / *"Standby"* | `Ctrl+Alt+Space` |
| Quit completely | — | `Ctrl+Alt+Escape` |

*(If `Ctrl+Alt+Space` conflicts with another app, set `"wake_hotkey_key": "J"` in `epsilon.json` to use `Ctrl+Alt+J` instead.)*

> **Audio tip:** Use headphones for the cleanest barge-in interruption. Speaker mode (`"audio_mode": "speakers"`) is best-effort without hardware acoustic echo cancellation.

---

## Voices & Custom Voice Cloning

Epsilon ships with **Kyutai Pocket-TTS** (`"tts_backend": "pocket"`) using the built-in British male voice **`"george"`** — it runs on CPU (`0 GB VRAM`), streams at 24 kHz, and works out of the box with no login required.

### Option 1: Pick a built-in voice (no login needed)
- **Pocket-TTS** (`"tts_backend": "pocket"`): set `"pocket_voice"` in `epsilon.json` to any built-in voice: `george`, `charles`, `paul`, `peter_yearsley`, `stuart_bell`, `alba`, `javert`, `marius`, or `jean`.
- **Kokoro-82M** (`"tts_backend": "kokoro"`): set `"voice"` to e.g. `bm_george` or `bm_daniel` (British male), `am_michael` (American male), or `af_heart` (American female).
- **Piper ONNX** (`"tts_backend": "piper"`): install `piper-tts`, download any `.onnx` + `.onnx.json` voice model into `models/piper/`, and point `"piper_model"` to it.

Preview any built-in voice before restarting:
```powershell
.\.venv\Scripts\python.exe tests\voice_preview.py pocket charles
.\.venv\Scripts\python.exe tests\voice_preview.py kokoro bm_daniel
```

### Option 2: Clone your own custom voice with Hugging Face (Pocket-TTS)
You can clone any voice locally from a short audio clip using Kyutai's gated Pocket-TTS weights:

1. **Unlock the model on Hugging Face (free):**
   - Sign in (or create a free account) at [huggingface.co](https://huggingface.co).
   - Open [huggingface.co/kyutai/pocket-tts](https://huggingface.co/kyutai/pocket-tts) and click **Agree and access**.
   - Create a **Read** access token at [huggingface.co/settings/tokens](https://huggingface.co/settings/tokens).
2. **Log in from your terminal:**
   ```powershell
   .\.venv\Scripts\hf.exe auth login
   ```
   Paste your Read token when prompted (it is stored locally in your Hugging Face cache, never in this repo).
3. **Add your reference audio clip:**
   - Prepare a clean **5–15 second clip** (`.wav`, `.mp3`, or `.flac`) of the target voice speaking steadily — no background music, laughter, or long pauses.
   - Place it in `models/voices/`, for example `models/voices/my_voice.wav`.
4. **Point `epsilon.json` to your clip and test it:**
   ```json
   "tts_backend": "pocket",
   "pocket_voice": "models/voices/my_voice.wav",
   "offline_models": false
   ```
   Run the preview once while online to download the cloning weights and play a sample:
   ```powershell
   .\.venv\Scripts\python.exe tests\voice_preview.py pocket
   ```
   Epsilon automatically saves a cached `my_voice.pocket.safetensors` file next to your clip for instant startup. After the preview succeeds, you can set `"offline_models": true` in `epsilon.json` and everything will run 100% offline.

*(Note: Keep any personal or copyrighted voice clips inside `models/voices/` — that folder is git-ignored so they stay strictly on your PC.)*

---

## Optional Integrations

### Google Calendar, Gmail & Tasks
1. Create a free Google Cloud project, enable the **Calendar**, **Gmail**, **Tasks**, and **People** APIs, and create an OAuth client (*Desktop app*).
2. Save the downloaded JSON as `secrets/google_client.json` (git-ignored).
3. Authorize once:
   ```powershell
   .\.venv\Scripts\python.exe setup_google.py
   ```
   Verify with `setup_google.py --check` or sign out with `--sign-out`.

### Experimental PersonaPlex (Full-Duplex Speech-to-Speech)
See [setup_personaplex.py](setup_personaplex.py) and `requirements-personaplex.txt` if you want to try NVIDIA's `personaplex-7b-v1` (conversation-only; no desktop tools).

---

## Key `epsilon.json` Settings

| Setting | Description |
| --- | --- |
| `model` / `vision_model` | Ollama chat and vision model tags |
| `tts_backend` | `"pocket"` (CPU, 24 kHz), `"kokoro"` (CUDA/CPU), or `"piper"` |
| `pocket_voice` / `voice` | Built-in voice name or path to a local `.wav` clip (Pocket-TTS) |
| `input_device` / `output_device` | `null` uses Windows defaults, or set a device index/name from `--list-devices` |
| `start_awake` | `true` wakes immediately on launch; `false` starts in low-RAM standby |
| `idle_seconds` | Seconds of inactivity before returning to standby (`0` disables auto-sleep) |
| `audio_mode` | `"headphones"` (default) or `"speakers"` |
| `clap_wake` / `clap_min_peak` | Toggle/tune double-clap wake |
| `offline_models` | Set `true` after first run to skip Hugging Face network checks |
| `home_country` | Two-letter country code for holiday questions (default: your Windows region) |

---

## Diagnostics & Tests

```powershell
# Check installed dependencies, models, vision, and Google status
.\.venv\Scripts\python.exe main.py --diagnose

# List audio input/output devices
.\.venv\Scripts\python.exe main.py --list-devices

# Test clap sensitivity
.\.venv\Scripts\python.exe main.py --clap-test

# Preview the configured voice
.\.venv\Scripts\python.exe tests\voice_preview.py

# Run unit tests
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_*.py -v

# Real local model, no actions performed: routing, planning, and live fact-checking replays
.\.venv\Scripts\python.exe tests\integration_routing.py
.\.venv\Scripts\python.exe tests\integration_features.py
.\.venv\Scripts\python.exe tests\integration_facts.py
```

Logs and local state (`logs/epsilon.log`, `conversation.json`, `memory.json`, `memory.db`, `reminders.json`, `secrets/`) stay strictly on your machine and are excluded from Git.
