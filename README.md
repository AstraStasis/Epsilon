# Epsilon

A **100% local, interruptible Windows voice assistant** with a floating orb overlay, full desktop automation, local screen vision, and zero paid APIs.

Built around a lightweight standby supervisor (Vosk wake-word + double-clap detection) that spins up a disposable awake worker (Silero VAD v6 + Faster-Whisper + Ollama + Pocket-TTS / Kokoro / Piper) and unloads heavy models automatically when you put it to sleep.

---

## Features

- **Natural voice & barge-in:** Speak over replies to interrupt immediately; say *"stop"* to cancel.
- **Full Windows control:** Open/close/switch/snap apps, write & save documents or code (`.txt`, `.docx`, `.py`, `.cpp`, etc.), compile & run code, control Spotify/media/volume/brightness/dark mode, manage files, reminders, and long-term memory.
- **Local screen vision:** Ask *"what's on my screen?"* or *"what does this error mean?"* — uses a local Ollama vision model (`qwen3-vl:4b-instruct`). Screenshots never leave your PC.
- **Multiple local TTS engines:** **Kyutai Pocket-TTS** (CPU streaming + optional zero-shot voice cloning), **Kokoro-82M**, or **Piper**.
- **Group & call mode:** Say *"group mode on"* (only responds when addressed by name) or *"join the call"* (listens to Discord/Zoom via Windows loopback; remote voices are conversation-only and cannot trigger PC actions).
- **Optional Google integration:** Voice control for Google Calendar, Gmail, and Tasks (destructive actions like sending/deleting always require spoken confirmation).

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
| Wake from standby | *"Hey Jarvis"*, *"Hey Epsilon"*, *"Wake up"*, or **double-clap** | `Ctrl+Alt+Space` |
| Interrupt / cancel | Start speaking over a reply, or say *"stop"* | — |
| Hide / show orb (stay awake) | *"Hide"* / *"Show yourself"* or **double-clap** | `Ctrl+Alt+H` |
| Standby (unload models) | *"Go to sleep"* / *"Standby"* | `Ctrl+Alt+Space` |
| Quit completely | — | `Ctrl+Alt+Escape` |

*(If `Ctrl+Alt+Space` conflicts with another app, set `"wake_hotkey_key": "J"` in `epsilon.json` to use `Ctrl+Alt+J` instead.)*

> **Audio tip:** Use headphones for the cleanest barge-in interruption. Speaker mode (`"audio_mode": "speakers"`) is best-effort without hardware acoustic echo cancellation.

---

## Voices & Custom Voice Cloning

Epsilon ships configured with **Kyutai Pocket-TTS** (`"tts_backend": "pocket"`) using the built-in British male voice **`"george"`** — it runs on CPU (`0 GB VRAM`), streams at 24 kHz, and works immediately with no login required.

- **Built-in Pocket-TTS voices:** `george`, `charles`, `paul`, `peter_yearsley`, `stuart_bell`, `alba`, `javert`, `marius`, `jean` — set `"pocket_voice"` in `epsilon.json`.
- **Kokoro-82M voices:** Set `"tts_backend": "kokoro"` and `"voice"` to e.g. `bm_george`, `bm_daniel`, or `af_heart`.
- **Clone your own voice locally (Pocket-TTS):**
  1. Accept the free terms on [huggingface.co/kyutai/pocket-tts](https://huggingface.co/kyutai/pocket-tts) and log in locally (`hf auth login`).
  2. Place a clean **5–15 second mono WAV clip** (speech only, no background music) at `models/voices/my_voice.wav`.
  3. Set `"pocket_voice": "models/voices/my_voice.wav"` in `epsilon.json` and run a quick test:
     ```powershell
     .\.venv\Scripts\python.exe tests\voice_preview.py pocket
     ```
     Epsilon automatically caches the encoded voice embedding as a `.pocket.safetensors` file next to your clip for fast startup.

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
```

Logs and local state (`logs/epsilon.log`, `conversation.json`, `memory.json`, `reminders.json`, `secrets/`) stay strictly on your machine and are excluded from Git.
