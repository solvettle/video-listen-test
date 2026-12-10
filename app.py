"""video-listen-test: official embed -> recorded sound -> Whisper transcript.

One request at a time. Nothing is kept after the response.
"""
import asyncio
import base64
import html
import json
import os
import re
import subprocess
import time
import uuid
import wave
from urllib.parse import quote, urljoin

import httpx
import numpy as np
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from playwright.async_api import async_playwright

app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET"], allow_headers=["*"])

LOCK = asyncio.Lock()
PORT = int(os.environ.get("PORT", "10000"))
EXTERNAL = os.environ.get("RENDER_EXTERNAL_URL", f"http://127.0.0.1:{PORT}").rstrip("/")
MAX_SEC = int(os.environ.get("MAX_SECONDS", "90"))
UA = "SolvettleVideoTest/0.1 (+https://solvettle.com/agents; research test, one video per request)"
_model = None


def whisper():
    global _model
    if _model is None:
        from faster_whisper import WhisperModel
        _model = WhisperModel("small", device="cpu", compute_type="int8", download_root="/models")
    return _model


async def resolve(url: str) -> str:
    """Follow short-link redirects (vm.tiktok.com, youtu.be stays as is)."""
    if not re.search(r"(vm|vt)\.tiktok\.com|tiktok\.com/t/", url):
        return url
    cur = url
    async with httpx.AsyncClient(follow_redirects=False, headers={"User-Agent": UA}, timeout=15) as c:
        for _ in range(6):
            r = await c.get(cur)
            loc = r.headers.get("location")
            if not loc:
                break
            cur = urljoin(cur, loc)
            if "/video/" in cur:
                break
    return cur


def parse(u: str):
    m = re.search(r"tiktok\.com/@[^/]+/video/(\d+)", u)
    if m:
        return "tiktok", m.group(1)
    m = re.search(r"youtube\.com/(?:shorts/|watch\?v=|embed/)([\w-]{11})", u) or re.search(r"youtu\.be/([\w-]{11})", u)
    if m:
        return "youtube", m.group(1)
    m = re.search(r"instagram\.com/(?:reel|reels|p)/([\w-]+)", u)
    if m:
        return "instagram", m.group(1)
    return None, None


def embed_url(p: str, i: str) -> str:
    if p == "tiktok":
        return f"https://www.tiktok.com/player/v1/{i}?autoplay=1&muted=0&controls=1&closed_caption=1&description=1&rel=0"
    if p == "youtube":
        return (f"https://www.youtube.com/embed/{i}?autoplay=1&mute=0&cc_load_policy=1"
                f"&enablejsapi=1&origin={quote(EXTERNAL, safe='')}")
    return f"https://www.instagram.com/reel/{i}/embed/"


@app.get("/health")
def health():
    return {"ok": True, "max_seconds": MAX_SEC}


