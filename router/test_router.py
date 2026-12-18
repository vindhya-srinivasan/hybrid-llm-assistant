"""Router tests against mock Ollama + mock NIM servers (no network, no keys).

Run:  python -m unittest router/test_router.py   (needs aiohttp, aiohttp-socks)
Covers the four video requests, the held policy, simulated 429 fallback,
cloud-error fallback to the backup model, and streaming relay.
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

FLAG = tempfile.mktemp()
os.environ.update({"OLLAMA_SOCKS_PROXY": "", "SIMULATE_429_FILE": FLAG,
                   "NVIDIA_API_KEY": "test", "LOCAL_MODEL": "gemma4-a3:e2b"})
sys.path.insert(0, os.path.dirname(__file__))
import a3_router as router  # noqa: E402


class Upstreams:
    def __init__(self):
        self.calls = []
        self.cloud_status = {}  # model -> forced status

    def ollama_app(self):
        app = web.Application()

        async def tags(_):
            return web.json_response({"models": [{"name": "gemma4-a3:e2b"}]})

        async def chat(req):
            b = await req.json()
            self.calls.append(("local", b["model"], b.get("reasoning_effort")))
            if b.get("stream"):
                r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                await r.prepare(req)
                await r.write(b'data: {"choices":[{"delta":{"content":"108"}}]}\n\ndata: [DONE]\n\n')
                return r
            return web.json_response({"choices": [{"message": {"role": "assistant", "content": "108"}}]})

        app.router.add_get("/api/tags", tags)
        app.router.add_post("/v1/chat/completions", chat)
        app.router.add_post("/api/generate", lambda r: web.json_response({}))
        return app

    def cloud_app(self):
        app = web.Application()

        async def chat(req):
            b = await req.json()
            self.calls.append(("cloud", b["model"], None))
            st = self.cloud_status.get(b["model"], 200)
            if st != 200:
                return web.json_response({"error": "x"}, status=st)
            return web.json_response({"choices": [{"message": {"role": "assistant", "content": "cloud"}}]})

        app.router.add_post("/chat/completions", chat)
        return app


def msg(text, stream=False):
    return {"model": "a3-router", "stream": stream,
            "messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": text}]}


class RouterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.up = Upstreams()
        self.ollama = TestServer(self.up.ollama_app()); await self.ollama.start_server()
        self.cloud = TestServer(self.up.cloud_app()); await self.cloud.start_server()
        router.OLLAMA_URL = str(self.ollama.make_url("")).rstrip("/")
        router.CLOUD_URL = str(self.cloud.make_url("")).rstrip("/")
        router.S.local_up = True
        router.S.local_model_present = True
        router.S.cloud_limited_until = 0
        app = web.Application()
        app.router.add_post("/v1/chat/completions", router.chat_completions)
        self.client = TestClient(TestServer(app)); await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close(); await self.ollama.close(); await self.cloud.close()
        if os.path.exists(FLAG):
            os.remove(FLAG)

    async def post(self, body):
        r = await self.client.post("/v1/chat/completions", json=body)
        return r.status, await r.text()

    async def test_1_simple_goes_local_with_thinking_off(self):
        st, _ = await self.post(msg("What is 12 times 9?"))
        self.assertEqual(st, 200)
        self.assertEqual(self.up.calls, [("local", "gemma4-a3:e2b", "none")])

    async def test_2_reasoning_goes_cloud(self):
        await self.post(msg("Explain step by step why the sky is blue."))
        self.assertEqual(self.up.calls[0][0], "cloud")

    async def test_3_private_held_when_local_down(self):
        router.S.local_up = False
        st, text = await self.post(msg("This is confidential: remind me my locker code is on a sticky note."))
        self.assertEqual(st, 200)
        self.assertIn("Held", text)
        self.assertEqual(self.up.calls, [])  # sent to no model

    async def test_4_private_local_when_up(self):
        await self.post(msg('This is confidential: say "back online" in three words.'))
        self.assertEqual(self.up.calls[0][0], "local")

    async def test_simulated_429_falls_back_local(self):
        open(FLAG, "w").close()
        await self.post(msg("Please compare these two plans for me."))
        self.assertEqual(self.up.calls[0][0], "local")

    async def test_cloud_error_uses_backup_model(self):
        self.up.cloud_status[router.CLOUD_MODEL] = 404
        st, _ = await self.post(msg("Explain why tides happen"))
        self.assertEqual(st, 200)
        self.assertEqual([c[1] for c in self.up.calls], [router.CLOUD_MODEL, router.CLOUD_BACKUP_MODEL])

    async def test_simple_local_down_goes_cloud(self):
        router.S.local_up = False
        await self.post(msg("hi"))
        self.assertEqual(self.up.calls[0][0], "cloud")

    async def test_memory_write_goes_cloud(self):
        await self.post(msg("Remember this for later: my gym buddy is Riley."))
        self.assertEqual(self.up.calls[0][0], "cloud")

    async def test_email_action_goes_cloud(self):
        await self.post(msg("Send an email to Jordan saying hi."))
        self.assertEqual(self.up.calls[0][0], "cloud")

    async def test_email_question_stays_local(self):
        await self.post(msg("How many unread emails do I have?"))
        self.assertEqual(self.up.calls[0][0], "local")

    async def test_streaming_relay(self):
        st, text = await self.post(msg("What is 12 times 9?", stream=True))
        self.assertEqual(st, 200)
        self.assertIn("108", text)

    async def test_private_never_falls_back_to_cloud(self):
        router.OLLAMA_URL = "http://127.0.0.1:9"  # local "up" per health but unreachable
        st, _ = await self.post(msg("my bank password hint, keep it private"))
        self.assertEqual(st, 502)
        self.assertTrue(all(c[0] != "cloud" for c in self.up.calls))


if __name__ == "__main__":
    unittest.main()
