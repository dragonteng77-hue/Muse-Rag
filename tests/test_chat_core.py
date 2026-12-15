import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import chat_core as C

class TestCore(unittest.TestCase):
    def test_text_and_csv(self):
        self.assertEqual(C.read_file("a.txt", "你好".encode())["chars"], 2)
        self.assertIn("1,2", C.read_file("a.csv", b"x,y\n1,2\n")["segments"][0][1])

    def test_corrupt_image_is_error_not_crash(self):
        self.assertEqual(C.read_file("a.png", b"not an image")["kind"], "error")

    def test_max_store_chars_is_per_file(self):
        r = C._result("text", [("a", "x" * 700_000), ("b", "y" * 700_000)])
        self.assertLessEqual(r["chars"], C.MAX_STORE_CHARS)

    def test_build_context_returns_sources(self):
        docs = [{"name": "doc.txt", "segments": [("內容", "貓喜歡魚。" * 200 + " PLC 控制馬達。" * 200)]}]
        ctx, used, total, sources = C.build_context(docs, "PLC 馬達", budget=2000)
        self.assertIn("PLC", ctx)
        self.assertEqual(used, len(sources))
        self.assertTrue(all(s["label"].startswith("doc.txt") for s in sources))

    def test_key_helpers(self):
        self.assertEqual(C.clean_api_key('  "gsk_abc" '), "gsk_abc")
        self.assertIsNone(C.validate_api_key_format("gsk_" + "a" * 30))
        self.assertIsNotNone(C.validate_api_key_format("hello"))
        self.assertNotIn("gsk_secret", C.redact_secrets("key=gsk_secret123"))

    def test_strip_think_and_speech(self):
        self.assertEqual("".join(C.strip_think(["<thi", "nk>x</think>答案"])), "答案")
        self.assertNotIn("**", C.speech_text("**粗體**"))

if __name__ == "__main__":
    unittest.main()

