# Epsilon — local, interruptible voice assistant

Epsilon keeps the original orb, animations, colors, and desktop overlay. Its backend now runs as a lightweight wake supervisor plus a disposable awake worker, sized for this Ryzen 5 5600 / RTX 3050 8 GB / 24 GB RAM PC.

## Start and control

Waking Epsilon starts ordinary conversation. In classic standby, a second decoder
uses the already-loaded CPU wake model to listen for context. At most once every
90 seconds a sufficiently clear utterance can trigger a local assessment. A
one-off worker can speak one suggestion and exit, without entering conversation
or running desktop tools. Explicit wake takes priority. Set `standby_suggestions`
to false to return to wake-word-only standby.

Ordinary launch starts in lightweight standby. Say “Hey Jarvis, open Spotify” as one
utterance; the classic backend buffers speech during the cold wake. To launch awake
once, use `main.py --awake`. Short JARVIS acknowledgements play from disk before
task planning finishes. For timing diagnostics without conversation text, use
`main.py --support-trace`. If Ctrl+Alt+Space conflicts with another application,
set `wake_hotkey_key` to a letter or digit in epsilon.json (for example J for Ctrl+Alt+J).

- Double-click **run_epsilon.vbs** for a console-free launch, or **run_epsilon.bat** for a diagnostic console.
- Wake it by saying **Epsilon**, **Hey Epsilon**, **Wake up**, **Wake up Epsilon** or **Hey Jarvis**, or by **clapping twice** (about half a second apart).
- Wait for the ready cue after a cold wake. A confirmed wake phrase followed by a command is buffered during loading.
- While awake, speak normally without repeating the wake word. Speak over a reply to interrupt it; say **stop** to cancel.
- Say **hide** to hide the orb while Epsilon stays fully awake and listening. Say **show yourself** or **wake up**, clap twice, or press **Ctrl+Alt+H** to bring it back.
- Say **go to sleep** or **standby** to release the heavy models (standby is different from hide).
- **Ctrl+Alt+Space** toggles wake/standby. **Ctrl+Alt+H** hides/shows the orb. **Ctrl+Alt+Escape** exits, even when the orb is hidden.
- After `idle_seconds` of inactivity (600 in this epsilon.json), Epsilon returns to standby.

## November 30, 2026 upgrade

### Faster replies
- Plain conversation no longer waits for the action planner. A tiny yes/no check (about 0.15 s) decides whether a request needs the computer; clear commands skip even that.
- Instant answers with no model call: time, date, pause/resume/skip, volume up/down/mute/"volume 40", hide/show, group-mode switches.
- Short fixed phrases ("Right away, sir.", "Let me take a look, sir.", the start-up line) are synthesised once and cached in `models/voices/cache`, so they play immediately.
- Slower actions are acknowledged right away ("On it, sir.") while the planner works.
- The planner's reasoning text is length-capped, argument-free tools (time, battery...) skip a planning call, and a succeeded step no longer needs an extra "done?" call.
- The language model stays loaded while awake (`ollama_keep_alive`, default 30m) instead of unloading after 5 minutes; standby still unloads it.

### Reading between the lines
- Epsilon now sees the time of day, the foreground window and what it last saw on your screen when interpreting you, and is told to respond to the need behind the words.
- Indirect requests become actions: "I can barely hear this" raises the volume, "my eyes hurt from this glare" lowers brightness, "did anyone get back to me" checks email, "what does this error mean" looks at your screen, "what have I got tomorrow" reads your calendar.
- Feelings and small talk get a warm, brief reply instead of a refusal, and chat replies never claim to have done something they didn't.

