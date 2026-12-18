# Epsilon

A **100% local voice assistant** for Windows with full desktop automation, streaming screen-wide computer use, local vision, and zero paid APIs.

Built around a lightweight standby supervisor (Vosk wake-word + double-clap detection) that spins up a disposable awake worker (Silero VAD v6 + Faster-Whisper + Ollama + Pocket-TTS / Kokoro / Piper) and unloads heavy models automatically when you put it to sleep.

---

## Features

- **Natural voice & barge-in:** Speak over replies to interrupt immediately; say *"stop"* to cancel.
- **Full Windows control & direct coding:** Open/close/switch/minimize/snap apps, write & save documents or multi-file coding projects directly into any requested folder and run them immediately without opening Notepad (`.py`, `.cpp`, `.js`, `.html`, etc.), control Spotify/media/volume/brightness/dark mode, manage files, reminders, and long-term memory.
- **Universal screen-wide computer use & local vision:** Control **any application visible on screen** (browsers, Spotify, Discord, VS Code, Paint, Blender, Premiere Pro, After Effects, Photoshop, File Explorer, Settings, etc.) by voice: click, double-click, right-click, hover, drag, type, scroll, open spoken domains directly (*"go to Amazon.com"*), highlight targets (*"show me where Export is"*), steer live (*"click the video below it"*), or run multi-step visual tasks (`run_gui_task`). Powered by a 0-VRAM ~2 Hz multi-window CPU UIA/frame-diff observer (`screen_observer.py` — single-call COM UIA with up to 220 body-prioritized `#N` elements & modal dialog context), streaming line-by-line local VLM execution (`gui_stream.py` with `qwen3-vl:4b-instruct`), tagged Win32 input with keyboard-layout pinning (`win_input.py`), `auto` / `background` / `drive` / `dry_run` / `guide` modes, click-through Win32 Guide Mode arrows, target reticles, step badges & click ripples (`annotator.py`), global `Esc×2` emergency stop & human takeover hooks, a dialog-aware offline safety gate, and password-field pixel blackout before frames reach the vision model. Screenshots never leave your PC.
- **Multiple local TTS engines:** **Kyutai Pocket-TTS** (CPU streaming + optional zero-shot voice cloning), **Kokoro-82M**, or **Piper**.
- **Group & call mode:** Say *"group mode on"* (only responds when addressed by name) or *"join the call"* (listens to Discord/Zoom via Windows loopback; remote voices are conversation-only and cannot trigger PC actions).
- **Optional Google integration:** Voice control for Google Calendar, Gmail, and Tasks (destructive actions like sending/deleting always require spoken confirmation).
- **Fact-checked answers:** Questions about the world ("who sang Lemon?", "is today a holiday?") are looked up in Wikipedia, web results and public-holiday data, answered only from what the sources say, and every name, title, date and number is checked against them before Epsilon speaks. If nothing supports an answer, it says so instead of guessing. Ask *"source?"* to hear where an answer came from.
- **Long-term memory:** Remembers verified facts (with their sources), summaries of older conversations, and things you tell it about yourself — all in a local `memory.db`.
- **Proactive:** a morning / welcome-back briefing, quiet system alerts (GPU heat, RAM, disk, battery) and *"let me know when…"* watchers — spoken only when you are not talking to it.
- **Works while you talk:** research, long drafts, whole-PC file searches and test runs happen in the background (*"On it, sir"*) and are announced when ready.
- **Phone & smart home:** talk to Epsilon from your phone over Tailscale, hop the voice between PC and phone, and control Home Assistant lights, plugs, blinds and scenes.
- **Commands from standby:** *"Epsilon, pause the music"*, *"Epsilon, volume 30"* or *"Epsilon, set a 10 minute timer"* run straight from standby without loading the GPU models, in English, Tagalog or Taglish.
- **Timers, alarms & routines:** countdown timers and wake-up alarms that also go off from standby, plus your own one-phrase PC routines (*"focus mode"*, *"gaming mode"*).
- **Ask your own notes:** point Epsilon at a folder of study PDFs, Word files and Markdown notes, and it answers from them with the file and page it used, fully offline.
- **Dynamic corner orb & futuristic floating HUD cards:** Click-through **30 px** glowing amber corner orb (`ui.py`, visible only when awake, 4× supersampled centered geometric `ε` logo, rotating orbital arcs, true per-pixel alpha, dynamic cursor-evasion that glides out of reach when your mouse approaches and returns home smoothly, configurable `orb_size` and `orb_corner`) paired with per-pixel-alpha Win32 floating HUD cards (`hud_cards.py`) with beam-unfold/collapse animations, spring reflow, and compact pills for timers, weather, sources, live captions, camera vision, and phone drops — never steals focus, auto-clears below the orb, and suppresses in fullscreen games.
- **Live physical camera vision:** say *"Open the camera"*, *"Look at the camera"*, or *"Scan the QR code"* to inspect hardware/components/QR codes through your PC webcam (`camera.py`, 30 FPS live preview window + `qwen3-vl:4b-instruct`) or your phone's rear camera directly over the Tailscale PWA.
- **Productivity, study & desk security:** per-app voice audio mixing (`pycaw`), meeting/lecture note-taker (Markdown + `.docx`), phone↔PC instant drop, live bilingual interpreter, 20-entry non-secret clipboard history, Focus/Pomodoro coach, preview-and-undo folder organizer, YouTube transcript summarizer & timestamp jumper, NVENC screen clip recorder, WinRT VIP notification reader, Desk Sentry Mode, local SVG flowchart diagrams, and a self-healing Python coding loop.
- **Jarvis Web Control Center, hardware bridge & extensibility:** authenticated web dashboard at `/dashboard` over Tailscale, optional USB/ESP32 serial hardware bridge (`firmware/epsilon_esp32/epsilon_esp32.ino`) for IR blasters/LEDs/servos/relays/sensors without touching your ISP modem, teach-by-example workflows, opt-in Playwright/CDP browser adapter, offline PDF/image/video/SRT tools, expense & journal/habit trackers, procedural focus soundscapes, adaptive persona modes (`normal`/`work`/`tutor`/late-night `auto`), drop-in `epsilon/plugins/` tools (`@epsilon_tool`), and Wake-on-LAN / multi-PC Tailscale mesh.

