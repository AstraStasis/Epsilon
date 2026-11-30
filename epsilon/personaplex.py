"""Native continuous PersonaPlex inference, confined to the disposable awake process.

This module deliberately imports no Torch/Moshi/audio libraries at module load.
The upstream model has no tool-call protocol: this backend is conversation-only.
"""
from pathlib import Path
import importlib.util
import queue
import time
from .core import ROOT, current, put_latest

REPO = "nvidia/personaplex-7b-v1"
FILES = ("model.safetensors", "tokenizer-e351c8d8-checkpoint125.safetensors", "tokenizer_spm_32k_3.model")


def model_directory(config):
    path = Path(config.personaplex_model_dir).expanduser()
    return path if path.is_absolute() else ROOT / path


def preflight(config):
    folder = model_directory(config)
    missing = [name for name in FILES if not (folder / name).is_file()]
    if not (folder / "voices" / config.personaplex_voice).is_file():
        missing.append("voices/" + config.personaplex_voice)
    if missing:
        return "Missing PersonaPlex assets. Run .venv\\Scripts\\python.exe setup_personaplex.py --download after Hugging Face login. Missing: " + ", ".join(missing)
    missing = [name for name in ("moshi", "sentencepiece", "accelerate", "sphn") if importlib.util.find_spec(name) is None]
    if missing:
        return "Install requirements-personaplex.txt first. Missing: " + ", ".join(missing)
    import psutil
    available = psutil.virtual_memory().available / 2**30
    if config.personaplex_cpu_offload and available < config.personaplex_min_free_ram_gb:
        return (f"PersonaPlex needs at least {config.personaplex_min_free_ram_gb:g} GB free RAM for this offload configuration; "
                f"only {available:.1f} GB is available. Close memory-heavy apps first. No weights were loaded.")
    return None


class PCMBuffer:
    """Thread-safe bounded playback; never retain seconds of stale generated speech."""
    def __init__(self, max_samples=14400):
        import threading
        self.lock = threading.Lock()
        self.parts = []
        self.samples = 0
        self.max_samples = max_samples

    def append(self, pcm):
        with self.lock:
            if self.samples + len(pcm) > self.max_samples:
                raise RuntimeError("PersonaPlex output fell behind playback; stopping this session")
            self.parts.append(pcm.copy())
            self.samples += len(pcm)

    def read(self, count):
        import numpy as np
        result = np.zeros(count, dtype=np.float32)
        with self.lock:
            offset = 0
            while self.parts and offset < count:
                part = self.parts[0]
                take = min(count-offset, len(part))
                result[offset:offset+take] = part[:take]
                offset += take
                self.samples -= take
                if take == len(part):
                    self.parts.pop(0)
                else:
                    self.parts[0] = part[take:]
        return result


def load_engine(config):
    import os
    os.environ["NO_TORCH_COMPILE"] = "1"  # No Triton compiler/process pool on Windows.
    import torch
    import sentencepiece
    from moshi.models import loaders, LMGen
    from moshi.utils import compile as compile_utils
    folder = model_directory(config)
    if not torch.cuda.is_available():
        raise RuntimeError("The local PersonaPlex configuration requires a CUDA GPU")
    torch.set_num_threads(config.cpu_threads)
    device = torch.device("cuda")
    # CPU-offloaded layers cannot safely be captured in a CUDA graph. Apply only
    # inside this disposable worker; leave the installed upstream source untouched.
    if config.personaplex_cpu_offload:
        original = compile_utils.CUDAGraphed.__init__
        def without_graphs(self, *args, **kwargs):
            kwargs["disable"] = True
            original(self, *args, **kwargs)
        compile_utils.CUDAGraphed.__init__ = without_graphs
    mimi = loaders.get_mimi(str(folder / FILES[1]), device)
    other_mimi = loaders.get_mimi(str(folder / FILES[1]), device)
    if config.personaplex_cpu_offload:
        from accelerate import infer_auto_device_map, dispatch_model
        import psutil
        cpu_budget = max(0, psutil.virtual_memory().available - 2 * 1024**3)
        # Upstream's offload loader initializes a full CPU model before loading
        # another state dict. Its ordinary meta/assign path avoids that duplicate.
        lm = loaders.get_moshi_lm(str(folder / FILES[0]), device="cpu")
        gpu_budget = min(int(config.personaplex_gpu_gb * 2**30), torch.cuda.mem_get_info()[0] - 1024**3)
        if gpu_budget <= 0:
            raise RuntimeError("Insufficient free GPU memory for PersonaPlex")
        mapping = infer_auto_device_map(lm, max_memory={0: gpu_budget, "cpu": cpu_budget},
                                       no_split_module_classes=["StreamingTransformerLayer"], dtype=torch.bfloat16)
        if "disk" in mapping.values():
            raise RuntimeError("PersonaPlex would require disk offloading; refusing to page the model during live conversation")
        lm = dispatch_model(lm, device_map=mapping)
    else:
        if torch.cuda.mem_get_info()[0] < 18 * 1024**3:
            raise RuntimeError("Full GPU PersonaPlex requires more free VRAM; enable CPU offloading")
        lm = loaders.get_moshi_lm(str(folder / FILES[0]), device=device)
    lm.eval()
    tokenizer = sentencepiece.SentencePieceProcessor(str(folder / FILES[2]))
    generator = LMGen(lm, device=device, sample_rate=mimi.sample_rate, frame_rate=mimi.frame_rate,
                      audio_silence_frame_cnt=int(0.5*mimi.frame_rate), prefill_system_prompt=True,
                      pin_system_prompt=True, max_pinned_frames=512, prefill_chunk_size=64)
    mimi.streaming_forever(1)
    other_mimi.streaming_forever(1)
    generator.streaming_forever(1)
    generator.load_voice_prompt_embeddings(str(folder / "voices" / config.personaplex_voice))
    generator.text_prompt_tokens = tokenizer.encode(f"<system> {config.personaplex_prompt} <system>")
    generator.step_system_prompts(mimi)
    mimi.reset_streaming()
    other_mimi.reset_streaming()
    return mimi, other_mimi, generator, tokenizer


