"""Streaming Silero V6 detection using the model already bundled with Whisper.

No Torch or CTranslate2 import; the CPU session exists only while awake.
"""
import importlib.util
from pathlib import Path
import numpy as np


class SpeechDetector:
    def __init__(self):
        import onnxruntime as ort
        spec = importlib.util.find_spec("faster_whisper")
        path = Path(spec.origin).parent / "assets" / "silero_vad_v6.onnx"
        options = ort.SessionOptions()
        options.intra_op_num_threads = options.inter_op_num_threads = 1
        options.enable_cpu_mem_arena = False
        options.log_severity_level = 3
        self.session = ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
        self.h = np.zeros((1, 1, 128), np.float32)
        self.c = self.h.copy()
        self.context = np.zeros(64, np.float32)
        self.buffer = np.empty(0, np.float32)
        self.probability = 0.0

    def is_speech(self, frame, rate=16000):
        if rate != 16000:
            raise ValueError("Speech detector requires 16 kHz audio")
        samples = np.frombuffer(frame, dtype=np.int16).astype(np.float32) / 32768
        self.buffer = np.concatenate((self.buffer, samples))
        while len(self.buffer) >= 512:
            block, self.buffer = self.buffer[:512], self.buffer[512:]
            output, self.h, self.c = self.session.run(None, {
                "input": np.concatenate((self.context, block))[None, :], "h": self.h, "c": self.c})
            self.context = block[-64:].copy()
            self.probability = float(np.asarray(output).reshape(-1)[0])
        return self.probability >= 0.6
