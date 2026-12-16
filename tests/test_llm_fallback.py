"""Testy záložného reťazca LLM poskytovateľov (bez reálnych API volaní)."""

import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from openai import APIStatusError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ai_podcast_generator as gen  # noqa: E402

LONG_SCRIPT = "NAZOV: Ep. 99: Test\n\n" + " ".join(["slovo"] * 2500)


def status_error(code: int, body: str = '{"error":"x"}') -> APIStatusError:
    req = httpx.Request("POST", "https://example.test/chat/completions")
    resp = httpx.Response(code, request=req, text=body)
    return APIStatusError(f"Error code: {code}", response=resp, body=None)


def completion(text: str):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


PROVIDERS = [
    {"name": "Gemini", "base_url": "https://g.test", "api_key": "k1",
     "models": ["gemini-2.5-flash", "gemini-2.5-flash-lite"]},
    {"name": "OpenRouter", "base_url": "https://o.test", "api_key": "k2",
     "models": ["free-model"]},
]


class FakeOpenAI:
    """Vracia/vyhadzuje vopred pripravené výsledky podľa (base_url, model)."""
    script: dict = {}
    calls: list = []

    def __init__(self, api_key, base_url, **kw):
        self.base_url = base_url
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, model, **kw):
        FakeOpenAI.calls.append(model)
        outcome = FakeOpenAI.script[model]
        if isinstance(outcome, list):
            outcome = outcome.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return completion(outcome)


class CallLLMTests(unittest.TestCase):
    def setUp(self):
        FakeOpenAI.calls = []
        self.patch = mock.patch.object(gen, "OpenAI", FakeOpenAI)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.validate = lambda t: gen.parse_script_output(t, 99)

    def run_llm(self):
        return gen.call_llm("prompt", validate=self.validate,
                            providers=PROVIDERS, retry_delays=(0,))

    def test_402_on_gemini_falls_back_to_next_model(self):
        FakeOpenAI.script = {
            "gemini-2.5-flash": status_error(402),
            "gemini-2.5-flash-lite": LONG_SCRIPT,
        }
        text, used = self.run_llm()
        self.assertEqual(used, "Gemini/gemini-2.5-flash-lite")
        self.assertEqual(FakeOpenAI.calls, ["gemini-2.5-flash", "gemini-2.5-flash-lite"])

    def test_all_gemini_402_falls_back_to_openrouter(self):
        FakeOpenAI.script = {
            "gemini-2.5-flash": status_error(402),
            "gemini-2.5-flash-lite": status_error(402),
            "free-model": LONG_SCRIPT,
        }
        _, used = self.run_llm()
        self.assertEqual(used, "OpenRouter/free-model")

    def test_429_is_retried_on_same_model(self):
        FakeOpenAI.script = {"gemini-2.5-flash": [status_error(429), LONG_SCRIPT]}
        _, used = self.run_llm()
        self.assertEqual(used, "Gemini/gemini-2.5-flash")
        self.assertEqual(FakeOpenAI.calls, ["gemini-2.5-flash", "gemini-2.5-flash"])

    def test_402_is_not_retried(self):
        FakeOpenAI.script = {
            "gemini-2.5-flash": status_error(402),
            "gemini-2.5-flash-lite": LONG_SCRIPT,
        }
        self.run_llm()
        self.assertEqual(FakeOpenAI.calls.count("gemini-2.5-flash"), 1)

    def test_short_script_tries_next_model(self):
        FakeOpenAI.script = {
            "gemini-2.5-flash": "NAZOV: Ep. 99: Krátke\n\nkrátky text",
            "gemini-2.5-flash-lite": LONG_SCRIPT,
        }
        _, used = self.run_llm()
        self.assertEqual(used, "Gemini/gemini-2.5-flash-lite")

    def test_all_fail_raises_with_every_error(self):
        FakeOpenAI.script = {
            "gemini-2.5-flash": status_error(402, "credits depleted"),
            "gemini-2.5-flash-lite": status_error(404),
            "free-model": [status_error(503), status_error(503)],
        }
        with self.assertRaises(gen.LLMError) as ctx:
            self.run_llm()
        msg = str(ctx.exception)
        self.assertIn("HTTP 402 credits depleted", msg)
        self.assertIn("HTTP 404", msg)
        self.assertIn("OpenRouter/free-model", msg)

    def test_no_keys_raises(self):
        with self.assertRaises(EnvironmentError):
            gen.call_llm("p", providers=[])


