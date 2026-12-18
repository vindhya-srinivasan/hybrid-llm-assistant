#!/usr/bin/env python3
"""A3 hybrid LLM router — task-aware routing between local Gemma 4 and NVIDIA NIM.

Hermes is configured with this router as its only model provider
(OpenAI-compatible, http://127.0.0.1:8090/v1). For every chat-completion
request the router:

  1. classifies the latest *user* message (privacy, reasoning, length, size of
     the whole prompt) — tool results / email bodies are never used to pick a
     route, so untrusted content cannot steer routing;
  2. checks live state: is local Gemma reachable through Tailscale, and is the
     cloud rate-limited (real 429 cooldown or the simulation flag file);
  3. forwards the request to Ollama (via the Tailscale SOCKS5 proxy) or to
     NVIDIA NIM, or HOLDS it (private task while local is down: our policy);
  4. writes structured JSON log lines to stdout -> Cloud Logging:
       kind=route_decision, kind=model_call, kind=route_result
     with requestId, target, servedModel, reason, succeeded, latencyMs.
     Message text is never logged.

Only aiohttp + aiohttp-socks are required (see requirements.txt).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timezone

import aiohttp
from aiohttp import web
from aiohttp_socks import ProxyConnector

# ---------------------------------------------------------------- settings
LISTEN_HOST = os.environ.get("ROUTER_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("ROUTER_PORT", "8090"))

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")  # set to the laptop's tailnet address at deploy
LOCAL_MODEL = os.environ.get("LOCAL_MODEL", "gemma4-a3:e2b")
SOCKS_PROXY = os.environ.get("OLLAMA_SOCKS_PROXY", "socks5://127.0.0.1:1055")  # "" = direct
LOCAL_CONTEXT = int(os.environ.get("LOCAL_CONTEXT", "65536"))
LOCAL_TIMEOUT = float(os.environ.get("LOCAL_TIMEOUT", "240"))

CLOUD_URL = os.environ.get("CLOUD_URL", "https://integrate.api.nvidia.com/v1").rstrip("/")
CLOUD_MODEL = os.environ.get("CLOUD_MODEL", "nvidia/nemotron-3.5-lightning-30b-a3b")
CLOUD_BACKUP_MODEL = os.environ.get("CLOUD_BACKUP_MODEL", "nvidia/nemotron-3-ultra-550b-a55b")
CLOUD_API_KEY = os.environ.get("NVIDIA_API_KEY", "")
CLOUD_TIMEOUT = float(os.environ.get("CLOUD_TIMEOUT", "180"))

# Reversible rate-limit simulation: create this file (e.g. on the bucket) to make
# the router treat the cloud as HTTP 429; delete it to restore normal routing.
SIMULATE_429_FILE = os.environ.get("SIMULATE_429_FILE", "/mnt/agent-state/control/simulate_cloud_429")
RATE_LIMIT_COOLDOWN_S = 120

HEALTH_INTERVAL_S = 15
KEEPALIVE_INTERVAL_S = 240
HEARTBEAT_INTERVAL_S = 300

# Policy for private tasks while local Gemma is unavailable: "held" (never sent
# to any model) or "cloud". Documented in README.
PRIVATE_WHEN_LOCAL_DOWN = os.environ.get("PRIVATE_WHEN_LOCAL_DOWN", "held")

PRIVACY_WORDS = re.compile(
    r"\b(confidential|private|personal|sensitive|secret|password|passcode|pin code|"
    r"locker code|bank|account number|ssn|social security|medical|diagnosis|health record|"
    r"salary|credit card|address of|home address)\b", re.I)
REASONING_WORDS = re.compile(
    r"\b(step by step|step-by-step|explain|analy[sz]e|analysis|compare|comparison|plan|"
    r"strategy|reason|why|prove|derive|evaluate|pros and cons|trade-?offs?|design|"
    r"summari[sz]e|summary|briefing|recap|draft|write|research|prioriti[sz]e|"
    r"schedule|conflict|suggest)\b", re.I)
# Requests that must WRITE memory need a reliable tool call -> cloud (unless private).
MEMORY_WORDS = re.compile(
    r"\b(remember (this|that)|remember:|don'?t forget|do not forget|note that|keep in mind|"
    r"save (this|that) (to|in) (your )?memory|from now on)\b", re.I)
# Requests that ACT on email need reliable multi-step tool use -> cloud (unless private).
EMAIL_ACTION_WORDS = re.compile(
    r"\b(send|reply|respond|forward|draft|compose)\b.{0,60}\b(e-?mails?|message|jordan|him|her|them|inbox)\b|"
    r"\b(e-?mails?)\b.{0,40}\b(to|back)\b", re.I)
SIMPLE_MAX_CHARS = 160
LONG_CONTEXT_TOKENS = int(LOCAL_CONTEXT * 0.75)  # leave room for the reply

HELD_TEXT = ("⏸️ Held, not sent to any model: this request looks private and the local "
             "model on the owner's laptop is offline right now. My privacy policy keeps "
             "private tasks off the cloud, so please try again when the laptop is online.")


# ---------------------------------------------------------------- logging
def log(kind: str, **fields) -> None:
    rec = {"severity": "WARNING" if fields.get("succeeded") is False else "INFO",
           "component": "a3-router", "kind": kind,
           "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds")}
    rec.update(fields)
    print(json.dumps(rec, ensure_ascii=False), flush=True)


# ---------------------------------------------------------------- state
class State:
    local_up: bool = False
    local_model_present: bool = False
    local_fail_streak: int = 0
    cloud_limited_until: float = 0.0
    started = time.time()
    counts = {"local": 0, "cloud": 0, "held": 0, "failed": 0}


S = State()


def cloud_rate_limited() -> tuple[bool, str]:
    if os.path.exists(SIMULATE_429_FILE):
        return True, "simulated_429_flag"
    if time.time() < S.cloud_limited_until:
        return True, "recent_429_cooldown"
    return False, ""


def _socks_session(timeout: float) -> aiohttp.ClientSession:
    t = aiohttp.ClientTimeout(total=timeout, sock_connect=10)
    if SOCKS_PROXY:
        return aiohttp.ClientSession(connector=ProxyConnector.from_url(SOCKS_PROXY, rdns=True), timeout=t)
    return aiohttp.ClientSession(timeout=t)


# ---------------------------------------------------------------- classification
def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


def classify(body: dict) -> dict:
    msgs = body.get("messages") or []
    last_user = ""
    for m in reversed(msgs):
        if m.get("role") == "user":
            last_user = _text_of(m.get("content"))
            break
    # Hermes appends plugin/memory context after the user's words; classify the
    # user's own words (first paragraph block before any injected context marker).
    user_words = last_user.split("\n\n[", 1)[0].strip()
    total_chars = sum(len(_text_of(m.get("content"))) for m in msgs)
    total_chars += len(json.dumps(body.get("tools") or []))
    est_tokens = total_chars // 3
    return {
        "privacy": bool(PRIVACY_WORDS.search(user_words)),
        "reasoning": bool(REASONING_WORDS.search(user_words)),
        "memory_write": bool(MEMORY_WORDS.search(user_words)),
        "email_action": bool(EMAIL_ACTION_WORDS.search(user_words)),
        "simple": len(user_words) <= SIMPLE_MAX_CHARS and not REASONING_WORDS.search(user_words),
        "est_tokens": est_tokens,
        "user_chars": len(user_words),
    }


def decide(c: dict) -> tuple[str, str]:
    """Return (target, reason). target in {local, cloud, held}."""
    limited, _ = cloud_rate_limited()
    local_ok = S.local_up and S.local_model_present
    fits_local = c["est_tokens"] <= LONG_CONTEXT_TOKENS
    if c["privacy"]:
        if local_ok and fits_local:
            return "local", "privacy_sensitive"
        if PRIVATE_WHEN_LOCAL_DOWN == "cloud":
            return "cloud", "privacy_sensitive_local_unavailable"
        return "held", ("privacy_sensitive_local_unavailable" if not local_ok
                        else "privacy_sensitive_too_long_for_local")
    if not fits_local:
        return "cloud", "long_context_exceeds_local_window"
    if limited and local_ok:
        return "local", "cloud_rate_limited_fallback"
    if c.get("memory_write"):
        return "cloud", "memory_write_needs_reliable_tool_call"
    if c.get("email_action"):
        return "cloud", "email_action_needs_reliable_tool_call"
    if c["reasoning"]:
        return "cloud", "reasoning_heavy"
    if c["simple"]:
        return ("local", "simple_task") if local_ok else ("cloud", "simple_task_local_unavailable")
    return "cloud", "default_cloud"


# ---------------------------------------------------------------- upstream calls
def _prepare(body: dict, target: str, model: str) -> dict:
    out = dict(body)
    out["model"] = model
    if target == "local":
        # Gemma thinking can spend the whole budget and return an empty answer;
        # disable it for local turns (documented in the performance report).
        out["reasoning_effort"] = "none"
        out.pop("reasoning", None)
    return out


async def call_upstream(target: str, model: str, body: dict, stream: bool):
    """Returns (status, headers, aiohttp response, session). Caller closes session."""
    if target == "local":
        sess = _socks_session(LOCAL_TIMEOUT)
        url = f"{OLLAMA_URL}/v1/chat/completions"
        headers = {"Content-Type": "application/json"}
    else:
        limited, why = cloud_rate_limited()
        if limited and why == "simulated_429_flag":
            return 429, None, None, None
        sess = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=CLOUD_TIMEOUT, sock_connect=15))
        url = f"{CLOUD_URL}/chat/completions"
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {CLOUD_API_KEY}"}
    try:
        resp = await sess.post(url, json=_prepare(body, target, model), headers=headers)
    except Exception:
        await sess.close()
        raise
    return resp.status, resp.headers, resp, sess


def _completion_json(text: str, model: str) -> dict:
    return {"id": "chatcmpl-" + uuid.uuid4().hex[:12], "object": "chat.completion",
            "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}


async def _sse_text(request: web.Request, text: str, model: str) -> web.StreamResponse:
    r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await r.prepare(request)
    cid = "chatcmpl-" + uuid.uuid4().hex[:12]
    for delta, fin in (({"role": "assistant", "content": text}, None), ({}, "stop")):
        chunk = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                 "model": model, "choices": [{"index": 0, "delta": delta, "finish_reason": fin}]}
        await r.write(f"data: {json.dumps(chunk)}\n\n".encode())
    await r.write(b"data: [DONE]\n\n")
    await r.write_eof()
    return r


# ---------------------------------------------------------------- handler
async def chat_completions(request: web.Request):
    rid = uuid.uuid4().hex[:12]
    t0 = time.time()
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": {"message": "invalid JSON"}}, status=400)
    stream = bool(body.get("stream"))
    c = classify(body)
    target, reason = decide(c)
    log("route_decision", requestId=rid, target=target, reason=reason,
        localUp=S.local_up, cloudRateLimited=cloud_rate_limited()[0],
        estTokens=c["est_tokens"], privacy=c["privacy"], reasoning=c["reasoning"], simple=c["simple"])

    if target == "held":
        S.counts["held"] += 1
        log("route_result", requestId=rid, target="held", servedModel=None, reason=reason,
            succeeded=False, held=True, latencyMs=int((time.time() - t0) * 1000))
        return await (_sse_text(request, HELD_TEXT, "held") if stream
                      else asyncio.sleep(0, web.json_response(_completion_json(HELD_TEXT, "held"))))

    # Ordered attempts: primary target, then fallbacks.
    attempts: list[tuple[str, str, str]] = []
    if target == "local":
        attempts.append(("local", LOCAL_MODEL, reason))
        if not c["privacy"]:  # private tasks never fall back to cloud
            attempts.append(("cloud", CLOUD_MODEL, reason + "+local_failed_fallback"))
    else:
        attempts.append(("cloud", CLOUD_MODEL, reason))
        attempts.append(("cloud", CLOUD_BACKUP_MODEL, reason + "+backup_cloud_model"))
        if S.local_up and c["est_tokens"] <= LONG_CONTEXT_TOKENS:
            attempts.append(("local", LOCAL_MODEL, reason + "+cloud_failed_fallback"))

    last_err = "no attempt"
    for tgt, model, why in attempts:
        a0 = time.time()
        try:
            status, headers, resp, sess = await call_upstream(tgt, model, body, stream)
        except Exception as e:  # transport failure
            last_err = f"{type(e).__name__}"
            if tgt == "local":
                S.local_fail_streak += 1
            log("model_call", requestId=rid, target=tgt, servedModel=model, reason=why,
                succeeded=False, error=last_err, latencyMs=int((time.time() - a0) * 1000))
            continue
        if status != 200:
            if resp is not None:
                try:
                    await resp.read()
                finally:
                    await sess.close()
            if tgt == "cloud" and status == 429:
                if not os.path.exists(SIMULATE_429_FILE):
                    S.cloud_limited_until = time.time() + RATE_LIMIT_COOLDOWN_S
            last_err = f"HTTP{status}"
            log("model_call", requestId=rid, target=tgt, servedModel=model, reason=why,
                succeeded=False, error=last_err, latencyMs=int((time.time() - a0) * 1000))
            continue

        # ---- success path: relay the response
        ok, err_note = True, None
        try:
            if stream:
                out = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                tail = b""
                try:
                    await out.prepare(request)
                    async for chunk in resp.content.iter_any():
                        tail = (tail + chunk)[-2048:]
                        await out.write(chunk)
                    await out.write_eof()
                except (ConnectionResetError, aiohttp.ClientConnectionResetError, asyncio.CancelledError):
                    ok, err_note = False, "client_disconnected"  # Hermes cancelled the stream
                if b'"error"' in tail and b"[DONE]" not in tail:
                    ok = False  # provider error inside a 200 stream
                result = out
            else:
                data = await resp.read()
                try:
                    j = json.loads(data)
                    ok = bool(j.get("choices"))
                except Exception:
                    ok = False
                result = web.Response(body=data, status=200, content_type="application/json")
        finally:
            await sess.close()
        ms = int((time.time() - a0) * 1000)
        log("model_call", requestId=rid, target=tgt, servedModel=model, reason=why,
            succeeded=ok, error=err_note, latencyMs=ms)
        S.counts[tgt] += 1
        log("route_result", requestId=rid, target=tgt, servedModel=model, reason=why,
            succeeded=ok, error=err_note, latencyMs=int((time.time() - t0) * 1000))
        return result

    S.counts["failed"] += 1
    log("route_result", requestId=rid, target=target, servedModel=None, reason=reason,
        succeeded=False, error=last_err, latencyMs=int((time.time() - t0) * 1000))
    return web.json_response({"error": {"message": f"all routes failed ({last_err})",
                                        "type": "upstream_error"}}, status=502)


async def models(_request):
    return web.json_response({"object": "list", "data": [
        {"id": "a3-router", "object": "model", "owned_by": "a3", "context_length": LOCAL_CONTEXT}]})


async def health(_request):
    return web.json_response({"ok": True, "localUp": S.local_up, "localModel": LOCAL_MODEL,
                              "localModelPresent": S.local_model_present,
                              "cloudModel": CLOUD_MODEL, "cloudRateLimited": cloud_rate_limited()[0],
                              "counts": S.counts, "uptimeS": int(time.time() - S.started)})


# ---------------------------------------------------------------- background loops
async def health_loop():
    last_state = None
    last_keepalive = 0.0
    while True:
        up, present, err = False, False, ""
        try:
            async with _socks_session(10) as s:
                async with s.get(f"{OLLAMA_URL}/api/tags") as r:
                    if r.status == 200:
                        tags = await r.json()
                        up = True
                        present = any(m.get("name") == LOCAL_MODEL or m.get("model") == LOCAL_MODEL
                                      for m in tags.get("models", []))
                    else:
                        err = f"HTTP{r.status}"
        except Exception as e:
            err = type(e).__name__
        S.local_up, S.local_model_present = up, present
        S.local_fail_streak = 0 if up else S.local_fail_streak + 1
        state = (up, present)
        if state != last_state:
            log("local_health", localUp=up, localModelPresent=present, model=LOCAL_MODEL,
                error=err or None, succeeded=up and present)
            last_state = state
        if up and present and time.time() - last_keepalive > KEEPALIVE_INTERVAL_S:
            try:  # keep Gemma loaded on the laptop (no prompt = load only)
                async with _socks_session(120) as s:
                    async with s.post(f"{OLLAMA_URL}/api/generate",
                                      json={"model": LOCAL_MODEL, "keep_alive": "30m"}) as r:
                        await r.read()
                last_keepalive = time.time()
            except Exception:
                pass
        await asyncio.sleep(HEALTH_INTERVAL_S)


async def heartbeat_loop():
    while True:
        log("heartbeat", uptimeS=int(time.time() - S.started), localUp=S.local_up,
            cloudRateLimited=cloud_rate_limited()[0], counts=dict(S.counts))
        await asyncio.sleep(HEARTBEAT_INTERVAL_S)


async def on_startup(app):
    app["bg"] = [asyncio.create_task(health_loop()), asyncio.create_task(heartbeat_loop())]
    log("router_start", localModel=LOCAL_MODEL, cloudModel=CLOUD_MODEL,
        backupCloudModel=CLOUD_BACKUP_MODEL, privatePolicy=PRIVATE_WHEN_LOCAL_DOWN,
        ollamaVia="socks5" if SOCKS_PROXY else "direct")


async def on_cleanup(app):
    for t in app["bg"]:
        t.cancel()
    log("router_stop", counts=S.counts)


def make_app() -> web.Application:
    app = web.Application(client_max_size=64 * 1024 * 1024)
    app.router.add_post("/v1/chat/completions", chat_completions)
    app.router.add_get("/v1/models", models)
    app.router.add_get("/health", health)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    if not CLOUD_API_KEY:
        print("WARNING: NVIDIA_API_KEY not set", file=sys.stderr)
    web.run_app(make_app(), host=LISTEN_HOST, port=LISTEN_PORT, print=None, access_log=None)
