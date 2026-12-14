import asyncio
import os
import shutil
import time
import uuid
import zipfile
from pathlib import Path
from typing import Dict

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse

MAX_BOTS = 20
BASE_DIR = Path.home() / "DEVIL_APP" / "data"
BOTS_DIR = BASE_DIR / "bots"
ASSETS_DIR = BASE_DIR / "assets"
BOTS_DIR.mkdir(parents=True, exist_ok=True)
ASSETS_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="DEVIL_APP PRO")


class ManagedBot:
    def __init__(self, bot_id: str, name: str, entry_file: Path, runtime: str):
        self.bot_id = bot_id
        self.name = name
        self.entry_file = entry_file
        self.runtime = runtime
        self.proc: asyncio.subprocess.Process | None = None
        self.running = False
        self.auto_restart = True
        self.restarts = 0
        self.started_at: float | None = None
        self.logs: list[str] = []
        self._task: asyncio.Task | None = None

    def append_log(self, line: str):
        self.logs.append(line.rstrip())
        if len(self.logs) > 600:
            self.logs = self.logs[-600:]

    def uptime_sec(self) -> int:
        if not self.running or not self.started_at:
            return 0
        return int(time.time() - self.started_at)

    async def start(self):
        if self.running:
            return
        self.running = True
        self.auto_restart = True
        self.started_at = time.time()
        if not self._task or self._task.done():
            self._task = asyncio.create_task(self._runner_loop())

    async def stop(self):
        self.auto_restart = False
        self.running = False
        self.started_at = None
        if self._task and not self._task.done():
            self._task.cancel()
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=4)
            except asyncio.TimeoutError:
                self.proc.kill()
        self.append_log("[DEVIL_APP] Process stopped.")

    async def restart(self):
        await self.stop()
        await asyncio.sleep(0.5)
        await self.start()

    async def _runner_loop(self):
        cmd = ["python3", "-u", str(self.entry_file)] if self.runtime == "python" else ["node", str(self.entry_file)]
        while self.auto_restart:
            self.started_at = time.time()
            self.append_log(f"[DEVIL_APP] Launching {self.name} -> {' '.join(cmd)}")
            self.proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(self.entry_file.parent),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            assert self.proc.stdout is not None
            async for raw in self.proc.stdout:
                self.append_log(raw.decode(errors="replace"))

            code = await self.proc.wait()
            self.append_log(f"[DEVIL_APP] Exited (code {code}).")
            if not self.auto_restart:
                break
            self.restarts += 1
            self.append_log(f"[DEVIL_APP] Auto-restarting in 2s (#{self.restarts})...")
            await asyncio.sleep(2)
        self.running = False
        self.started_at = None
bots: Dict[str, ManagedBot] = {}


def find_entry_file(folder: Path, preferred: str | None = None) -> tuple[Path, str]:
    if preferred:
        p = folder / preferred
        if p.exists():
            return p, "node" if p.suffix == ".js" else "python"
    for candidate in ["main.py", "bot.py", "app.py", "index.js", "bot.js"]:
        for root, _, files in os.walk(folder):
            if candidate in files:
                full = Path(root) / candidate
                return full, "node" if full.suffix == ".js" else "python"
    for root, _, files in os.walk(folder):
        for f in files:
            if f.endswith((".py", ".js")):
                full = Path(root) / f
                return full, "node" if full.suffix == ".js" else "python"
    raise ValueError("No .py or .js entry file found in uploaded package.")


def get_system_stats() -> dict:
    load1 = os.getloadavg()[0] if hasattr(os, "getloadavg") else 0.0
    ram_pct = 0.0
    ram_used_mb = 0
    ram_total_mb = 0
    try:
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                parts = line.split(":")
                if len(parts) == 2:
                    mem[parts[0].strip()] = int(parts[1].strip().split()[0])
        total = mem.get("MemTotal", 0)
        avail = mem.get("MemAvailable", 0)
        if total > 0:
            used = max(total - avail, 0)
            ram_total_mb = total // 1024
            ram_used_mb = used // 1024
            ram_pct = round((used / total) * 100, 1)
    except OSError:
        pass
    return {
        "load1": round(load1, 2),
        "ram_pct": ram_pct,
        "ram_used_mb": ram_used_mb,
        "ram_total_mb": ram_total_mb,
    }