class ClaudeCodeTests(unittest.TestCase):
    CLAUDE = {"name": "Claude", "kind": "claude_code", "bin": "claude", "models": ["sonnet"]}

    def test_claude_first_then_gemini_on_failure(self):
        FakeOpenAI.calls = []
        FakeOpenAI.script = {"gemini-2.5-flash": LONG_SCRIPT}
        with mock.patch.object(gen, "OpenAI", FakeOpenAI), \
             mock.patch.object(gen, "claude_code_complete",
                               side_effect=gen.ClaudeCodeError("limit")) as cc:
            _, used = gen.call_llm("p", validate=lambda t: gen.parse_script_output(t, 1),
                                   providers=[self.CLAUDE, PROVIDERS[0]], retry_delays=(0,))
        self.assertEqual(cc.call_count, 2)  # pôvodný pokus + 1 opakovanie
        self.assertEqual(used, "Gemini/gemini-2.5-flash")

    def test_claude_success(self):
        with mock.patch.object(gen, "claude_code_complete", return_value=LONG_SCRIPT):
            _, used = gen.call_llm("p", providers=[self.CLAUDE], retry_delays=())
        self.assertEqual(used, "Claude/sonnet")

    def test_cli_json_error_raises(self):
        proc = SimpleNamespace(returncode=1, stderr="",
                               stdout='{"is_error": true, "result": "usage limit reached"}')
        with mock.patch.object(gen.subprocess, "run", return_value=proc):
            with self.assertRaises(gen.ClaudeCodeError) as ctx:
                gen.claude_code_complete("claude", "sonnet", "p")
        self.assertIn("usage limit", str(ctx.exception))

    def test_provider_added_only_with_token_and_binary(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "t", "GEMINI_API_KEY": "g"},
                             clear=True), \
             mock.patch.object(gen.shutil, "which", return_value="/usr/bin/claude"):
            self.assertEqual([p["name"] for p in gen.get_llm_providers()], ["Claude", "Gemini"])
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "t"}, clear=True), \
             mock.patch.object(gen.shutil, "which", return_value=None):
            self.assertEqual(gen.get_llm_providers(), [])


class ProvidersTests(unittest.TestCase):
    def test_only_configured_providers_are_used(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "g"}, clear=True):
            names = [p["name"] for p in gen.get_llm_providers()]
        self.assertEqual(names, ["Gemini"])

    def test_openrouter_models_env_override_skips_discovery(self):
        env = {"OPENROUTER_API_KEY": "o", "OPENROUTER_MODELS": "a:free, b:free"}
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(gen, "discover_openrouter_free_models") as disc:
            provs = gen.get_llm_providers()
        disc.assert_not_called()
        self.assertEqual(provs[0]["models"], ["a:free", "b:free"])

    def test_discovery_filters_and_ranks_free_models(self):
        data = {"data": [
            {"id": "paid/model", "context_length": 128000},
            {"id": "tiny/model:free", "context_length": 8000},
            {"id": "other/thing:free", "context_length": 64000},
            {"id": "google/gemma-x:free", "context_length": 64000},
            {"id": "liquid/lfm-3-1.7b:free", "context_length": 64000},
            {"id": "cohere/north-mini-code:free", "context_length": 64000},
            {"id": "short/out:free", "context_length": 64000,
             "top_provider": {"max_completion_tokens": 8192}},
        ]}
        resp = mock.Mock(json=lambda: data, raise_for_status=lambda: None)
        with mock.patch.object(gen.httpx, "get", return_value=resp):
            self.assertEqual(gen.discover_openrouter_free_models(),
                             ["google/gemma-x:free", "other/thing:free"])

    def test_discovery_failure_returns_empty(self):
        with mock.patch.object(gen.httpx, "get", side_effect=httpx.ConnectError("down")):
            self.assertEqual(gen.discover_openrouter_free_models(), [])