### More reliable computer use
- Saving works for any text or code file (`.cpp`, `.py`, `.js`, `.html`, `.md`...), not just `.txt`/`.docx`. It saves what is actually in the editor Epsilon wrote to (or the Notepad/Word window in front), strips markdown code fences from code, and still never overwrites; if the name exists it asks for another.
- New **run_file**: "save it as hello.cpp and run it" compiles with g++ (MinGW is installed) and runs it in a new console; also `.py`, `.js`, `.java`, `.bat`, `.ps1`, `.html`. Compile errors are read back to you.
- Fixed: the planner passing process names like `Notepad.exe` made Epsilon fail to find the window (the "couldn't find an editable document" error in the log).
- The planner sees a ready-made date table (today, tomorrow, each weekday), so "Friday at 3pm" lands on the right day.
- The planner can't add side effects you didn't ask for: a planned save, run, delete or close is dropped unless your words ask for it.
- Malformed planner output is retried once with more room instead of failing the request.

### Computer vision
- Say **look at my screen**, **what's on my screen**, **what do you see**, **take a look at this**, or **look at this window**. Epsilon screenshots the monitor (or active window), asks the local vision model `qwen3-vl:4b-instruct`, and speaks the answer as it streams. Follow-up questions can use what it saw.
- `click_on_screen` lets the planner click something it can only see (apps without accessibility controls). Before clicking, the point is cross-checked against Windows accessibility data; if it can't be verified, Epsilon moves the mouse there and asks you to say **confirm**.
- Speed on this PC: about 7 s for the first look (model load), about 1-3 s afterwards. Screenshots never leave the PC.

### Group mode and Discord/call listening
- **"Group mode on"** / **"I'm with friends"**: Epsilon keeps a transcript of what everyone says near the mic but only answers when someone says **Epsilon** or **Jarvis**, or when you follow up within 6 seconds of its reply (`group_followup_seconds`). Other people talking over a reply no longer cancel it. **"Group mode off"** / **"it's just me"** returns to normal.
- **"Join the call"** / **"listen to the Discord call"** also transcribes what your PC plays (Discord, Zoom, any call) through Windows loopback. Friends on the call can ask Epsilon things by name. **"Leave the call"** stops it.
- Safety: requests from people on the call are conversation-only. They cannot trigger computer actions, and Epsilon won't reveal your memories, email or calendar to them. Epsilon ignores the loopback while it is speaking so it doesn't hear itself.
- Friends hear Epsilon only through your microphone/speakers. To put its voice directly into Discord you'd need a virtual audio cable; that isn't set up.
- **Let people know Epsilon is listening** before turning on call mode. Transcripts stay on this PC (logs/epsilon.log).

### Google Calendar, Gmail, Tasks
- Calendar: list events ("what's on tomorrow"), add events, move or delete events.
- Gmail: unread/inbox or any Gmail search, read an email ("read the second one"), draft, send, reply, archive. Contact names are looked up in your Google Contacts.
- Tasks: list, add (with due date), complete.
- **Sending, replying, moving and deleting always ask first.** Epsilon reads back the recipient and message, then waits for **confirm** (or "yes, send it"); "no" cancels. Other requests run directly.
- One-time setup (you need your own free Google Cloud OAuth client; see the steps at the top of `setup_google.py`):
  1. Create a Google Cloud project, enable the Calendar, Gmail, Tasks and People APIs, and create an OAuth client of type *Desktop app*.
  2. Save its JSON as `secrets/google_client.json`.
  3. Run `.venv\Scripts\python.exe setup_google.py` and allow access in the browser.
  4. Check with `.venv\Scripts\python.exe setup_google.py --check`; sign out with `--sign-out`.
- The token is stored only in `secrets/google_token.json` (git-ignored). Email content is treated as data, never as instructions.

### Tuning and checks
- `.venv\Scripts\python.exe main.py --clap-test` shows how loud your claps register. Lower `clap_min_peak` if claps are missed; raise it (or set `clap_wake` to false) if noises wake Epsilon.
- `.venv\Scripts\python.exe main.py --diagnose` now also reports the vision model and Google connection.
- `.venv\Scripts\python.exe tests\integration_features.py` runs 10 realistic requests (the C++ save-and-run case, implicit requests, calendar, email, screen) through the real model with simulated execution.
- The code before this upgrade is in `backups/before-upgrade-2026-11-30/`.

