"""Phase 18: Offline PDF, Image, Video & Audio/SRT Media Toolkit.

Zero cloud uploads, zero API costs:
  - PDF merge & split via installed `pypdf`
  - Batch image format conversion (WebP/PNG/JPG/BMP) via installed `Pillow`
  - Video compression to target MB via local `ffmpeg` (h264_nvenc with libx264 fallback)
  - Audio/video transcription to `.srt` + `.txt` via local Faster-Whisper
"""
from pathlib import Path
import re
import shutil
import subprocess


def parse_page_ranges(spec, total_pages):
    """Parses 1-based page specs like '1-3, 5, 8-10' into sorted unique 0-based indices."""
    total = int(total_pages)
    if total <= 0:
        return []
    text = str(spec or "").strip().lower()
    if not text or text == "all":
        return list(range(total))
    indices = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            lo, hi = min(a, b), max(a, b)
            for p in range(max(1, lo), min(total, hi) + 1):
                indices.add(p - 1)
        elif part.isdigit():
            p = int(part)
            if 1 <= p <= total:
                indices.add(p - 1)
    return sorted(indices)


def merge_pdfs(paths, output_path):
    """Merges multiple PDF files into one PDF using `pypdf`."""
    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError:
        return False, "pypdf isn't installed in this environment."
    inputs = [Path(p) for p in (paths or ()) if Path(p).is_file()]
    if len(inputs) < 2:
        return False, "Provide at least two existing PDF files to merge."
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    total = 0
    for pdf in inputs:
        reader = PdfReader(str(pdf))
        for page in reader.pages:
            writer.add_page(page)
            total += 1
    with out.open("wb") as fh:
        writer.write(fh)
    return True, f"Merged {len(inputs)} PDFs ({total} pages) into {out.name}."


def split_pdf(input_path, pages, output_path):
    """Extracts selected 1-based page ranges (e.g. '1-3,5') from a PDF into a new PDF."""
    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError:
        return False, "pypdf isn't installed in this environment."
    src = Path(input_path)
    if not src.is_file():
        return False, f"I couldn't find {src}."
    reader = PdfReader(str(src))
    chosen = parse_page_ranges(pages, len(reader.pages))
    if not chosen:
        return False, f"No valid pages matched '{pages}' (file has {len(reader.pages)} pages)."
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    for idx in chosen:
        writer.add_page(reader.pages[idx])
    with out.open("wb") as fh:
        writer.write(fh)
    return True, f"Saved {len(chosen)} page{'s' if len(chosen) != 1 else ''} to {out.name}."


def convert_images(paths, target_format="png", output_dir=None, quality=90):
    """Converts one or more images (or all images in a folder) to target_format via Pillow."""
    try:
        from PIL import Image
    except ImportError:
        return False, "Pillow isn't installed in this environment."
    fmt = str(target_format or "png").strip().lower().lstrip(".")
    if fmt == "jpg":
        pil_fmt, ext = "JPEG", ".jpg"
    elif fmt in ("jpeg", "png", "webp", "bmp", "tiff"):
        pil_fmt, ext = fmt.upper(), "." + fmt
    else:
        return False, f"Unsupported target image format '{target_format}'."

    image_exts = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tiff"}
    files = []
    for raw in (paths if isinstance(paths, (list, tuple)) else [paths]):
        p = Path(raw)
        if p.is_dir():
            files.extend(sorted(c for c in p.iterdir() if c.is_file() and c.suffix.lower() in image_exts))
        elif p.is_file():
            files.append(p)
    if not files:
        return False, "I couldn't find any image files to convert."

    written = []
    for src in files:
        dest_dir = Path(output_dir) if output_dir else src.parent
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / (src.stem + ext)
        if dest.resolve() == src.resolve():
            dest = dest_dir / f"{src.stem}_converted{ext}"
        with Image.open(src) as img:
            out_img = img.convert("RGB") if pil_fmt == "JPEG" and img.mode not in ("RGB", "L") else img
            save_kw = {"quality": int(quality)} if pil_fmt in ("JPEG", "WEBP") else {}
            out_img.save(dest, format=pil_fmt, **save_kw)
        written.append(str(dest))
    return True, f"Converted {len(written)} image{'s' if len(written) != 1 else ''} to {fmt.upper()}."


