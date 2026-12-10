import copy
import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import server
from storyboard import engine, library, multimodal_references, providers, references, schema

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_PNG = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aD1sAAAAASUVORK5CYII="
)


class MultimodalReferencesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.old_roots = (library.ROOT, providers.ROOT)
        self.addCleanup(self._restore_roots)
        library.ROOT = Path(self.temporary.name)
        providers.ROOT = Path(self.temporary.name)
        self.brief = json.loads((ROOT / "examples" / "rainy-classroom.json").read_text(encoding="utf-8"))
        self.doc = engine.generate({"brief": self.brief, "provider": "demo"})

    def _restore_roots(self):
        library.ROOT, providers.ROOT = self.old_roots

    def test_empty_situation_is_accepted_and_legacy_situation_still_validates(self):
        brief = copy.deepcopy(self.brief)
        brief["situation"] = ""
        schema.validate_brief(brief)
        generated = engine.generate({"brief": brief, "provider": "demo"})
        self.assertTrue(all(beat.strip() for beat in generated["story"]["beats"]))
        saved = library.save(generated)
        self.assertEqual(library.load(saved["id"])["brief"]["situation"], "")
        schema.validate_brief(self.brief)

    def test_draft_upload_validation_and_inheritance(self):
        with self.assertRaises(schema.ValidationError):
            multimodal_references.upload_draft({"name": "bad.txt", "data": "data:text/plain;base64,QQ=="})

        char_asset = multimodal_references.upload_draft({"name": "haru.png", "data": SAMPLE_PNG})
        bg_asset = multimodal_references.upload_draft({"name": "room.png", "data": SAMPLE_PNG})
        char_id = self.brief["characters"][0]["id"]
        refs = [
            {"id": char_asset["id"], "kind": "character", "character_id": char_id, "role": "outfit", "note": "네이비 카디건"},
            {"id": bg_asset["id"], "kind": "background", "target_name": "방과 후 교실", "note": ""},
        ]
        saved = library.save(self.doc)
        attached = multimodal_references.attach_to_board(saved["id"], refs, self.doc["brief"])
        self.assertEqual(len(attached), 2)
        loaded = references.load(saved["id"])
        self.assertEqual([r["kind"] for r in loaded], ["character", "background"])
        self.assertEqual(loaded[0]["character_id"], char_id)
        self.assertEqual(loaded[1]["target_name"], "방과 후 교실")

    def test_multimodal_payload_formats_all_providers(self):
        images = [{"label": "<Picture 1>", "description": "캐릭터 하루 (character_1) · 역할: appearance",
                   "mime": "image/png", "b64": "AAAA"}]
        ollama = multimodal_references._apply_multimodal_payload(
            "http://127.0.0.1:11434/api/chat",
            {"model": "gemma3", "messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}]},
            images,
        )
        self.assertEqual(ollama["messages"][1]["images"], ["AAAA"])

        chat = multimodal_references._apply_multimodal_payload(
            "https://api.openai.com/v1/chat/completions",
            {"model": "gpt-4o", "messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}]},
            images,
        )
        self.assertEqual(chat["messages"][1]["content"][2]["type"], "image_url")

        responses = multimodal_references._apply_multimodal_payload(
            "https://api.openai.com/v1/responses",
            {"model": "gpt-4o", "instructions": "sys", "input": "usr"},
            images,
        )
        self.assertEqual(responses["input"][0]["content"][2]["type"], "input_image")

        claude = multimodal_references._apply_multimodal_payload(
            "https://api.anthropic.com/v1/messages",
            {"model": "claude-sonnet", "system": "sys", "messages": [{"role": "user", "content": "usr"}]},
            images,
        )
        self.assertEqual(claude["messages"][0]["content"][1]["type"], "image")

    def test_single_call_hybrid_batch_and_japanese_proofread_isolation(self):
        char_asset = multimodal_references.upload_draft({"name": "haru.png", "data": SAMPLE_PNG})
        refs = [{"id": char_asset["id"], "kind": "character", "character_id": self.brief["characters"][0]["id"], "role": "appearance"}]
        story = copy.deepcopy(self.doc["story"])
        story["shots"][0]["dialogue"] = [
            {"speaker": self.brief["characters"][0]["id"], "text": "少し待って、話したいことがあるんだ。", "delivery": "静かに"}
        ]
        calls = []

        def fake_orig(provider, model, system, user, schema_def):
            payload = json.loads(user)
            calls.append({"task": payload.get("task"), "images": multimodal_references.ACTIVE_IMAGES.get(),
                          "has_refs": "reference_images" in payload})
            if payload.get("task") == "japanese_dialogue_proofread":
                return {"lines": [{"id": line["id"], "text": line["text"]} for line in payload["lines"]]}
            return copy.deepcopy(story)

        ref_token = multimodal_references.begin(refs, self.brief)
        try:
            with patch.object(multimodal_references, "_ORIGINAL_GENERATE_JSON", side_effect=fake_orig):
                engine.generate_response({"brief": self.brief, "provider": "openai", "model": "gpt-4o"})
        finally:
            multimodal_references.end(ref_token)

        self.assertEqual(len(calls), 2)
        self.assertEqual(len(calls[0]["images"]), 1)
        self.assertTrue(calls[0]["has_refs"])
        self.assertEqual(calls[1]["task"], "japanese_dialogue_proofread")
        self.assertIsNone(calls[1]["images"])
        self.assertFalse(calls[1]["has_refs"])

    def test_http_draft_upload_image_and_references_js_routes(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = httpd.server_port
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(conn.close)

        conn.request("GET", "/references.js", headers={"Host": f"127.0.0.1:{port}"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        resp.read()

        body = json.dumps({"name": "hero.png", "data": SAMPLE_PNG}).encode("utf-8")
        conn.request("POST", "/api/draft-references/upload", body=body,
                     headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        asset = json.loads(resp.read())["asset"]

        conn.request("GET", f"/api/draft-references/image/{asset['id']}", headers={"Host": f"127.0.0.1:{port}"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("Content-Type"), "image/png")
        self.assertTrue(resp.read().startswith(b"\x89PNG\r\n\x1a\n"))
