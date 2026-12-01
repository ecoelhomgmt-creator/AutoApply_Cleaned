import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from app import llm


SCHEMA = {"type": "object", "properties": {"score": {"type": "integer"}},
          "required": ["score"], "additionalProperties": False}


class BackendTest(unittest.TestCase):
    def test_codex_defaults_and_validates_schema(self):
        calls = []

        def run(args, **kw):
            calls.append((args, kw))
            Path(args[args.index("--output-last-message") + 1]).write_text(
                '{"score": 7}', encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, "", "")

        with patch.dict(os.environ, {}, clear=True), \
                patch.object(llm.shutil, "which", return_value="codex.cmd"), \
                patch.object(llm.subprocess, "run", side_effect=run):
            self.assertEqual(llm.json_call("rules", "job", SCHEMA, purpose="match"), {"score": 7})
            args, kw = calls[0]
            self.assertNotIn("--model", args)
            self.assertIn("--output-schema", args)
            self.assertIn("--ephemeral", args)
            self.assertIn("read-only", args)
            self.assertIn("job", kw["input"])

            self.assertEqual(llm.json_call("rules", "job", SCHEMA), {"score": 7})
            self.assertNotIn("--model", calls[1][0])

    def test_invalid_json_shape_is_rejected(self):
        with patch.object(llm, "_call", return_value='{"score": "seven"}'):
            with self.assertRaises(llm.LLMError):
                llm.json_call("", "", SCHEMA)

    def test_missing_cli_has_actionable_error(self):
        with patch.object(llm, "executable", return_value=None):
            with self.assertRaisesRegex(llm.LLMUnavailable, "Codex CLI not found"):
                llm.json_call("", "", SCHEMA)

    def test_codex_models_can_be_overridden_per_task(self):
        with patch.dict(os.environ, {
                                  "AUTOAPPLY_MATCH_MODEL": "match-override",
                                  "AUTOAPPLY_WRITING_MODEL": "writing-override"}, clear=True):
            self.assertEqual(llm.model_for("match"), "match-override")
            self.assertEqual(llm.model_for("writing"), "writing-override")

    def test_settings_model_wins_over_env(self):
        with patch.dict(os.environ, {
                                  "AUTOAPPLY_WRITING_MODEL": "env-model"}, clear=True),                 patch.object(llm, "_setting", side_effect=lambda k: "gpt-7" if k == "writing_model" else ""):
            self.assertEqual(llm.model_for("writing"), "gpt-7")
            self.assertIsNone(llm.model_for("match"))

    def test_answer_model_falls_back_to_writing_model(self):
        with patch.dict(os.environ, {}, clear=True):
            with patch.object(llm, "_setting", side_effect=lambda k: ""):
                self.assertIsNone(llm.model_for("answers"))
            with patch.object(llm, "_setting", side_effect=lambda k: "gpt-6-luna" if k == "answer_model" else ""):
                self.assertEqual(llm.model_for("answers"), "gpt-6-luna")
                self.assertIsNone(llm.model_for("writing"))

    def test_codex_login_failure_stops_after_one_attempt(self):
        with patch.object(llm, "executable", return_value="codex"), \
                patch.object(llm, "_codex_call", side_effect=llm.LLMUnavailable("login required")) as invoke:
            with self.assertRaises(llm.LLMUnavailable):
                llm.json_call("", "", SCHEMA)
            invoke.assert_called_once()


class ClaudeBackendTest(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"AUTOAPPLY_MODEL_BACKEND": "claude"}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_claude_routes_all_tasks_without_codex(self):
        with patch.object(llm, "claude_executable", return_value="claude"), \
                patch.object(llm, "_run_cli", return_value=json.dumps({
                    "is_error": False, "structured_output": {"score": 8}})) as run, \
                patch.object(llm, "_codex_call") as codex:
            for purpose in ("match", "writing", "answers"):
                self.assertEqual(llm.json_call("rules", "fictional job", SCHEMA,
                                              purpose=purpose), {"score": 8})
            args, prompt, kind = run.call_args.args
            self.assertEqual(kind, "claude")
            self.assertEqual(args[args.index("--tools") + 1], "")
            self.assertIn("--strict-mcp-config", args)
            self.assertIn("--no-session-persistence", args)
            self.assertIn("--json-schema", args)
            codex.assert_not_called()

    def test_claude_vision_prompt_contains_image(self):
        with patch.object(llm, "claude_executable", return_value="claude"), \
                patch.object(llm, "_run_cli", return_value='{"result":"done"}') as run:
            self.assertEqual(llm._claude_call("locate", None, "low", None, b"png"), "done")
        args, prompt, _ = run.call_args.args
        self.assertEqual(args[args.index("--input-format") + 1], "stream-json")
        content = json.loads(prompt)["message"]["content"]
        self.assertEqual(content[1]["source"]["media_type"], "image/png")

    def test_claude_schema_errors_and_empty_answers_are_rejected(self):
        for envelope in ('{"structured_output":{"score":"bad"}}', '{"result":""}', '[]'):
            with self.subTest(envelope=envelope), \
                    patch.object(llm, "claude_executable", return_value="claude"), \
                    patch.object(llm, "_run_cli", return_value=envelope):
                with self.assertRaises(llm.LLMError):
                    llm.json_call("", "", SCHEMA)

    def test_claude_login_error_never_falls_back(self):
        with patch.object(llm, "claude_executable", return_value="claude"), \
                patch.object(llm, "_run_cli", return_value='{"is_error":true,"result":"not logged in"}'), \
                patch.object(llm, "_codex_call") as codex:
            with self.assertRaises(llm.LLMUnavailable):
                llm.json_call("", "", SCHEMA)
            codex.assert_not_called()

    def test_direct_api_backend_is_rejected(self):
        with patch.dict(os.environ, {"AUTOAPPLY_MODEL_BACKEND": "api"}):
            with self.assertRaisesRegex(llm.LLMUnavailable, "must be codex or claude"):
                llm.json_call("", "", SCHEMA)