def compress_video(input_path, target_mb=25, output_path=None, *, ffmpeg="ffmpeg", ffprobe="ffprobe",
                   which=shutil.which, runner=subprocess.run):
    """Compresses a video to approximately `target_mb` megabytes using local ffmpeg."""
    src = Path(input_path)
    if not src.is_file():
        return False, f"I couldn't find {src}."
    ff_exe = which(ffmpeg) if callable(which) else ffmpeg
    if not ff_exe:
        return False, "ffmpeg isn't installed or on PATH yet."
    fp_exe = which(ffprobe) if callable(which) else ffprobe
    duration = 60.0
    if fp_exe:
        try:
            probe = runner(
                [fp_exe, "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(src)],
                capture_output=True, text=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            duration = max(1.0, float((probe.stdout or "").strip() or 60.0))
        except Exception:
            duration = 60.0
    target_bits = max(1.0, float(target_mb)) * 8.0 * 1024.0 * 1024.0 * 0.92
    audio_bps = 128_000
    video_kbps = max(250, int((target_bits / duration - audio_bps) / 1000.0))
    out = Path(output_path) if output_path else src.with_name(f"{src.stem}_compressed.mp4")
    out.parent.mkdir(parents=True, exist_ok=True)

    from .recorder import has_nvenc
    use_nvenc = has_nvenc(ff_exe, runner=runner)
    vcodec = ["-c:v", "h264_nvenc", "-preset", "p4"] if use_nvenc else ["-c:v", "libx264", "-preset", "veryfast"]
    cmd = [
        ff_exe, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
        *vcodec, "-b:v", f"{video_kbps}k", "-maxrate", f"{int(video_kbps * 1.2)}k",
        "-bufsize", f"{video_kbps * 2}k", "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart", str(out),
    ]
    res = runner(cmd, capture_output=True, text=True, timeout=600,
                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if getattr(res, "returncode", 1) != 0:
        return False, f"Video compression failed: {(getattr(res, 'stderr', '') or '').strip()[:160]}"
    return True, f"Compressed {src.name} to {out.name} (~{round(float(target_mb))} MB target)."


def _srt_time(seconds):
    ms_total = max(0, int(round(float(seconds or 0.0) * 1000)))
    h, rem = divmod(ms_total, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def format_srt(segments):
    """Formats `[(start, end, text)]` or segment objects into standard SRT subtitle text."""
    blocks = []
    for idx, seg in enumerate(segments or (), 1):
        if isinstance(seg, dict):
            start, end, text = seg.get("start", 0.0), seg.get("end", 0.0), seg.get("text", "")
        elif isinstance(seg, (tuple, list)) and len(seg) >= 3:
            start, end, text = seg[0], seg[1], seg[2]
        else:
            start = getattr(seg, "start", 0.0)
            end = getattr(seg, "end", 0.0)
            text = getattr(seg, "text", "")
        clean = " ".join(str(text or "").split())
        if not clean:
            continue
        blocks.append(f"{idx}\n{_srt_time(start)} --> {_srt_time(end)}\n{clean}\n")
    return "\n".join(blocks)


def transcribe_audio_to_srt(audio_path, output_dir=None, *, transcriber=None, model_size="base"):
    """Transcribes an audio/video file locally into `.srt` subtitles + `.txt` transcript."""
    src = Path(audio_path)
    if not src.is_file():
        return False, f"I couldn't find {src}."
    if callable(transcriber):
        segments = list(transcriber(str(src)))
    else:
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            return False, "faster-whisper isn't available in this environment."
        model = WhisperModel(model_size, device="auto", compute_type="int8")
        raw_segs, _ = model.transcribe(str(src), vad_filter=True)
        segments = [{"start": s.start, "end": s.end, "text": s.text.strip()} for s in raw_segs]
    if not segments:
        return False, f"No speech was detected in {src.name}."
    dest_dir = Path(output_dir) if output_dir else src.parent
    dest_dir.mkdir(parents=True, exist_ok=True)
    srt_path = dest_dir / f"{src.stem}.srt"
    txt_path = dest_dir / f"{src.stem}.txt"
    srt_path.write_text(format_srt(segments), encoding="utf-8")
    plain = "\n".join(
        " ".join(str(s["text"] if isinstance(s, dict) else getattr(s, "text", s[2])).split())
        for s in segments
    )
    txt_path.write_text(plain + "\n", encoding="utf-8")
    return True, {"srt": str(srt_path), "txt": str(txt_path), "segments": len(segments)}
