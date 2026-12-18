"use strict";

(() => {
  const $ = (id) => document.getElementById(id);

  const TOKEN_KEY = "epsilon-token";
  const token = () => localStorage.getItem(TOKEN_KEY) || localStorage.getItem("epsilon_token") || "";

  async function api(path, opts = {}) {
    const headers = Object.assign({}, opts.headers || {});
    if (token()) headers["Authorization"] = "Bearer " + token();
    if (opts.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
    const resp = await fetch(path, Object.assign({}, opts, { headers }));
    if (resp.status === 401) {
      $("authBanner").classList.remove("hidden");
      throw new Error("Unauthorized");
    }
    $("authBanner").classList.add("hidden");
    return resp.json();
  }

  function kvRow(label, value) {
    const row = document.createElement("div");
    row.className = "kv";
    const k = document.createElement("span");
    k.className = "muted";
    k.textContent = label;
    const v = document.createElement("span");
    v.className = "val";
    v.textContent = String(value ?? "—");
    row.append(k, v);
    return row;
  }

  function renderList(el, items, emptyText, renderItem) {
    el.innerHTML = "";
    if (!items || !items.length) {
      const li = document.createElement("li");
      li.className = "muted";
      li.textContent = emptyText;
      el.appendChild(li);
      return;
    }
    for (const item of items) {
      el.appendChild(renderItem(item));
    }
  }

  async function refresh() {
    try {
      const data = await api("/api/control/overview");
      $("statusLine").textContent = `${data.mode || "standby"} · ${data.state || "idle"}`;
      const m = data.metrics || {};
      const sys = $("sysMetrics");
      sys.innerHTML = "";
      sys.append(
        kvRow("Mode", data.mode || "standby"),
        kvRow("RAM", m.ram_percent != null ? `${Math.round(m.ram_percent)}%` : "—"),
        kvRow("GPU Temp", m.gpu_temp != null ? `${m.gpu_temp}°C` : "—"),
        kvRow("Sentry", data.sentry && data.sentry.armed ? "Armed" : "Disarmed"),
        kvRow("Focus", data.focus && data.focus.active ? `${data.focus.task || "Active"}` : "Off")
      );

      const watchers = (data.watchers || []).map((w) => ({
        title: w.label || w.kind,
        badge: w.kind || "watch",
      }));
      for (const r of data.reminders || []) {
        watchers.push({ title: r.text || "Reminder", badge: "reminder" });
      }
      renderList($("watchersList"), watchers, "No active watchers or reminders.", (w) => {
        const li = document.createElement("li");
        const span = document.createElement("span");
        span.textContent = w.title;
        const pill = document.createElement("span");
        pill.className = "pill";
        pill.textContent = w.badge;
        li.append(span, pill);
        return li;
      });

      const wsItems = [];
      for (const w of data.workspaces || []) {
        wsItems.push({ name: w.name, meta: `${w.count || 0} tabs`, kind: "workspace" });
      }
      for (const wf of data.workflows || []) {
        wsItems.push({ name: wf.name, meta: `${wf.steps || 0} steps`, kind: "workflow" });
      }
      renderList($("wsList"), wsItems, "No workspaces or workflows saved.", (item) => {
        const li = document.createElement("li");
        const s = document.createElement("span");
        s.textContent = item.name;
        const p = document.createElement("span");
        p.className = "pill";
        p.textContent = `${item.kind} · ${item.meta}`;
        li.append(s, p);
        return li;
      });

      const hw = data.hardware || {};
      const hwBox = $("hwInfo");
      hwBox.innerHTML = "";
      hwBox.append(
        kvRow("ESP32", hw.connected ? `Connected (${hw.port || "USB"})` : "Not connected"),
        kvRow("Presence", hw.present == null ? "—" : hw.present ? "At desk" : "Away"),
        kvRow("Room Temp", hw.env && hw.env.temp_c != null ? `${hw.env.temp_c}°C` : "—"),
        kvRow("Humidity", hw.env && hw.env.humidity != null ? `${hw.env.humidity}%` : "—")
      );

      const logs = [];
      for (const ev of (data.sentry && data.sentry.recent_events) || []) {
        logs.push({ label: `[sentry] ${ev.message}`, at: ev.at || "" });
      }
      for (const line of data.recent_turns || []) {
        logs.push({ label: line, at: "" });
      }
      renderList($("logList"), logs.slice(-12).reverse(), "No recent activity.", (entry) => {
        const li = document.createElement("li");
        const s = document.createElement("span");
        s.textContent = entry.label;
        const t = document.createElement("span");
        t.className = "muted";
        t.textContent = entry.at;
        li.append(s, t);
        return li;
      });
    } catch (err) {
      $("statusLine").textContent = err.message === "Unauthorized" ? "Sign in required" : "Offline";
    }
  }

  async function searchMemory() {
    const q = ($("memQuery").value || "").trim();
    try {
      const data = await api("/api/control/memory?q=" + encodeURIComponent(q));
      renderList($("memList"), data.items || [], "No matching memories.", (item) => {
        const li = document.createElement("li");
        const s = document.createElement("span");
        s.textContent = item.content || "";
        const b = document.createElement("button");
        b.textContent = "Delete";
        b.addEventListener("click", async () => {
          await api("/api/control/memory/" + encodeURIComponent(item.id), { method: "DELETE" });
          searchMemory();
        });
        li.append(s, b);
        return li;
      });
    } catch (_) {
      /* auth banner already visible */
    }
  }

  $("refreshBtn").addEventListener("click", refresh);
  $("memSearchBtn").addEventListener("click", searchMemory);
  $("memQuery").addEventListener("keydown", (e) => {
    if (e.key === "Enter") searchMemory();
  });
  $("saveTokenBtn").addEventListener("click", () => {
    const v = ($("tokenInput").value || "").trim();
    if (v) {
      localStorage.setItem(TOKEN_KEY, v);
      $("tokenInput").value = "";
      refresh();
    }
  });
  document.querySelectorAll("[data-ctrl]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await api("/api/control/action", {
          method: "POST",
          body: JSON.stringify({ action: btn.dataset.ctrl }),
        });
        setTimeout(refresh, 400);
      } catch (_) {}
    });
  });

  refresh();
  setInterval(refresh, 5000);
})();