@app.get("/host", response_class=HTMLResponse)
def host(src: str):
    s = html.escape(src, quote=True)
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>video-listen-test</title></head>
<body style="margin:0;background:#fff">
<iframe id="f" src="{s}" width="400" height="710" allow="autoplay; encrypted-media; fullscreen" frameborder="0"></iframe>
<script>
window.__msgs=[];
addEventListener('message',function(e){{try{{window.__msgs.push({{o:e.origin,d:e.data,t:Date.now()}});if(window.__msgs.length>400)window.__msgs.shift();}}catch(x){{}}}});
</script></body></html>"""


def read_progress(msgs):
    """Return (current_time, duration, ended) from player messages, any of them may be None."""
    cur = dur = None
    ended = False
    for m in msgs:
        d = m.get("d")
        if isinstance(d, str):
            try:
                d = json.loads(d)
            except Exception:
                continue
        if not isinstance(d, dict):
            continue
        # YouTube iframe API
        info = d.get("info") if d.get("event") in ("infoDelivery", "initialDelivery", "onStateChange") else None
        if isinstance(info, dict):
            cur = info.get("currentTime", cur)
            dur = info.get("duration", dur) or dur
            if info.get("playerState") == 0:
                ended = True
        if d.get("event") == "onStateChange" and d.get("info") == 0:
            ended = True
        # TikTok embed player
        if d.get("x-tiktok-player"):
            v = d.get("value")
            if d.get("type") == "onCurrentTime" and isinstance(v, dict):
                cur = v.get("currentTime", cur)
                dur = v.get("duration", dur) or dur
            if d.get("type") == "onStateChange" and v == 0:
                ended = True
    return cur, dur, ended


def wav_stats(path):
    try:
        with wave.open(path, "rb") as w:
            n = w.getnframes()
            rate = w.getframerate()
            a = np.frombuffer(w.readframes(n), dtype=np.int16).astype(np.float32)
        if a.size == 0:
            return 0.0, None
        rms = float(np.sqrt(np.mean(a ** 2)))
        db = 20 * np.log10(rms / 32768.0) if rms > 0 else -120.0
        return n / rate, round(float(db), 1)
    except Exception:
        return 0.0, None


async def post_to_player(page, platform, js_payloads):
    for p in js_payloads:
        await page.evaluate(
            "(p)=>{const f=document.getElementById('f');f.contentWindow.postMessage(p,'*');}", p)


@app.get("/run")
async def run(url: str = Query(...), seconds: int = Query(0)):
    cap = min(max(seconds, 0) or MAX_SEC, 300)
    async with LOCK:
        t0 = time.time()
        ev = {"input": url, "checked": []}
        final = await resolve(url)
        ev["resolved"] = final
        p, i = parse(final)
        ev["platform"], ev["id"] = p, i
        if not p:
            return JSONResponse({**ev, "status": "unsupported_url"})
        src = embed_url(p, i)
        ev["embed_url"] = src
        wav = f"/tmp/{uuid.uuid4().hex}.wav"
        rec = None
        msgs = []
        try:
            async with async_playwright() as pw:
                b = await pw.chromium.launch(
                    headless=False, channel="chrome",
                    args=["--autoplay-policy=no-user-gesture-required", "--no-sandbox", "--disable-dev-shm-usage"])
                ctx = await b.new_context(viewport={"width": 420, "height": 740})
                page = await ctx.new_page()
                await page.goto(f"{EXTERNAL}/host?src={quote(src, safe='')}", wait_until="load", timeout=45000)
                ev["checked"].append("host page loaded with official embed in iframe")
                rec = subprocess.Popen(
                    ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "pulse", "-i", "rec.monitor",
                     "-ac", "1", "-ar", "16000", "-t", str(cap + 5), wav])
                await page.wait_for_timeout(4000)
                if p == "tiktok":
                    await post_to_player(page, p, [{"type": "unMute", "x-tiktok-player": True},
                                                   {"type": "play", "x-tiktok-player": True}])
                elif p == "youtube":
                    await post_to_player(page, p, [json.dumps({"event": "listening", "id": 1}),
                                                   json.dumps({"event": "command", "func": "unMute", "args": []}),
                                                   json.dumps({"event": "command", "func": "playVideo", "args": []})])
                else:
                    await page.mouse.click(200, 300)
                    ev["checked"].append("clicked play in Instagram embed")
                start = time.time()
                clicked = False
                last_cur = None
                while time.time() - start < cap:
                    await page.wait_for_timeout(1000)
                    msgs = await page.evaluate("window.__msgs")
                    cur, dur, ended = read_progress(msgs)
                    if p == "youtube" and int(time.time() - start) % 5 == 0:
                        await post_to_player(page, p, [json.dumps({"event": "listening", "id": 1})])
                    if not clicked and time.time() - start > 6 and (cur is None or cur == last_cur):
                        await page.mouse.click(200, 330)
                        clicked = True
                        ev["checked"].append("clicked the player once because progress had not started")
                    last_cur = cur
                    if ended or (cur and dur and cur >= dur - 0.4):
                        break
                cur, dur, ended = read_progress(msgs)
                ev["player_current_time"] = cur
                ev["player_duration"] = dur
                ev["player_ended"] = ended
                ev["player_messages_seen"] = len(msgs)
                ev["player_message_sample"] = [str(m.get("d"))[:160] for m in msgs[-5:]]
                try:
                    ev["screenshot_png_b64"] = base64.b64encode(await page.screenshot()).decode()
                except Exception:
                    pass
                await b.close()
        except Exception as e:
            ev["browser_error"] = f"{type(e).__name__}: {str(e)[:300]}"
        finally:
            if rec and rec.poll() is None:
                rec.terminate()
                try:
                    rec.wait(timeout=5)
                except Exception:
                    rec.kill()
        secs, db = wav_stats(wav)
        ev["audio_seconds_recorded"] = round(secs, 1)
        ev["audio_level_db"] = db
        if secs < 1 or db is None or db < -60:
            ev["status"] = "no_audio_captured"
        else:
            try:
                segs, info = whisper().transcribe(wav, vad_filter=True, beam_size=1)
                segs = list(segs)
                ev["language"] = info.language
                ev["language_probability"] = round(info.language_probability, 2)
                ev["segments"] = [{"start": round(s.start, 1), "end": round(s.end, 1), "text": s.text.strip()} for s in segs]
                ev["transcript"] = " ".join(s["text"] for s in ev["segments"]).strip()
                ev["status"] = "transcribed" if ev["transcript"] else "audio_without_speech"
            except Exception as e:
                ev["status"] = "transcribe_error"
                ev["transcribe_error"] = f"{type(e).__name__}: {str(e)[:300]}"
        try:
            os.remove(wav)
        except Exception:
            pass
        ev["elapsed_seconds"] = round(time.time() - t0, 1)
        return JSONResponse(ev)
