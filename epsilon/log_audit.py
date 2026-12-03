"""Read-only log health report: python -m epsilon.log_audit [--watch].

Reports timings and identifiers, never conversation text or private window titles.
"""
import argparse
import ast
from collections import deque
import json
from pathlib import Path
import re
import time

from .core import ROOT


def audit(lines):
    report = {"sessions": 0, "errors": 0, "failed_tools": 0, "slow_synthesis": 0,
              "retained_fragments": 0, "unaccounted_segments": [], "max_synthesis_ms": 0,
              "max_response_latency_ms": 0}
    session, segments, accounted = 0, set(), set()
    for line in lines:
        if " INFO session=" in line:
            session += 1
            report["sessions"] += 1
        if re.search(r"\b(?:ERROR|CRITICAL)\b|\b(?:error|fatal) turn=", line):
            report["errors"] += 1
        segment = re.search(r"Speech segment candidate=(\d+)", line)
        if segment:
            segments.add((session, int(segment[1])))
        payload = re.search(r"\b(metric|tool_result) turn=\d+ (\{.*\})$", line.strip())
        if not payload:
            continue
        try:
            data = ast.literal_eval(payload[2])
        except (ValueError, SyntaxError):
            continue
        if not isinstance(data, dict):
            continue
        if payload[1] == "tool_result" and data.get("ok") is False:
            report["failed_tools"] += 1
        if "candidate" in data and "recognized" in data:
            accounted.add((session, data["candidate"]))
        if "retained_speech_fragment" in data:
            report["retained_fragments"] += 1
        for field, destination in (("tts_synthesis_ms", "max_synthesis_ms"),
                                   ("end_of_speech_to_first_audio_ms", "max_response_latency_ms")):
            value = data.get(field)
            if isinstance(value, (int, float)):
                report[destination] = max(report[destination], value)
        if isinstance(data.get("tts_synthesis_ms"), (int, float)) and data["tts_synthesis_ms"] > 10000:
            report["slow_synthesis"] += 1
    report["unaccounted_segments"] = [dict(session=s, candidate=c) for s, c in sorted(segments - accounted)]
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--path", type=Path, default=ROOT / "logs" / "epsilon.log")
    parser.add_argument("--watch", action="store_true")
    args = parser.parse_args()
    previous = None
    try:
        while True:
            with args.path.open(encoding="utf-8", errors="replace") as handle:
                report = audit(deque(handle, maxlen=2000))
            encoded = json.dumps(report, indent=2)
            if encoded != previous:
                print(encoded, flush=True)
                previous = encoded
            if not args.watch:
                break
            time.sleep(5)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
