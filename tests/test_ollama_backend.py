from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from glow_independence.models import TaskSpec, WorkerRole
from glow_independence.ollama_backend import LocalOllamaBackend
from glow_independence.workers import ProviderUnavailable, Skill


class _Response:
    def __init__(self, value: dict) -> None:
        self.payload = json.dumps(value).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit: int) -> bytes:
        return self.payload[:limit]


def _task() -> TaskSpec:
    return TaskSpec(
        task_id="ollama-smoke",
        objective="Inspect synthetic input",
        bug_report="Synthetic fixture marker is present",
        repository_path="/tmp/synthetic",
        source_identity="synthetic-source",
        acceptance_criteria=("Report only the supplied marker",),
        allowed_paths=("src/",),
        validation_commands=(("/usr/bin/python3", "-m", "unittest"),),
        test_first_exception_reason="Synthetic read-only provider fixture.",
    )


def _skill() -> Skill:
    return Skill(
        skill_id="investigator",
        version="1",
        body="Inspect supplied facts; do not edit or execute.",
        digest="synthetic-skill-digest",
    )


class LocalOllamaBackendTests(unittest.TestCase):
    def test_only_loopback_http_endpoints_are_accepted(self):
        for endpoint in (
            "https://127.0.0.1:11434",
            "http://192.168.1.20:11434",
            "http://localhost.evil:11434",
            "http://user@localhost:11434",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaisesRegex(
                ValueError, "loopback"
            ):
                LocalOllamaBackend(model="llama3.1:8b", base_url=endpoint)

    def test_request_is_local_nonstreaming_json_without_tools(self):
        content = {
            "summary": "Found the supplied synthetic marker.",
            "evidence": [{"marker": "SYNTHETIC-17"}],
            "patch": None,
            "unresolved": [],
        }
        response = _Response({"done": True, "message": {"content": json.dumps(content)}})
        backend = LocalOllamaBackend(model="llama3.1:8b")
        with patch("glow_independence.ollama_backend.urlopen", return_value=response) as opened:
            result = backend.invoke(
                role=WorkerRole.INVESTIGATOR,
                task=_task(),
                skill=_skill(),
                context={"repository_context": {"marker": "SYNTHETIC-17"}},
            )

        request = opened.call_args.args[0]
        body = json.loads(request.data)
        self.assertEqual(request.full_url, "http://127.0.0.1:11434/api/chat")
        self.assertFalse(body["stream"])
        self.assertNotIn("tools", body)
        self.assertEqual(body["format"]["type"], "object")
        self.assertEqual(body["options"]["temperature"], 0)
        self.assertIn("SYNTHETIC-17", body["messages"][1]["content"])
        self.assertEqual(result["usage"], {"provider": "ollama-local", "model": "llama3.1:8b"})

    def test_investigator_cannot_return_a_patch(self):
        content = {
            "summary": "Attempted to return a patch.",
            "evidence": [],
            "patch": "diff --git a/a b/a",
            "unresolved": [],
        }
        backend = LocalOllamaBackend(model="llama3.1:8b")
        with patch(
            "glow_independence.ollama_backend.urlopen",
            return_value=_Response({"done": True, "message": {"content": json.dumps(content)}}),
        ):
            with self.assertRaisesRegex(ProviderUnavailable, "must not contain a patch"):
                backend.invoke(
                    role=WorkerRole.INVESTIGATOR,
                    task=_task(),
                    skill=_skill(),
                    context={},
                )

    def test_invalid_response_fails_closed_without_exposing_response_body(self):
        backend = LocalOllamaBackend(model="llama3.1:8b")
        with patch(
            "glow_independence.ollama_backend.urlopen",
            return_value=_Response({"done": True, "message": {"content": "not-json"}}),
        ):
            with self.assertRaisesRegex(ProviderUnavailable, "invalid structured response"):
                backend.invoke(
                    role=WorkerRole.INVESTIGATOR,
                    task=_task(),
                    skill=_skill(),
                    context={},
                )

    def test_missing_required_field_is_rejected(self):
        backend = LocalOllamaBackend(model="llama3.1:8b")
        content = {"summary": "missing patch", "evidence": [], "unresolved": []}
        with patch(
            "glow_independence.ollama_backend.urlopen",
            return_value=_Response({"done": True, "message": {"content": json.dumps(content)}}),
        ):
            with self.assertRaisesRegex(ProviderUnavailable, "invalid object shape"):
                backend.invoke(
                    role=WorkerRole.INVESTIGATOR,
                    task=_task(),
                    skill=_skill(),
                    context={},
                )

    def test_incomplete_response_is_rejected(self):
        backend = LocalOllamaBackend(model="llama3.1:8b")
        content = {
            "summary": "partial",
            "evidence": [],
            "patch": None,
            "unresolved": [],
        }
        with patch(
            "glow_independence.ollama_backend.urlopen",
            return_value=_Response({"done": False, "message": {"content": json.dumps(content)}}),
        ):
            with self.assertRaisesRegex(ProviderUnavailable, "invalid structured response"):
                backend.invoke(
                    role=WorkerRole.INVESTIGATOR,
                    task=_task(),
                    skill=_skill(),
                    context={},
                )


if __name__ == "__main__":
    unittest.main()