@app.get("/api/stats")
async def api_stats():
    running_cnt = sum(1 for b in bots.values() if b.running)
    return {
        "count": len(bots),
        "running": running_cnt,
        "max": MAX_BOTS,
        "system": get_system_stats(),
        "assets": [p.name for p in ASSETS_DIR.iterdir() if p.is_file()],
        "bots": [
            {
                "id": b.bot_id,
                "name": b.name,
                "runtime": b.runtime,
                "running": b.running,
                "restarts": b.restarts,
                "uptime": b.uptime_sec(),
            }
            for b in bots.values()
        ],
    }


@app.post("/api/bots/upload")
async def upload_bot(file: UploadFile = File(...), name: str = Form(default="")):
    if len(bots) >= MAX_BOTS:
        raise HTTPException(status_code=400, detail=f"Maximum {MAX_BOTS} bots limit reached.")

    filename = Path(file.filename or "bot.py").name
    ext = Path(filename).suffix.lower()
    if ext not in {".py", ".zip", ".js"}:
        raise HTTPException(status_code=400, detail="Only .py, .zip, or .js bot files are supported.")

    bot_id = uuid.uuid4().hex[:8]
    work_dir = BOTS_DIR / bot_id
    work_dir.mkdir(parents=True, exist_ok=True)
    saved_path = work_dir / filename

    with open(saved_path, "wb") as f:
        shutil.copyfileobj(file.file, f)

    if ext == ".zip":
        with zipfile.ZipFile(saved_path, "r") as zf:
            zf.extractall(work_dir)

    try:
        entry, runtime = find_entry_file(work_dir, None if ext == ".zip" else filename)
    except ValueError as exc:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=str(exc))

    bot_name = name.strip() or filename
    bot = ManagedBot(bot_id=bot_id, name=bot_name, entry_file=entry, runtime=runtime)
    bots[bot_id] = bot
    await bot.start()
    return {"id": bot_id, "name": bot_name, "entry": str(entry), "runtime": runtime}


@app.post("/api/assets/upload")
async def upload_asset(file: UploadFile = File(...)):
    filename = Path(file.filename or "image.jpg").name
    ext = Path(filename).suffix.lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
        raise HTTPException(status_code=400, detail="Only image files (.jpg, .jpeg, .png, .webp) allowed.")
    safe_name = f"{uuid.uuid4().hex[:6]}_{filename}"
    dest = ASSETS_DIR / safe_name
    with open(dest, "wb") as f:
        shutil.copyfileobj(file.file, f)
    return {"name": safe_name, "path": str(dest)}