---

## Jarvis Features

| Say | What happens |
| --- | --- |
| *"Brief me"* / *"What does my day look like?"* | Date and time, weather (if `weather_location` is set), today's events and unread mail (if Google is connected) and today's reminders. Also given automatically on the first wake of the day and when you come back after 2+ hours away |
| *"Let me know when the render finishes"* / *"…when an email from Sam arrives"* | A watcher fires once and speaks up; *"what are you watching?"*, *"stop watching the render"* |
| *"What's this?"* / *"Read this error"* (pointing with the mouse) | Looks at an 800×600 crop around the cursor instead of the whole screen |
| *"Research solar batteries properly"* / *"Draft a report on…"* | Runs in the background, saves a Word file in `Documents\Epsilon`, and offers to open it when done. *"What are you working on?"*, *"cancel the research"* |
| *"Create a Python program in Desktop/calc and run it"* | Generates single- or multi-file code directly in that folder (no Notepad needed), validates Python syntax, and launches it immediately |
| *"Did I break anything? Run the tests"* / *"What did I change?"* | Read-only developer tools for the project open in VS Code: git status/diff summary, tests, the file you're editing. Epsilon never commits, pushes or resets |
| *"Switch to my phone"* / *"Transfer it to my phone"* / *"Back to the PC"* / *"Play on both"* / *"Follow me"* | Moves Epsilon's voice between devices (`follow me` answers wherever you asked from) |
| *"Turn off the kitchen lights"* / *"Dim the desk lamp to 20"* / *"Movie mode"* | Home Assistant devices by their friendly names, plus your own scene macros |

