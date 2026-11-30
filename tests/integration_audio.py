"""Real model checks using generated speech, without recording the user's microphone."""
import json
import os
from pathlib import Path
import sys
import time

os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from epsilon.core import ROOT, Settings, Segmenter


def main():
    import numpy as np
    import torch
    import vosk
    from epsilon.vad import SpeechDetector
    from kokoro import KPipeline
    from epsilon.speech import Recognizer

    config = Settings.load()
    torch.set_num_threads(config.cpu_threads)
    pipeline = KPipeline(lang_code="a", repo_id="hexgrad/Kokoro-82M", device=config.tts_device)
    recognizer = Recognizer(config)
    vosk.SetLogLevel(-1)
    wake_model = vosk.Model(str(ROOT / config.wake_model))
    result = {}
    for phrase in ("Hey Epsilon", "Hey Jarvis", "Set a reminder to drink water in five minutes.",
                   "Actually, make that ten minutes.", "Go to sleep."):
        generated = np.concatenate([audio.detach().cpu().numpy() for _, _, audio in pipeline(phrase, voice=config.voice)])
        resampled = np.interp(np.arange(0, len(generated), 1.5), np.arange(len(generated)), generated)
        pcm = (np.clip(resampled, -1, 1)*32767).astype(np.int16).tobytes()
        padded = b"\0"*9600 + pcm + b"\0"*32000
        wake = vosk.KaldiRecognizer(wake_model, 16000, json.dumps(list(config.wake_phrases)+["[unk]"]))
        vad = SpeechDetector()
        segment = Segmenter(config)
        detected = []
        wake_text = []
        onsets = 0
        for i in range(0, len(padded)-959, 960):
            block = padded[i:i+960]
            if wake.AcceptWaveform(block):
                wake_text.append(json.loads(wake.Result()).get("text", ""))
            onset, clip = segment.feed(block, vad.is_speech(block, 16000))
            onsets += int(onset)
            if clip:
                started = time.monotonic()
                detected.append({"text": recognizer.transcribe(clip),
                                 "ms": round((time.monotonic()-started)*1000)})
        wake_text.append(json.loads(wake.FinalResult()).get("text", ""))
        result[phrase] = {"wake": wake_text, "recognized": detected, "onsets": onsets}
        assert detected, (phrase, "VAD failed to segment speech")
        if phrase.startswith("Hey"):
            assert phrase.lower() in wake_text, (phrase, wake_text)
        else:
            assert any(entry["text"] for entry in detected)
    (ROOT / "logs/audio-results.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