New settings (all optional): `vision_model`, `vision_max_width`, `ollama_url`, `ollama_keep_alive`, `clap_wake`, `clap_min_peak`, `assistant_names`, `group_followup_seconds`, `call_audio_device`, `ack_actions`.

## Earlier overhaul

- A continuous microphone worker feeds streaming Silero neural voice detection independently of recognition, model generation, speech synthesis, and desktop actions.
- Speech onset pauses playback immediately. Recognized speech commits cancellation; empty/noise recognition resumes the existing reply. Cancellation covers the HTTP request (including waiting for its first token), speech synthesis, queued audio, and playback. Stale work cannot reset cancellation or resume speaking.
- Qwen3 4B Instruct 2507 Q4_K_M is the default local language model. The previous Llama model remains installed and can be selected in epsilon.json.
- Faster-Whisper small handles recognition on CUDA; Kokoro af_heart runs on CUDA and streams complete phrases for natural prosody. CPU fallback is available for model initialization failures.
- Completed spoken phrases are tracked separately from generated text. Interrupted replies are explicitly marked in conversation context instead of assuming the entire answer was heard.
- Simple desktop commands speak the actual tool result without an extra LLM call. Existing app, media, window, typing, search, memory, and UI controls are retained.
- Reminder delays support seconds, minutes, and hours. Try **list reminders**, **cancel reminder 1**, or immediately follow a reminder request with **actually, make that ten minutes**.
- Try **what do you remember about me** or **clear conversation**. Conversation history survives sleep and restart; saved user facts are separate.
- Screen element IDs expire after fifteen seconds. App closing stays graceful rather than silently escalating to terminating processes. Emptying the recycle bin requires the explicit phrase **confirm empty recycle bin** within thirty seconds.

## Standby behavior

The full conversation worker exits on standby. Between suggestions the CPU recognizers, audio capture, hotkeys and orb remain active. A suggestion assessment can temporarily load the local language model, requesting immediate unload on completion. Voice synthesis loads only for a spoken suggestion.

Standby suggestions use recent microphone transcripts held in memory. The suggestion worker has no desktop tools. Due reminders are delivered on the next full wake.

Fully unloading models means cold wake takes several seconds. Tests on this PC observed approximately 18 seconds on an early run; subsequent measurements are saved in logs/smoke-results.json. The actual UI plus wake process tree measured about 196 MB RAM in standby. These are measurements, not guaranteed limits.

## Audio expectations

**Use headphones for reliable interruption.** The default audio_mode is headphones. Speaker mode applies a stricter threshold but is best-effort; this version does not implement acoustic echo cancellation. Loudspeaker audio or other people speaking can interrupt a reply. Device tuning with your actual microphone and voice is still needed to assess real-room behavior.

This is a continuous conversation system built from local recognition, an LLM, and TTS. It is not a native GPT-Live-style speech-to-speech model. It supports speaking over replies, but currently treats recognized speech as an interruption rather than distinguishing every backchannel such as “uh-huh.” English recognition and voice are configured by default.

An interrupted desktop action already performed cannot be undone automatically. Subsequent guarded actions and speech are cancelled; standby terminates a stuck awake worker.

## Configuration

Edit **epsilon.json**, then restart Epsilon:

| Setting | Purpose |
| --- | --- |
| model | Installed Ollama model tag |
| voice / voice_speed | Kokoro voice and speaking rate |
| tts_device / whisper_device | cuda or cpu |
| input_device / output_device | null uses Windows defaults; a device index or unique name can select another device |
| idle_seconds | Inactivity timeout; 0 disables automatic standby |
| speech_start_ms | Sustained neural speech detection required to pause playback; default 150 ms |
| silence_ms | Silence needed to finish a request; default 600 ms |
| min_rms | Microphone noise threshold; reduce for a quiet mic, increase for noise |
| max_utterance_seconds | Maximum request length, default 45 seconds |
| audio_mode | headphones or speakers |
| wake_phrases | Phrases recognized by the small English wake model |
| offline_models | Defaults to true: use cached speech models without Hub network checks |