Other apps are ducked while you talk and while Epsilon answers, and short synthesized chimes mark clap-wake and finished tasks (`auto_duck`, `hud_chimes`).

### Better turn-taking and voice ID (optional)
`setup_epsilon.py` also downloads two small ONNX models into `models/`:
- **Smart end-of-turn** (`"smart_turn_detection": true`): Epsilon waits through mid-sentence pauses (*"open the… uh… downloads folder"*) and answers sooner when you've clearly finished. Model: [pipecat-ai smart-turn v3.2](https://huggingface.co/pipecat-ai/smart-turn-v3) (BSD-2-Clause).
- **Owner voice ID** (`"voice_id_enabled": true`, default threshold `0.58`): run `main.py --enroll-voice` once (5 short phrases), check with `--verify-voice`. Short 1–2 s follow-ups inherit your recent owner session for 60 s so follow-up questions keep context, while confirmations for destructive/outward actions always require fresh owner verification. Other voices are treated as guests: they can chat and ask general questions, but your email, calendar, memory, files, clipboard, code execution, and destructive actions are refused. Model: [WeSpeaker ResNet34-LM](https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM) (CC-BY-4.0). The voice print stays in `models/voices/` (git-ignored).

### Speakers, headphones & auto audio mode
With `"audio_mode": "auto"` (default), Epsilon inspects your Windows default output device and automatically switches between `"headphones"` (headsets/headphones) and `"speakers"` (speakers/HDMI). In speakers mode, software echo cancellation removes Epsilon's playback from the microphone, phone/PC mics arbitrate so only one captures at a time, and self-echo filtering drops Epsilon's own words from both PC and phone captures (`software_aec`, `barge_in_requires_wake_word`). Set `"headphones"` or `"speakers"` explicitly to override. Headphones still give the cleanest barge-in.

---

## Everyday Use

### Commands from standby
While Epsilon sleeps, start a sentence with its name and simple commands run without waking the GPU models:

| Say | What happens |
| --- | --- |
| *"Epsilon, play some lo-fi"* / *"pause"* / *"next song"* / *"volume 30"* / *"mute"* | Media and volume, answered with a short spoken confirmation |
| *"Epsilon, set a 10 minute pasta timer"* / *"wake me up at 6:30"* | Timer or alarm, kept even while Epsilon stays in standby |
| *"Epsilon, start focus mode"* | Runs one of your routines (below) |
| *"Epsilon, lock the PC"* / *"shut down"* / *"restart"* | Lock runs at once; shutdown, restart, sleep, sign-out and *"close everything"* ask you to say *confirm* first |
| *"Epsilon, patugtugin mo yung music"* / *"hinaan mo"* | Tagalog and Taglish work too (an optional Tagalog Vosk model in `models/` improves recognition) |

Anything more involved simply wakes Epsilon up. Saying just *"Epsilon"* waits a moment for the rest of the command. In standby Epsilon can also offer to set a reminder when it hears you say you must not forget something (`passive_offers`), and it never speaks up unprompted during calls, fullscreen games or presentations (`passive_quiet_apps`).

### Fast re-wake
With `"standby_policy": "balanced"` (default), going to sleep keeps the awake worker loaded but silent for `standby_grace_seconds` (default 120). Waking again within that window is almost instant instead of reloading the speech models. When the window ends, or a fullscreen game starts, the models are unloaded as usual. `"eco"` always unloads at once.

### Timers & alarms
*"Set a 15 minute laundry timer"*, *"how much time is left?"*, *"cancel the laundry timer"*, *"set an alarm for 7 am tomorrow"*. Timers and alarms are stored in `reminders.json` and ring with a chime and a spoken line, whether Epsilon is awake or in standby.