@app.post("/api/bots/{bot_id}/start")
async def start_bot(bot_id: str):
    bot = bots.get(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    await bot.start()
    return {"status": "started"}


@app.post("/api/bots/{bot_id}/stop")
async def stop_bot(bot_id: str):
    bot = bots.get(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    await bot.stop()
    return {"status": "stopped"}


@app.post("/api/bots/{bot_id}/restart")
async def restart_bot(bot_id: str):
    bot = bots.get(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    await bot.restart()
    return {"status": "restarted"}


@app.delete("/api/bots/{bot_id}")
async def delete_bot(bot_id: str):
    bot = bots.pop(bot_id, None)
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    await bot.stop()
    shutil.rmtree(BOTS_DIR / bot_id, ignore_errors=True)
    return {"status": "deleted"}


@app.get("/api/bots/{bot_id}/env", response_class=PlainTextResponse)
async def get_env(bot_id: str):
    bot = bots.get(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    env_file = BOTS_DIR / bot_id / ".env"
    return env_file.read_text(errors="replace") if env_file.exists() else ""


@app.post("/api/bots/{bot_id}/env")
async def save_env(bot_id: str, content: str = Form(default="")):
    bot = bots.get(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    env_file = BOTS_DIR / bot_id / ".env"
    env_file.write_text(content)
    return {"status": "saved"}


@app.get("/api/bots/{bot_id}/logs", response_class=PlainTextResponse)
async def get_logs(bot_id: str):
    bot = bots.get(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    return "\n".join(bot.logs)
@app.get("/", response_class=HTMLResponse)
async def home():
    return """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>DEVIL_APP // PRO CONTROL</title>
  <style>
    :root {
      --bg: #07090f;
      --panel: rgba(16, 22, 36, 0.88);
      --border: rgba(139, 92, 246, 0.28);
      --accent: #8b5cf6;
      --accent2: #06b6d4;
      --ok: #10b981;
      --warn: #f59e0b;
      --bad: #ef4444;
      --text: #f8fafc;
      --muted: #94a3b8;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 14px;
      font-family: system-ui, -apple-system, sans-serif;
      background: radial-gradient(circle at top right, rgba(139,92,246,0.18), transparent 45%),
                  radial-gradient(circle at bottom left, rgba(6,182,212,0.14), transparent 45%),
                  var(--bg);
      color: var(--text);
      font-size: 15px;
    }
    .wrap { max-width: 960px; margin: 0 auto; }
    .hero {
      display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px;
      background: var(--panel); border: 1px solid var(--border); border-radius: 16px; padding: 16px;
      box-shadow: 0 10px 30px rgba(0,0,0,0.45);
    }
    .brand { font-size: 22px; font-weight: 800; letter-spacing: 0.8px;
      background: linear-gradient(90deg, #c084fc, #22d3ee); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
    .pills { display: flex; gap: 8px; flex-wrap: wrap; }
    .pill {
      padding: 6px 12px; border-radius: 999px; font-size: 13px; font-weight: 700;
      background: rgba(139,92,246,0.16); border: 1px solid var(--border);
    }
    .stats-grid {
      display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; margin-top: 12px;
    }
    @media (min-width: 640px) { .stats-grid { grid-template-columns: repeat(4, 1fr); } }
    .stat-box {
      background: var(--panel); border: 1px solid rgba(148,163,184,0.16); border-radius: 14px; padding: 12px;
    }
    .stat-label { font-size: 12px; color: var(--muted); text-transform: uppercase; }
    .stat-val { font-size: 20px; font-weight: 800; margin-top: 4px; }
    .card {
      background: var(--panel); border: 1px solid rgba(148,163,184,0.18); border-radius: 16px;
      padding: 16px; margin-top: 14px; box-shadow: 0 8px 24px rgba(0,0,0,0.35);
    }
    .card h3 { margin: 0 0 12px; font-size: 16px; color: #e2e8f0; }
    .form-row { display: flex; flex-direction: column; gap: 10px; }
    @media (min-width: 640px) { .form-row { flex-direction: row; align-items: center; } }
    input, textarea, select {
      width: 100%; padding: 11px 13px; border-radius: 10px;
      border: 1px solid rgba(148,163,184,0.25); background: #090d16; color: var(--text); font-size: 14px;
    }
    button {
      padding: 10px 14px; border-radius: 10px; border: none; font-weight: 700; font-size: 13px;
      cursor: pointer; color: #fff; background: linear-gradient(135deg, #8b5cf6, #06b6d4);
      white-space: nowrap;
    }
    button.ok { background: var(--ok); }
    button.warn { background: var(--warn); color: #090d16; }
    button.bad { background: var(--bad); }
    button.ghost { background: rgba(148,163,184,0.16); border: 1px solid rgba(148,163,184,0.25); }
    .bot-card {
      background: rgba(9,13,22,0.85); border: 1px solid rgba(148,163,184,0.16);
      border-radius: 14px; padding: 13px; margin-bottom: 10px;
    }
    .bot-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
    .status-dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 6px; }
    .on { background: var(--ok); box-shadow: 0 0 8px var(--ok); }
    .off { background: var(--bad); }
    .bot-btns { display: flex; gap: 7px; flex-wrap: wrap; margin-top: 11px; }
    pre.console {
      background: #04060b; border: 1px solid rgba(34,211,238,0.22); border-radius: 12px;
      padding: 13px; color: #67e8f9; font-size: 12px; max-height: 290px; overflow: auto; margin: 0;
    }
    .assets { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
    .tag { background: rgba(6,182,212,0.14); border: 1px solid rgba(6,182,212,0.3); padding: 4px 9px; border-radius: 8px; font-size: 12px; }
  </style>
</head>
<body>
<div class="wrap">
  <div class="hero">
    <div>
      <div class="brand">DEVIL_APP // TURBO HOST</div>
      <div style="font-size:13px;color:var(--muted);margin-top:3px;">Multi-Runtime Bot Engine (.py / .zip / .js + .jpg)</div>
    </div>
    <div class="pills">
      <span class="pill" id="slotPill">SLOTS: 0 / 20</span>
      <span class="pill" id="runPill">ACTIVE: 0</span>
    </div>
  </div>

  <div class="stats-grid">
    <div class="stat-box"><div class="stat-label">RAM Usage</div><div class="stat-val" id="ramVal">--%</div></div>
    <div class="stat-box"><div class="stat-label">Memory</div><div class="stat-val" id="memVal">-- MB</div></div>
    <div class="stat-box"><div class="stat-label">CPU Load</div><div class="stat-val" id="cpuVal">--</div></div>
    <div class="stat-box"><div class="stat-label">Auto-Heal</div><div class="stat-val" style="color:var(--ok);">ACTIVE</div></div>
  </div>

  <div class="card">
    <h3>Deploy New Bot</h3>
    <form id="deployForm" class="form-row">
      <input type="text" name="name" placeholder="Custom Bot Name (optional)" />
      <input type="file" name="file" accept=".py,.zip,.js" required />
      <button type="submit">Launch Bot</button>
    </form>
  </div>

  <div class="card">
    <h3>Upload Media Asset (.jpg / .png / .webp)</h3>
    <form id="assetForm" class="form-row">
      <input type="file" name="file" accept=".jpg,.jpeg,.png,.webp" required />
      <button type="submit" class="ghost">Save Asset</button>
    </form>
    <div class="assets" id="assetList"></div>
  </div>

  <div class="card">
    <h3>Deployed Bots Fleet</h3>
    <div id="fleetBox">Loading fleet...</div>
  </div>

  <div class="card">
    <h3 id="envTitle">.env Editor (Select a bot)</h3>
    <textarea id="envBox" rows="5" placeholder="BOT_TOKEN=...\nAPI_ID=..."></textarea>
    <div style="margin-top:8px;"><button class="ok" onclick="saveEnv()">Save .env</button></div>
  </div>

  <div class="card">
    <h3 id="logTitle">Live Terminal Logs</h3>
    <pre class="console" id="logBox">Select "Logs" on any bot to stream output...</pre>
  </div>
</div>

<script>
let activeBotId = null;

function fmtUptime(sec) {
  if (!sec) return "0s";
  const m = Math.floor(sec / 60), s = sec % 60;
  return m ? `${m}m ${s}s` : `${s}s`;
}

async function refreshAll() {
  const res = await fetch('/api/stats');
  const d = await res.json();
  document.getElementById('slotPill').textContent = `SLOTS: ${d.count} / ${d.max}`;
  document.getElementById('runPill').textContent = `ACTIVE: ${d.running}`;
  document.getElementById('ramVal').textContent = `${d.system.ram_pct}%`;
  document.getElementById('memVal').textContent = `${d.system.ram_used_mb}/${d.system.ram_total_mb}MB`;
  document.getElementById('cpuVal').textContent = `${d.system.load1}`;

  const assetsEl = document.getElementById('assetList');
  assetsEl.innerHTML = d.assets.length
    ? d.assets.map(a => `<span class="tag">${a}</span>`).join('')
    : '<span style="font-size:12px;color:var(--muted);">No assets uploaded yet.</span>';

  const fleet = document.getElementById('fleetBox');
  if (!d.bots.length) {
    fleet.innerHTML = '<p style="color:var(--muted);margin:0;">Koi bot abhi active nahi hai — upar se .py, .zip ya .js upload karo.</p>';
  } else {
    fleet.innerHTML = d.bots.map(b => `
      <div class="bot-card">
        <div class="bot-head">
          <div>
            <span class="status-dot ${b.running ? 'on' : 'off'}"></span>
            <strong>${b.name}</strong>
            <span style="color:var(--muted);font-size:12px;">[${b.runtime}] • uptime ${fmtUptime(b.uptime)} • restarts ${b.restarts}</span>
          </div>
          <span style="font-size:12px;font-weight:700;color:${b.running ? 'var(--ok)' : 'var(--bad)'};">
            ${b.running ? 'ONLINE' : 'OFFLINE'}
          </span>
        </div>
        <div class="bot-btns">
          <button class="ok" onclick="botAct('${b.id}','start')">Start</button>
          <button class="warn" onclick="botAct('${b.id}','restart')">Restart</button>
          <button class="bad" onclick="botAct('${b.id}','stop')">Stop</button>
          <button class="ghost" onclick="openLogs('${b.id}','${b.name}')">Logs</button>
          <button class="ghost" onclick="openEnv('${b.id}','${b.name}')">.env</button>
          <button class="bad" onclick="delBot('${b.id}')">Delete</button>
        </div>
      </div>
    `).join('');
  }
  if (activeBotId) await streamLogs(activeBotId);
}

async function botAct(id, action) {
  await fetch(`/api/bots/${id}/${action}`, { method: 'POST' });
  refreshAll();
}

async function delBot(id) {
  await fetch(`/api/bots/${id}`, { method: 'DELETE' });
  if (activeBotId === id) activeBotId = null;
  refreshAll();
}

function openLogs(id, name) {
  activeBotId = id;
  document.getElementById('logTitle').textContent = `Live Terminal Logs — ${name}`;
  streamLogs(id);
}

async function streamLogs(id) {
  const r = await fetch(`/api/bots/${id}/logs`);
  const box = document.getElementById('logBox');
  box.textContent = await r.text() || '[Empty console]';
  box.scrollTop = box.scrollHeight;
}

async function openEnv(id, name) {
  activeBotId = id;
  document.getElementById('envTitle').textContent = `.env Editor — ${name}`;
  const r = await fetch(`/api/bots/${id}/env`);
  document.getElementById('envBox').value = await r.text();
}

async function saveEnv() {
  if (!activeBotId) return alert('Pehle kisi bot ka .env button dabao.');
  const fd = new FormData();
  fd.append('content', document.getElementById('envBox').value);
  await fetch(`/api/bots/${activeBotId}/env`, { method: 'POST', body: fd });
  alert('.env saved!');
}

document.getElementById('deployForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const r = await fetch('/api/bots/upload', { method: 'POST', body: fd });
  const j = await r.json();
  if (!r.ok) alert(j.detail || 'Upload failed');
  e.target.reset();
  refreshAll();
});

document.getElementById('assetForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const r = await fetch('/api/assets/upload', { method: 'POST', body: fd });
  const j = await r.json();
  if (!r.ok) alert(j.detail || 'Asset upload failed');
  e.target.reset();
  refreshAll();
});

refreshAll();
setInterval(refreshAll, 2500);
</script>
</body>
</html>
"""


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)