When changing voice/model to one not cached, set offline_models to false for its first awake load, then restore true. A new Ollama model must be installed with ollama pull first.

## Diagnostics and validation

Run from this directory:

```powershell
.\.venv\Scripts\python.exe main.py --diagnose
.\.venv\Scripts\python.exe main.py --list-devices
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_*.py -v
```

Logs rotate in logs/epsilon.log and include local transcripts, tool results, timings, and errors. conversation.json stores recent conversation text; memory.json stores explicitly remembered facts; reminders.json stores reminders. These files remain on this PC.

Real-model checks (close any running Epsilon instance first):

```powershell
# Plays test speech, checks cancellation and model unloading; does not record your mic.
.\.venv\Scripts\python.exe tests\smoke_runtime.py
# Generated speech -> wake recognizer / VAD / Whisper; no user mic recording.
.\.venv\Scripts\python.exe tests\integration_audio.py
```

Tests cover cancellation races, queue backpressure, wake-command buffering, reminder persistence/corrections, command routing, and unchanged UI function source. The smoke test checks repeat wake, automatic standby, actual audio output, and Ollama unloading. Generated-audio tests are not a substitute for testing your microphone, accent, speakers, and room.

The original main.py and README are preserved in backups/. The old full backend is not used by the new launcher.

## Components and installation

Existing dependencies remain in requirements.txt. The overhaul installed Vosk and webrtcvad-wheels into the existing .venv, downloaded the small English Vosk model into models/, and installed the approximately 2.5 GB Qwen model in Ollama. No paid API key is needed.

For restoring the added wake dependencies/model on this workspace:

```powershell
.\.venv\Scripts\python.exe setup_epsilon.py
ollama pull qwen3:4b-instruct-2507-q4_K_M
```