class ParseTests(unittest.TestCase):
    def test_title_number_comes_from_code(self):
        title, script = gen.parse_script_output(
            "NAZOV: Ep. 3: Brusel reguluje\n\n" + " ".join(["a"] * 2100), 42)
        self.assertEqual(title, "Ep. 42: Brusel reguluje")
        self.assertFalse(script.startswith("NAZOV"))

    def test_english_sentence_is_rejected(self):
        text = ("NAZOV: Ep. 1: X\n\n" + " ".join(["slovo"] * 2100)
                + ". Whether you are commuting to work or just relaxing, this is for you.")
        with self.assertRaises(ValueError):
            gen.parse_script_output(text, 1)


class LanguageTests(unittest.TestCase):
    def test_english_terms_in_slovak_are_allowed(self):
        text = ("OpenAI vydal nový update pre ChatGPT a na GitHube sú nové benchmarky. "
                "To je to, čo my potrebujeme pri fine-tuningu a open source modeloch.")
        self.assertEqual(gen.find_english_sentences(text), [])

    def test_whole_english_sentence_found(self):
        text = "Ahojte. Whether you are commuting to work, this is the show for you."
        self.assertEqual(len(gen.find_english_sentences(text)), 1)

    def test_date_in_slovak(self):
        from datetime import datetime
        d = datetime(2026, 12, 15, tzinfo=gen.LOCAL_TZ)
        self.assertEqual(gen.get_today_sk(d), "utorok 15. decembra 2026")


class SelectionTests(unittest.TestCase):
    def art(self, title, source="S", weight=0):
        a = {"title": title, "summary": "", "url": title, "source": source}
        a["score"] = gen.score_article(a, weight)
        return a

    def test_technical_beats_legal(self):
        tech = self.art("New open-weight model tops coding benchmark")
        legal = self.art("Judge rules in copyright lawsuit against AI firm")
        self.assertGreater(tech["score"], legal["score"])
        self.assertEqual(gen.select_articles([legal, tech], 1), [tech])

    def test_max_per_source(self):
        arts = [self.art(f"New model release {i}", source="Blog") for i in range(4)]
        arts.append(self.art("Other source item", source="Other"))
        chosen = gen.select_articles(arts, 5, max_per_source=2)
        self.assertEqual([a["source"] for a in chosen].count("Blog"), 2)
        self.assertEqual(len(chosen), 3)

    def test_min_score(self):
        weak = self.art("Something happened")
        self.assertEqual(gen.select_articles([weak], 3, min_score=3), [])

    def test_ai_topic_filter(self):
        self.assertTrue(gen.AI_TOPIC_RE.search("Google spúšťa Gemini Agent"))
        self.assertTrue(gen.AI_TOPIC_RE.search("Umelá inteligencia v školách"))
        self.assertFalse(gen.AI_TOPIC_RE.search("HONOR prinesie nové hodinky"))


class ProofreadTests(unittest.TestCase):
    SCRIPT = " ".join(["slovo"] * 1000)

    def test_returns_corrected_text(self):
        fixed = " ".join(["opravené"] * 1000)
        with mock.patch.object(gen, "call_llm",
                               side_effect=lambda p, validate: (validate(fixed), (fixed, "G/m"))[1]):
            self.assertEqual(gen.proofread_script(self.SCRIPT), fixed)

    def test_truncated_correction_is_rejected(self):
        short = " ".join(["slovo"] * 500)
        def fake(prompt, validate):
            validate(short)
        with mock.patch.object(gen, "call_llm", side_effect=fake):
            with self.assertRaises(ValueError):
                gen.proofread_script(self.SCRIPT)

    def test_llm_failure_keeps_original(self):
        with mock.patch.object(gen, "call_llm", side_effect=gen.LLMError("down")):
            self.assertEqual(gen.proofread_script(self.SCRIPT), self.SCRIPT)


if __name__ == "__main__":
    unittest.main()