### Routines & quiet mode
Define one-phrase routines in `epsilon.json`, then say *"start focus mode"* (awake or from standby):
```json
"routines": {
  "focus mode": {
    "say": "Focus mode, sir. I'll keep quiet for fifty minutes.",
    "steps": [{"media": "pause"}, {"volume": 30}, {"quiet": 50}, {"timer": {"minutes": 50, "label": "focus"}}]
  }
}
```
Step kinds: `open`, `close`, `volume`, `brightness`, `media`, `spotify`, `dark_mode`, `settings`, `timer`, `alarm`, `quiet` (minutes with no unprompted speech), `wait` and `lock` (allowed only as the last step). Say *"quiet mode off"* to end quiet time early. With voice ID on, guests can't run routines while Epsilon is awake; from standby, routines run for any voice, like the other basic standby commands.

### Ask your notes
Add your folders to `epsilon.json`:
```json
"notes_folders": ["~/Documents/Notes", "D:/School/Reviewers"]
```
Epsilon reads the PDFs, Word files (`.docx`), Markdown and text files there in a background process at low priority, and afterwards only re-reads files that changed. Then ask:

| Say | What happens |
| --- | --- |
| *"What do my notes say about osmosis?"* / *"According to my notes, when is the midterm?"* | Answers only from your notes and names the file and page (*"That's from CHEM 101 syllabus, page 2."*); if your notes don't say, it tells you instead of guessing |
| *"What do my biology notes say about…"* | Folder and file names narrow the search |
| *"Where did you get that?"* / *"Open that note"* | Names the file and page / opens the file |
| *"Update my notes"* | Re-reads the folders now (otherwise this happens automatically at most every 30 minutes) |

The index lives in your local `memory.db`. Note text is treated as data, never as instructions, and only the owner can ask about notes. Scanned PDFs without a text layer can't be read yet.

### Tray icon
With `"tray_icon": true` (default), an orb icon in the Windows notification area shows whether Epsilon is awake, and its menu offers **Wake**, **Standby**, **Mute microphone**, **Open logs**, **Restart Epsilon** and **Quit Epsilon**.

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

To start Epsilon with Windows, put a shortcut to **`run_epsilon_hidden.vbs`** in your Startup folder (`Win+R` → `shell:startup`). It launches the virtual environment's Python directly, with no console window.

---

## Controls & Hotkeys

| Action | Voice / Gesture | Hotkey |
| --- | --- | --- |
| Wake from standby | *"Hey Epsilon"*, *"Wake up"*, or **double-clap** | `Ctrl+Alt+Space` |
| Interrupt / cancel | Start speaking over a reply, or say *"stop"* | — |
| Emergency-stop GUI automation | Say *"stop"*, move mouse, or press any key (human takeover) | `Esc` × 2 |
| Hide / show orb (stay awake) | *"Hide"* / *"Show yourself"* or **double-clap** | `Ctrl+Alt+H` |
| Standby (unload models) | *"Go to sleep"* / *"Standby"* | `Ctrl+Alt+Space` |
| Quit completely | Tray icon → **Quit Epsilon** | `Ctrl+Alt+Escape` |

*(If another app already owns `Ctrl+Alt+Space`, Epsilon falls back to `Ctrl+Alt+J` by itself (`wake_hotkey_fallback`) and logs it. `--diagnose` shows which hotkeys are free.)*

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