References: [Qwen model](https://ollama.com/library/qwen3:4b-instruct-2507-q4_K_M), [Vosk models](https://alphacephei.com/vosk/models), [WebRTC VAD](https://github.com/wiseman/py-webrtcvad), [Ollama model unload API](https://docs.ollama.com/api/generate).

## Microphone reliability fix (November 6, 2026)

The rear-panel MME microphone is now selected explicitly. Active speech detection uses the bundled Silero V6 model instead of WebRTC noise-sensitive triggering. Empty recognition preserves the current reply. Wake detection requires a completed phrase with confident word recognition. Starting main.py through another installed Python redirects into this workspace's .venv.

## Contextual computer use

### PersonaPlex female-voice trial (November 8, 2026)

`run_personaplex.vbs` launches the unchanged Epsilon UI with the experimental
PersonaPlex backend. The default launcher remains on the existing `classic`
backend until real-model testing succeeds. Close an existing Epsilon instance
before selecting another backend. Wake with the usual hotkey/wake phrase, wait
for loading to finish, then speak. Use headphones. Ctrl+Alt+Space or saying
“standby” stops the voice worker and releases its models. Saying “stop” also
ends this experimental session rather than retaining a speaking model in memory.

The selected voice is **NATF2.pt**, an upstream natural female preset. Other
natural female choices are NATF0.pt, NATF1.pt and NATF3.pt. This is native
continuous speech-to-speech inference, not PersonaPlex used as a TTS replacement:
incoming audio continues during outgoing audio, and the model handles turn-taking.
Qwen, Whisper and Kokoro are not loaded in this mode. The wake listener remains
lightweight in standby. The local Vosk control recognizer only detects stop/sleep;
it does not transcribe the conversation for the model.

**Capability boundary:** PersonaPlex mode is currently conversation-only. The
upstream model has no Epsilon tool-call protocol. Computer actions, reminders,
stored conversational memory and typed requests remain in classic mode. Native
PersonaPlex response text is never interpreted as an executable tool command.
The persona explicitly discloses this limitation. Conversation context resets
when the worker unloads; the upstream streaming window also has finite memory.

Setup (PowerShell, in this project):

1. Accept model access at https://huggingface.co/nvidia/personaplex-7b-v1.
2. Sign in locally; never paste the access token into chat:

```powershell
.\.venv\Scripts\hf.exe auth login
.\.venv\Scripts\python.exe setup_personaplex.py --download
.\.venv\Scripts\python.exe main.py --personaplex-check
```

The downloader fetches the checkpoint, Mimi codec, tokenizer and voice presets
into `models/personaplex`. No weights download automatically on wake. To test:

```powershell
.\.venv\Scripts\python.exe main.py --backend personaplex
```

After successful live testing, `setup_personaplex.py --enable` selects it in
epsilon.json. `main.py --backend classic` overrides the selection for one run.
The existing single-instance check prevents competing microphone owners.

On the RTX 3050 8GB profile, CPU offload is enabled with a 5 GiB model GPU budget
and a conservative 16 GiB free-system-RAM gate. Codec/state allocations require
additional GPU headroom. Disk offloading is refused. These are safety budgets,
not proof that inference will run at conversational speed. The input queue and
playback queue are bounded; sustained slower-than-real-time inference ends the
session instead of accumulating delayed speech. Do not lower the memory gate to
force the model into an already memory-constrained desktop.

Dependencies are separate from the classic requirements. Restore with:

```powershell
uv pip install --python .venv/Scripts/python.exe -r requirements-personaplex.txt
uv pip install --python .venv/Scripts/python.exe --no-deps -e vendor/personaplex/moshi
```

Pinned source and compatibility notes: `vendor/PERSONAPLEX_VERSION.md`.
Automated routing/buffering/resource tests do not establish voice quality,
checkpoint compatibility, or real-time performance on this GPU.

General desktop requests now go through `epsilon/agent.py`, using the local Qwen model to interpret the whole utterance with recent conversation, task context, and foreground window information. The legacy regex router is no longer the main computer-use dispatcher. A small set of relevant tools is selected per task; actions execute one at a time, with results fed back before choosing the next step. Failed actions stop the task, duplicate effects are blocked, and interruption cancels further work.

Examples:

- Discuss a subject, then say “open a new tab in this browser and search this topic.”
- “Search cats inside this new tab” uses the existing tab; “now dogs” can continue the search task.
- “Put that in a document” can reuse the previous generated answer without generating different content.
- When the topic is missing, Epsilon asks for it and keeps the unfinished request for the reply.

Browser adapters bind to the selected browser window rather than the default browser, check the address after navigation, and stop if focus moves to a different app. Generic interface actions use observed Windows accessibility control IDs. Documents are checked before/after writing; new `.txt` and `.docx` artifact saves verify file content and refuse overwrites. File operations require exact, unambiguous paths. Destructive-tool confirmation requires a standalone affirmative response, rather than accepting any sentence beginning with “yes.”

`task_context.json` stores the recent topic, pending clarification, generated document text, and task results locally. “Clear conversation” clears this context too. The UI and wake/standby architecture are unchanged: planning and accessibility work run only in the awake worker. No extra language or vision model is loaded.

Validation:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_*.py -q
# Uses the real local model and production tool definitions, with simulated desktop execution:
.\.venv\Scripts\python.exe tests\integration_agent.py
# Actual speech, interruption, wake and standby checks; no mic recording:
.\.venv\Scripts\python.exe tests\smoke_runtime.py
```

Limits: this is a local, bounded desktop agent, not universal visual control. Apps that do not expose usable accessibility controls may require manual help. Page reading is limited to accessible text. Address verification confirms the browser destination, not that all page content finished loading. The 4B model can still misinterpret requests; testing a few examples does not establish reliability across every app or wording. Complex tasks are limited to six actions and a 90-second planning deadline (individual calls have their own timeouts).
