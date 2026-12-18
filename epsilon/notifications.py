"""Phase 17: Windows Notification Reader & VIP Filter (WinRT UserNotificationListener).

Reads recent Windows Action Center toast notifications without requiring any cloud API, sanitizes
all notification payloads strictly as untrusted data (never executable instructions), and filters
VIP senders/apps so Epsilon only interrupts for messages that matter.
"""
import asyncio
import logging
import re

log = logging.getLogger("epsilon")


def _clean(text, limit=180):
    s = re.sub(r"[\r\n\t]+", " ", str(text or ""))
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s[:limit]


async def _fetch_winrt_notifications(limit=15):
    from winrt.windows.ui.notifications import NotificationKinds
    from winrt.windows.ui.notifications.management import (
        UserNotificationListener,
        UserNotificationListenerAccessStatus,
    )
    listener = UserNotificationListener.current
    status = await listener.request_access_async()
    if status != UserNotificationListenerAccessStatus.ALLOWED:
        return False, "Windows notification access hasn't been granted for Python yet."
    notes = await listener.get_notifications_async(NotificationKinds.TOAST)
    items = []
    for note in list(notes)[:max(1, int(limit))]:
        try:
            app = _clean(note.app_info.display_info.display_name, 60) if note.app_info else "App"
        except Exception:
            app = "App"
        lines = []
        try:
            binding = note.notification.visual.get_binding("ToastGeneric")
            if binding:
                for elem in binding.get_text_elements():
                    t = _clean(elem.text, 160)
                    if t:
                        lines.append(t)
        except Exception:
            pass
        title = lines[0] if lines else ""
        body = " — ".join(lines[1:3]) if len(lines) > 1 else ""
        items.append({
            "id": int(getattr(note, "id", 0) or 0),
            "app": app,
            "title": title,
            "body": body,
        })
    return True, items


def recent_notifications(limit=10, *, fetcher=None):
    """Returns `(ok, items_or_reason)` where each item is `{id, app, title, body}`."""
    limit = max(1, min(50, int(limit or 10)))
    if callable(fetcher):
        try:
            raw = fetcher(limit)
        except Exception as exc:
            return False, f"Notification read failed: {exc}"
        items = [{
            "id": int(item.get("id", i)),
            "app": _clean(item.get("app", "App"), 60),
            "title": _clean(item.get("title", ""), 120),
            "body": _clean(item.get("body", ""), 180),
        } for i, item in enumerate(raw[:limit]) if isinstance(item, dict)]
        return True, items

    try:
        return asyncio.run(_fetch_winrt_notifications(limit))
    except ImportError:
        return False, "WinRT notification bindings aren't available in this environment."
    except Exception as exc:
        log.debug("WinRT notifications unavailable: %s", exc)
        return False, f"Couldn't read Windows notifications: {exc}"


def filter_vip(items, vips):
    """Returns notifications matching any VIP keyword (sender, title, or app name)."""
    needles = [str(v or "").strip().lower() for v in (vips or ()) if str(v or "").strip()]
    if not needles:
        return []
    matched = []
    for item in items or ():
        hay = f"{item.get('app', '')} {item.get('title', '')} {item.get('body', '')}".lower()
        if any(n in hay for n in needles):
            matched.append(item)
    return matched


def summarize_notifications(items, *, limit=5):
    """Produces a concise spoken summary of notifications."""
    if not items:
        return "You have no pending notifications."
    shown = items[:max(1, int(limit))]
    parts = []
    for item in shown:
        app = item.get("app") or "App"
        title = item.get("title") or item.get("body") or "New notification"
        body = item.get("body")
        line = f"{app}: {title}" + (f" — {body[:80]}" if body and body != title else "")
        parts.append(line)
    more = f" ({len(items) - len(shown)} more)" if len(items) > len(shown) else ""
    return f"You have {len(items)} notification{'s' if len(items) != 1 else ''}{more}. " + "; ".join(parts) + "."