class TestModels(unittest.TestCase):
    def test_preferred_models_first(self):
        ordered = C.order_models(["minimaxai/minimax-m2.7", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"])
        self.assertEqual(ordered[0], "openai/gpt-oss-20b")

    def test_qwen38_is_vision(self):
        self.assertTrue(C.is_vision_model("qwen/qwen3.8-27b"))
        self.assertEqual(C.VISION_DEFAULT, "qwen/qwen3.8-27b")

class TestProviders(unittest.TestCase):
    def test_provider_table(self):
        self.assertEqual(C.PROVIDERS["groq"]["base_url"], "https://api.groq.com/openai/v1")
        self.assertEqual(C.PROVIDERS["gemini"]["vision_models"][0], "gemini-3.8-flash")
        self.assertIn("openrouter/free", C.PROVIDERS["openrouter"]["text_models"])

    def test_provider_key_validation(self):
        self.assertIsNone(C.validate_provider_key("groq", "gsk_" + "a" * 30))
        self.assertIsNotNone(C.validate_provider_key("groq", "AIza" + "a" * 35))
        self.assertIsNone(C.validate_provider_key("gemini", "AIza" + "a" * 35))
        self.assertIsNone(C.validate_provider_key("openrouter", "sk-or-v1-" + "a" * 30))
        self.assertNotIn("AIzaSecret12345678901234567890", C.redact_secrets("AIzaSecret12345678901234567890"))

    def test_provider_vision_models(self):
        self.assertEqual(C.provider_vision_models("gemini", []), ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3-flash-preview"])
        self.assertIn("nvidia/nemotron-3.5-super-vl:free",
                      C.provider_vision_models("openrouter", ["nvidia/nemotron-3.5-super-vl:free"]))

class TestMultiFixes(unittest.TestCase):
    def test_openrouter_headers_ascii(self):
        try:
            import openai  # noqa: F401
        except ImportError:
            self.skipTest("openai SDK not installed")
        llm = C.LLM("sk-or-v1-" + "a" * 30, provider="openrouter")
        headers = llm.client.default_headers
        for k, v in headers.items():
            k.encode("ascii"); v.encode("ascii")

    def test_gemini_oauth_token_rejected_with_hint(self):
        err = C.validate_provider_key("gemini", "ya29." + "a" * 40)
        self.assertIn("OAuth", err)
        self.assertIsNone(C.validate_provider_key("gemini", "AQ.Ab8RN6L" + "a" * 44))

    def test_openrouter_live_list_allowlisted(self):
        # 模擬 live list 混入新模型：預設順序不動，新模型不應成為預設
        pref = C.PROVIDERS["openrouter"]["text_models"]
        self.assertEqual(pref[0], "google/gemma-4-31b-it:free")
        self.assertNotIn("meta/muse-ember-1.1:free", C.OPENROUTER_KNOWN_FREE)

    def test_unicode_encode_error_friendly(self):
        self.assertIn("非 ASCII", C.friendly_error(UnicodeEncodeError("ascii", "中", 0, 1, "x")))

class TestGeminiAQKeys(unittest.TestCase):
    def test_aq_key_accepted(self):
        self.assertIsNone(C.validate_provider_key("gemini", "AQ.Ab8RN6L" + "a" * 44))
        self.assertIsNone(C.validate_provider_key("gemini", "AIza" + "a" * 35))

    def test_oauth_token_still_rejected(self):
        self.assertIn("OAuth", C.validate_provider_key("gemini", "ya29." + "a" * 40))

    def test_gemini_contents_conversion(self):
        system, contents = C._gemini_contents([
            {"role": "system", "content": "你是老師"},
            {"role": "user", "content": "你好"},
            {"role": "user", "content": [{"type": "text", "text": "看圖"},
                                          {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}]},
            {"role": "assistant", "content": "好的"},
        ])
        self.assertEqual(system, "你是老師")
        self.assertEqual(contents[0]["role"], "user")
        self.assertEqual(contents[1]["parts"][1]["inline_data"]["mime_type"], "image/jpeg")
        self.assertEqual(contents[2]["role"], "model")

    def test_gemini_llm_no_openai_client(self):
        llm = C.LLM("AQ.Ab8RN6L" + "a" * 44, provider="gemini")
        self.assertIsNone(llm.client)
        self.assertEqual(llm.api_key[:3], "AQ.")

    def test_gemini_stream_chinese_not_mojibake(self):
        # 亂碼回歸測試：Gemini SSE 回應不帶 charset 時，requests 預設用
        # ISO-8859-1 解碼，UTF-8 中文會變亂碼（2026-12-15 部署截圖）。
        # 修法是強制 r.encoding = "utf-8" 再讀行。
        import json
        from unittest.mock import patch
        payload = json.dumps({"candidates": [{"content": {"parts": [{"text": "重點一：資料結構"}]}}]},
                             ensure_ascii=False).encode("utf-8")

        class FakeResp:
            status_code = 200
            encoding = "ISO-8859-1"  # 模擬 requests 無 charset 時的預設值

            def iter_lines(self, decode_unicode=True):
                # 像 requests 一樣，用當下的 self.encoding 解碼
                yield "data: " + payload.decode(self.encoding)

        llm = C.LLM("AQ.Ab8RN6L" + "a" * 44, provider="gemini")
        with patch("requests.post", return_value=FakeResp()):
            out = "".join(llm._stream_gemini("gemini-3.8-flash",
                                             [{"role": "user", "content": "說重點"}], 1200, 0.4))
        self.assertEqual(out, "重點一：資料結構")

class TestModelFixes(unittest.TestCase):
    def test_gemini_3_flash_does_not_exist(self):
        # gemini-3-flash 在官方列表不存在（會 404），預設必須是實測可用的名字
        all_gemini = C.PROVIDERS["gemini"]["text_models"] + C.PROVIDERS["gemini"]["vision_models"]
        self.assertNotIn("gemini-3-flash", all_gemini)
        self.assertNotIn("gemini-3.5-flash", all_gemini)  # 3.5-flash 已棄用，會自動轉到 3.6-flash
        self.assertIn("gemini-3.8-flash", all_gemini)

    def test_openrouter_default_is_chat_model(self):
        # Nemotron Ultra 是推理模型，輸出額度常被思考吃光、回傳空白；預設改用直接回答的聊天模型
        self.assertEqual(C.PROVIDERS["openrouter"]["text_models"][0], "google/gemma-4-31b-it:free")

    def test_reasoning_model_budget_boost(self):
        try:
            import openai  # noqa: F401
        except ImportError:
            self.skipTest("openai SDK not installed")
        llm = C.LLM("sk-or-v1-" + "a" * 30, provider="openrouter")
        kw, _ = llm._kw("nvidia/nemotron-3-ultra-550b-a55b:free", [], 1200, 0.4, True)
        self.assertGreaterEqual(kw["max_completion_tokens"], 4096)

class TestProviderAwareErrors(unittest.TestCase):
    def _err(self, status):
        e = Exception("x")
        e.status_code = status
        return e

    def test_429_names_the_right_provider(self):
        self.assertTrue(C.friendly_error(self._err(429), provider="openrouter").startswith("OpenRouter"))
        self.assertIn("Gemini", C.friendly_error(self._err(429), provider="gemini"))
        self.assertIn("Groq", C.friendly_error(self._err(429), provider="groq"))

    def test_503_gemini_suggests_groq(self):
        self.assertIn("Groq", C.friendly_error(self._err(503), provider="gemini"))
