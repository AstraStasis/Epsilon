"""Phase 18: Drop-In Plugin / Tool Extension System (`epsilon/plugins/`).

Lets users extend Epsilon with zero changes to core modules: drop any `.py` file into
`epsilon/plugins/` and decorate functions with `@epsilon_tool(...)`:

    from epsilon.plugin_loader import epsilon_tool

    @epsilon_tool(domain="files", description="Count lines in a text file.")
    def count_lines(path: str):
        ...

Load failures in any single plugin are caught and logged cleanly without breaking startup.
"""
import importlib.util
import inspect
import logging
from pathlib import Path
import re

log = logging.getLogger("epsilon")
DEFAULT_PLUGINS_DIR = Path(__file__).resolve().parent / "plugins"
_VALID_NAME = re.compile(r"^[a-z][a-z0-9_]{1,48}$")


def epsilon_tool(*, name="", domain="files", description="", confirm=False, guest_allowed=False):
    """Decorator marking a function inside `epsilon/plugins/*.py` as an Epsilon tool."""
    def decorator(fn):
        tool_name = str(name or getattr(fn, "__name__", "")).strip().lower()
        fn._epsilon_tool_meta = {
            "name": tool_name,
            "domain": str(domain or "files").strip().lower(),
            "description": str(description or (inspect.getdoc(fn) or "")).strip().splitlines()[0]
            if (description or inspect.getdoc(fn)) else tool_name,
            "confirm": bool(confirm),
            "guest_allowed": bool(guest_allowed),
        }
        return fn
    return decorator


class PluginRegistry:
    """Discovers and manages drop-in tools from `epsilon/plugins/*.py`."""

    def __init__(self, plugins_dir=DEFAULT_PLUGINS_DIR):
        self.plugins_dir = Path(plugins_dir)
        self.tools = {}      # tool_name -> {name, domain, description, confirm, guest_allowed, fn, source}
        self.errors = []     # [(filename, error_str)]

    def load_all(self, *, reserved_names=()):
        """Imports every non-underscore `.py` file in `plugins_dir` and collects `@epsilon_tool` functions."""
        self.tools.clear()
        self.errors.clear()
        reserved = set(reserved_names or ())
        if not self.plugins_dir.is_dir():
            return self.tools
        for path in sorted(self.plugins_dir.glob("*.py")):
            if path.name.startswith("_"):
                continue
            self._load_file(path, reserved)
        return self.tools

    def _load_file(self, path: Path, reserved: set):
        mod_name = f"epsilon_plugin_{path.stem}"
        try:
            spec = importlib.util.spec_from_file_location(mod_name, str(path))
            if spec is None or spec.loader is None:
                raise RuntimeError("Could not build module spec")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except Exception as exc:
            log.warning("Plugin %s failed to load: %s", path.name, exc)
            self.errors.append((path.name, str(exc)))
            return

        for _, obj in inspect.getmembers(module, callable):
            meta = getattr(obj, "_epsilon_tool_meta", None)
            if not isinstance(meta, dict):
                continue
            name = meta.get("name", "")
            if not _VALID_NAME.fullmatch(name):
                self.errors.append((path.name, f"Invalid tool name '{name}'"))
                continue
            if name in reserved or name in self.tools:
                self.errors.append((path.name, f"Tool name '{name}' conflicts with an existing tool"))
                continue
            self.tools[name] = {**meta, "fn": obj, "source": path.name}
            log.info("Loaded plugin tool '%s' from %s (domain=%s)", name, path.name, meta["domain"])

    def call(self, name, **kwargs):
        entry = self.tools.get(name)
        if not entry:
            return False, f"Plugin tool '{name}' is not loaded."
        try:
            res = entry["fn"](**kwargs)
        except Exception as exc:
            return False, f"Plugin '{name}' failed: {exc}"
        if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], bool):
            return res
        return True, str(res)

    def list_tools(self):
        return [
            {
                "name": t["name"],
                "domain": t["domain"],
                "description": t["description"],
                "confirm": t["confirm"],
                "guest_allowed": t["guest_allowed"],
                "source": t["source"],
            }
            for t in self.tools.values()
        ]