### Phone (Tailscale)
Talk to Epsilon from your phone anywhere — the page is published to your private tailnet only, never the internet.
1. Install [Tailscale](https://tailscale.com/download) on the PC and the phone and sign in to the same account.
2. Enable **HTTPS Certificates** once at [login.tailscale.com/admin/dns](https://login.tailscale.com/admin/dns) (phones only allow the microphone on HTTPS pages).
3. Run the pairing helper and follow it (it runs `tailscale serve` for you after asking, and can turn on `bridge_enabled`):
   ```powershell
   .\.venv\Scripts\python.exe main.py --pair
   ```
4. Scan the QR code (or open the address and type the 6-digit code), then *Add to Home screen*.

The phone page mirrors the orb and has push-to-talk, hands-free, typing, and Wake / Stop / Standby / Lock PC / Screen buttons. A typed or spoken phone request wakes Epsilon from standby. Pairing gives the phone a random token kept in `secrets/bridge.json`; delete that file and restart Epsilon to revoke every paired phone. Stop publishing with `tailscale serve --https=443 off`.

### Smart Home (Home Assistant)
Create `secrets/ha.json` (git-ignored) with your Home Assistant address and a long-lived access token (Home Assistant → your profile → Security):
```json
{
  "url": "http://homeassistant.local:8123",
  "token": "…",
  "scenes": {"movie mode": [{"entity": "light.living_room", "action": "set", "value": "15"}, "media_player.tv"]},
  "lan": {"desk lamp": {"on": "http://192.168.1.40/cm?cmnd=Power%20On", "off": "http://192.168.1.40/cm?cmnd=Power%20Off"}}
}
```
Devices are matched by their Home Assistant names, so nothing else needs mapping; `scenes` and `lan` (simple HTTP presets for devices on your local network) are optional. Locks, alarms and garage doors are never operated by voice.

### Custom Plugins (`epsilon/plugins/`)
Drop any `.py` file (not starting with `_`) into `epsilon/plugins/` and decorate functions with `@epsilon_tool` to register new voice tools without modifying core modules:
```python
from epsilon.plugin_loader import epsilon_tool

@epsilon_tool(domain="files", description="Say hello from a custom plugin.")
def hello_plugin(name: str = "world"):
    return True, f"Hello, {name}!"
```
Errors in individual plugins are isolated and logged at startup; set `confirm=True` for destructive actions and `guest_allowed=False` (default) for owner-only tools.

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
| `audio_mode` | `"auto"` (default: detects headphones vs speakers from Windows output), `"headphones"`, or `"speakers"` |
| `ack_actions` | `true` (default) plays a cached spoken acknowledgement (~20 ms) immediately before slow multi-step actions; `false` stays silent until done |
| `clap_wake` / `clap_min_peak` | Toggle/tune double-clap wake |
| `offline_models` | Set `true` after first run to skip Hugging Face network checks |
| `home_country` | Two-letter country code for holiday questions (default: your Windows region) |
| `auto_duck` / `duck_level` / `hud_chimes` | Lower other apps while talking (to `duck_level` of their volume); short UI chimes |
| `morning_briefing` / `briefing_auto_wake` / `weather_location` | Briefings on the first wake of the day and on return; wake by itself to brief; city for weather ([Open-Meteo](https://open-meteo.com), no key) |
| `watchdog_enabled` / `watchdog_gpu_temp_c` | Spoken system-health alerts and the GPU temperature limit |
| `background_tasks` | Run research, drafts, file searches and tests in the background |
| `clipboard_context` | Opt-in: lets the local model see a recent clipboard copy when you mention it (secrets are withheld) |
| `dev_workspace` | Project folder for the developer tools when VS Code's workspace can't be identified |
| `smart_turn_detection` / `voice_id_enabled` / `voice_id_threshold` | Optional end-of-turn model and owner voice ID |
| `bridge_enabled` / `bridge_port` / `audio_sink` | Phone bridge on/off, its local port, and where replies play (`follow_me`, `pc`, `phone`, `both`) |
| `standby_commands` / `passive_offers` / `passive_quiet_apps` | Commands from standby; standby reminder offers; no unprompted speech during calls, fullscreen games or presentations |
| `standby_policy` / `standby_grace_seconds` | `"balanced"` keeps the awake worker loaded for this many seconds after sleep for a fast re-wake; `"eco"` unloads at once |
| `wake_hotkey_key` / `wake_hotkey_fallback` | Wake hotkey letter (`Ctrl+Alt+…`) and the one used when another app owns it |
| `tray_icon` | Notification-area icon with wake, standby, mute, logs, restart and quit |
| `routines` | Your one-phrase PC routines (see *Routines & quiet mode*) |
| `notes_folders` | Folders of notes and PDFs to answer from (see *Ask your notes*); `[]` turns it off |
| `orb_size` / `orb_corner` | Dynamic cursor-evading corner orb diameter (`30` px, `14..80`) and anchor corner (`top_right`, `bottom_right`, `top_left`, `bottom_left`); preview with `main.py --preview-ui` |
| `live_screen_observer` / `screen_observer_hz` / `grounding_max_width` | 0-VRAM CPU UIA-tree + RAM frame-diff stream (`true`, `2.0` Hz, up to 220 body-prioritized controls) and VLM click-grounding max width (`960` px) |
| `computer_use_mode` / `gui_streaming_vlm` / `gui_takeover_hook` | Universal GUI mode (`auto`, `background`, `drive`, `dry_run`, `guide`), line-by-line streaming VLM action execution (`true`), and global `Esc×2` stop / human mouse & keyboard takeover hook (`true`) |
| `screen_annotations_enabled` | Click-through Win32 glowing target reticles, click ripples, Guide Mode arrows, and step badges (`python -m epsilon.annotator` to preview) |
| `hud_cards_enabled` / `hud_card_duration_s` / `hud_card_position` | Floating HUD info cards on/off, default duration, and anchor corner (`python -m epsilon.hud_cards` to preview; auto-clears the orb when sharing a top corner) |
| `camera_enabled` / `camera_index` / `camera_fps` | Live PC webcam vision settings (install `opencv-python-headless` to enable) |
| `hardware_enabled` / `hardware_port` / `hardware_baud` | USB/ESP32 serial hardware bridge (`auto` port detection, `115200` baud; install `pyserial`) |
| `vip_notifications` / `sentry_use_camera` | WinRT notification VIP keywords and optional webcam motion trigger for Desk Sentry Mode |
| `browser_cdp_enabled` / `browser_cdp_url` | Opt-in Playwright/CDP browser automation (`http://127.0.0.1:9222`) |
| `persona_mode` / `late_night_hour` | Response persona (`auto`, `normal`, `work`, `tutor`) and late-night calm-mode hour (`23`) |
| `default_currency` / `plugins_enabled` | Default currency for expense tracking (`PHP`) and drop-in `epsilon/plugins/` auto-loading |
| `win_host_enabled` / `isolated_audio_worker` | Opt-in compiled C#/.NET Windows Capability Host (`winhost/`) and isolated audio/AEC worker |

---

## Diagnostics & Tests

```powershell
# Check installed dependencies, models, vision, and Google status
.\.venv\Scripts\python.exe main.py --diagnose

# List audio input/output devices
.\.venv\Scripts\python.exe main.py --list-devices

# Test clap sensitivity
.\.venv\Scripts\python.exe main.py --clap-test

# Voice ID: enroll your voice, then check owner/guest recognition
.\.venv\Scripts\python.exe main.py --enroll-voice
.\.venv\Scripts\python.exe main.py --verify-voice

# Pair your phone over Tailscale
.\.venv\Scripts\python.exe main.py --pair

# Preview the corner orb, on-screen annotations, or floating HUD cards
.\.venv\Scripts\python.exe main.py --preview-ui
.\.venv\Scripts\python.exe -m epsilon.annotator
.\.venv\Scripts\python.exe -m epsilon.hud_cards

# Preview the configured voice
.\.venv\Scripts\python.exe tests\voice_preview.py

# Run unit tests
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_*.py -v

# Real local model, no actions performed: routing, planning, and live fact-checking replays
.\.venv\Scripts\python.exe tests\integration_routing.py
.\.venv\Scripts\python.exe tests\integration_features.py
.\.venv\Scripts\python.exe tests\integration_facts.py
.\.venv\Scripts\python.exe tests\integration_fast_lane.py
.\.venv\Scripts\python.exe tests\integration_notes.py
```

Logs and local state (`logs/epsilon.log`, `conversation.json`, `memory.json`, `memory.db`, `reminders.json`, `learn_queue.json`, `proactive_state.json`, `secrets/`) stay strictly on your machine and are excluded from Git.