def run_personaplex(config, commands, events, epoch):
    def emit(kind, value):
        put_latest(events, (kind, current(epoch), value))
    stream = None
    try:
        problem = preflight(config)
        if problem:
            raise RuntimeError(problem)
        import numpy as np
        import torch
        import sounddevice as sd
        from scipy.signal import resample_poly
        playback = PCMBuffer()
        with torch.inference_mode():
            mimi, other_mimi, generator, tokenizer = load_engine(config)
            if int(mimi.sample_rate) != 24000 or int(mimi.sample_rate/mimi.frame_rate) != 1920:
                raise RuntimeError("Unexpected PersonaPlex audio format; expected 24 kHz / 80 ms frames")
            audio_level = [0.0]
            def callback(outdata, frames, timing, status):
                pcm = playback.read(frames)
                outdata[:, 0] = pcm
                audio_level[0] = float(np.sqrt(np.mean(pcm*pcm)))
            stream = sd.OutputStream(samplerate=24000, channels=1, dtype="float32",
                                     blocksize=480, device=config.output_device, callback=callback)
            stream.start()
            emit("backend", {"name": "personaplex", "voice": config.personaplex_voice, "tools": False})
            emit("ready", True)
            pending = bytearray()
            timings = []
            was_speaking = False
            while True:
                speaking = audio_level[0] > 0.003
                if speaking != was_speaking:
                    emit("speaking", speaking)
                    was_speaking = speaking
                emit("volume", min(1.0, audio_level[0]*8))
                try:
                    kind, turn, payload = commands.get(timeout=0.05)
                except queue.Empty:
                    continue
                if kind == "shutdown":
                    break
                if kind != "pcm":
                    emit("error", "PersonaPlex accepts live microphone audio. Use classic mode for typed requests and computer tools.")
                    continue
                pending.extend(payload)
                while len(pending) >= 2560:  # 1280 samples @16k -> 1920 @24k.
                    started = time.monotonic()
                    pcm = np.frombuffer(bytes(pending[:2560]), dtype=np.int16).astype(np.float32)/32768
                    del pending[:2560]
                    pcm = resample_poly(pcm, 3, 2).astype(np.float32)
                    chunk = torch.from_numpy(pcm).to("cuda")[None, None]
                    codes = mimi.encode(chunk)
                    other_mimi.encode(chunk)
                    for index in range(codes.shape[-1]):
                        tokens = generator.step(codes[:, :, index:index+1])
                        if tokens is None:
                            continue
                        output = mimi.decode(tokens[:, 1:9])
                        other_mimi.decode(tokens[:, 1:9])
                        playback.append(output.detach().cpu().numpy()[0, 0])
                        token = tokens[0, 0, 0].item()
                        if token not in (0, 3):
                            emit("assistant_text", tokenizer.id_to_piece(token).replace("\u2581", " "))
                    timings.append(time.monotonic()-started)
                    if len(timings) >= 25:
                        ratio = sum(timings) / (len(timings)*0.08)
                        emit("metric", {"personaplex_realtime_factor": round(ratio, 3)})
                        if ratio > 1.25:
                            raise RuntimeError(f"PersonaPlex is {ratio:.1f}x slower than real time on this configuration; session stopped to avoid growing audio delay")
                        timings.clear()
    except Exception as exc:
        emit("fatal", f"PersonaPlex: {exc}")
    finally:
        if stream is not None:
            stream.abort()
            stream.close()
        emit("speaking", False)
