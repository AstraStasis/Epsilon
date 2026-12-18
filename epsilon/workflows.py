"""Phase 18: Teach-by-Example Reusable Workflows.

Lets the user record or define named multi-step sequences with `{param}` placeholders
(e.g. "Watch me — remember this as my morning coding routine", "Run my thesis upload workflow")
stored locally in `workflows.json` (git-ignored). Secrets detected by `understanding.looks_secret`
are automatically redacted before persistence, and destructive steps remain confirmation-gated.
"""
from datetime import datetime
from pathlib import Path
import re
import threading
from .core import ROOT
from .storage import read_json, write_json
from .understanding import looks_secret

WORKFLOWS_FILE = ROOT / "workflows.json"

CONFIRM_TOOLS = frozenset({
    "delete_path", "send_email", "reply_email", "send_message", "close_window",
    "power_action", "relay_set", "organize_apply", "fill_form_submit",
})

_PARAM_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def _norm(name):
    return " ".join(str(name or "").strip().lower().split())


def _sanitize_value(val):
    if isinstance(val, str):
        return "[REDACTED]" if looks_secret(val) else val
    if isinstance(val, dict):
        return {str(k): _sanitize_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_sanitize_value(v) for v in val]
    return val


def _extract_params(steps):
    found = set()
    for step in steps or ():
        for text in _iter_strings(step):
            found.update(_PARAM_RE.findall(text))
    return sorted(found)


def _iter_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _iter_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _iter_strings(v)


def _substitute(obj, params):
    if isinstance(obj, str):
        def _repl(m):
            key = m.group(1)
            return str(params[key]) if key in params else m.group(0)
        return _PARAM_RE.sub(_repl, obj)
    if isinstance(obj, dict):
        return {k: _substitute(v, params) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_substitute(v, params) for v in obj]
    return obj


class WorkflowManager:
    """Stores, records, parameterizes, and renders reusable named workflows."""

    def __init__(self, path=WORKFLOWS_FILE):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._recording = False
        self._draft_name = ""
        self._draft_steps = []

    def _load(self):
        data = read_json(self.path, {})
        return data if isinstance(data, dict) else {}

    def _save_all(self, data):
        write_json(self.path, data)

    # ------------------------------------------------------------------ teach-by-example recording
    @property
    def recording(self):
        with self._lock:
            return self._recording

    def start_recording(self, name=""):
        with self._lock:
            self._recording = True
            self._draft_name = str(name or "").strip()
            self._draft_steps = []
        label = f" for '{self._draft_name}'" if self._draft_name else ""
        return True, f"Recording workflow steps{label}. Tell me when to save it."

    def record_step(self, tool, args=None, instruction=""):
        with self._lock:
            if not self._recording:
                return False
            step = {
                "tool": str(tool or "").strip(),
                "args": _sanitize_value(dict(args or {})),
                "instruction": _sanitize_value(str(instruction or "").strip()),
            }
            if step["tool"] or step["instruction"]:
                self._draft_steps.append(step)
            return True

    def stop_and_save(self, name=""):
        with self._lock:
            if not self._recording:
                return False, "I'm not recording a workflow right now."
            final_name = str(name or self._draft_name).strip()
            steps = list(self._draft_steps)
            self._recording = False
            self._draft_name = ""
            self._draft_steps = []
        if not final_name:
            return False, "What should I name this workflow?"
        if not steps:
            return False, "No steps were recorded, so I didn't save an empty workflow."
        return self.save(final_name, steps)

    # ------------------------------------------------------------------ CRUD + render
    def save(self, name, steps, description=""):
        key = _norm(name)
        if not key:
            return False, "Give the workflow a name first."
        clean_steps = []
        for s in steps or ():
            if isinstance(s, str) and s.strip():
                clean_steps.append({"tool": "", "args": {}, "instruction": _sanitize_value(s.strip())})
            elif isinstance(s, dict):
                clean_steps.append({
                    "tool": str(s.get("tool") or "").strip(),
                    "args": _sanitize_value(dict(s.get("args") or {})),
                    "instruction": _sanitize_value(str(s.get("instruction") or "").strip()),
                })
        if not clean_steps:
            return False, "A workflow needs at least one step."
        params = _extract_params(clean_steps)
        needs_confirm = any(s["tool"] in CONFIRM_TOOLS for s in clean_steps)
        entry = {
            "name": str(name).strip(),
            "description": _sanitize_value(str(description or "").strip()),
            "steps": clean_steps,
            "params": params,
            "requires_confirmation": needs_confirm,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        with self._lock:
            data = self._load()
            data[key] = entry
            self._save_all(data)
        return True, f"Saved workflow '{entry['name']}' with {len(clean_steps)} step{'s' if len(clean_steps) != 1 else ''}."

    def get(self, name):
        key = _norm(name)
        if not key:
            return None
        with self._lock:
            data = self._load()
            if key in data:
                return dict(data[key])
            # Partial match fallback
            for k, v in data.items():
                if key in k or k in key:
                    return dict(v)
        return None

    def list_all(self):
        with self._lock:
            data = self._load()
        return [
            {
                "name": v.get("name", k),
                "steps": len(v.get("steps", [])),
                "params": list(v.get("params", [])),
                "requires_confirmation": bool(v.get("requires_confirmation", False)),
            }
            for k, v in sorted(data.items())
            if isinstance(v, dict)
        ]

    def delete(self, name):
        key = _norm(name)
        if not key:
            return False, "Which workflow should I delete?"
        with self._lock:
            data = self._load()
            if key not in data:
                return False, f"I don't have a workflow named '{name}'."
            removed = data.pop(key)
            self._save_all(data)
        return True, f"Deleted workflow '{removed.get('name', name)}'."

    def render_steps(self, name, params=None):
        """Returns `(ok, payload_or_error)` with substituted steps + confirmation flag."""
        wf = self.get(name)
        if not wf:
            return False, f"I don't have a saved workflow named '{name}'."
        provided = {str(k): str(v) for k, v in (params or {}).items()}
        missing = [p for p in wf.get("params", []) if p not in provided]
        if missing:
            return False, f"Workflow '{wf['name']}' needs values for: {', '.join(missing)}."
        rendered = _substitute(wf.get("steps", []), provided)
        return True, {
            "name": wf["name"],
            "steps": rendered,
            "requires_confirmation": bool(wf.get("requires_confirmation", False)),
        }
