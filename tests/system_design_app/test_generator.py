import json
from types import SimpleNamespace

import httpx
import pytest
from google.genai import errors

from system_design_app import generator
from system_design_app.generator import GenerationError, generate_entries

VALID = json.dumps(
    [
        {
            "type": "fact",
            "text": "new fact",
            "source_url": "https://example.com",
            "source_excerpt": "excerpt",
        },
        {
            "type": "quiz",
            "question": "q?",
            "answer": "a.",
            "source_url": "https://example.com",
            "source_excerpt": "excerpt",
        },
    ]
)


class _FakeModels:
    """Scripted responses: each item is either a text payload or an exception.
    Records the model name of every call."""

    def __init__(self, script: list) -> None:
        self._script = list(script)
        self.calls: list[str] = []

    def generate_content(self, **kwargs):
        self.calls.append(kwargs["model"])
        item = self._script.pop(0) if self._script else VALID
        if isinstance(item, Exception):
            raise item
        reason = SimpleNamespace(name="STOP" if item == VALID else "MAX_TOKENS")
        return SimpleNamespace(
            text=item, candidates=[SimpleNamespace(finish_reason=reason)]
        )


class _FakeClient:
    def __init__(self, models: _FakeModels) -> None:
        self.models = models


def _patch_client(monkeypatch, models: _FakeModels) -> None:
    monkeypatch.setattr(generator.genai, "Client", lambda **kwargs: _FakeClient(models))


def _err(code: int, message: str = "boom") -> errors.APIError:
    cls = errors.ServerError if code >= 500 else errors.ClientError
    return cls(code=code, response_json={"error": {"code": code, "message": message}})


def _gen(**overrides):
    kwargs = {
        "api_key": "test-key",
        "model": "gemini-flash-latest",
        "count": 2,
        "existing_entries": [],
        "start_id": 10,
        "fallback_model": "gemini-flash-lite-latest",
        "sleep": lambda s: None,
    }
    kwargs.update(overrides)
    return generate_entries(**kwargs)


def test_generate_entries_parses_valid_response(monkeypatch):
    models = _FakeModels([VALID])
    _patch_client(monkeypatch, models)

    entries = _gen()

    assert [e.id for e in entries] == [10, 11]
    assert entries[0].type == "fact" and entries[1].type == "quiz"
    assert models.calls == ["gemini-flash-latest"]


def test_generate_entries_skips_malformed_items(monkeypatch):
    payload = json.dumps(
        [
            {"type": "fact", "source_url": "u", "source_excerpt": "e"},  # missing text
            {
                "type": "fact",
                "text": "ok",
                "source_url": "https://example.com",
                "source_excerpt": "excerpt",
            },
        ]
    )
    _patch_client(monkeypatch, _FakeModels([payload]))

    entries = _gen()

    assert len(entries) == 1 and entries[0].text == "ok"


# A reply cut off mid-string, as on 13 Dec 2026: starts like JSON, does not parse.
TRUNCATED = VALID[:60]
UNUSABLE = [
    pytest.param(TRUNCATED, id="invalid-json"),
    pytest.param(json.dumps({"a": 1}), id="not-a-list"),
    pytest.param(json.dumps([{"type": "fact"}]), id="no-valid-entries"),
    pytest.param(json.dumps(["just a string"]), id="items-not-objects"),
    pytest.param("", id="empty"),
]


@pytest.mark.parametrize("bad", UNUSABLE)
def test_unusable_reply_is_retried_on_the_same_model(monkeypatch, bad):
    slept: list[float] = []
    models = _FakeModels([bad, VALID])
    _patch_client(monkeypatch, models)

    entries = _gen(sleep=slept.append)

    assert [e.id for e in entries] == [10, 11]
    assert models.calls == ["gemini-flash-latest"] * 2
    assert slept == [10.0]


def test_unusable_replies_fall_back_to_second_model(monkeypatch):
    models = _FakeModels([TRUNCATED] * 3 + [VALID])
    _patch_client(monkeypatch, models)

    entries = _gen(max_attempts=3)

    assert len(entries) == 2
    assert models.calls == ["gemini-flash-latest"] * 3 + ["gemini-flash-lite-latest"]


@pytest.mark.parametrize("bad", UNUSABLE)
def test_unusable_reply_from_every_model_raises(monkeypatch, bad):
    models = _FakeModels([bad] * 6)
    _patch_client(monkeypatch, models)

    with pytest.raises(GenerationError) as exc:
        _gen(max_attempts=3)

    assert len(models.calls) == 6
    assert "every model" in str(exc.value)


def test_invalid_json_error_says_where_it_broke(monkeypatch, caplog):
    _patch_client(monkeypatch, _FakeModels([TRUNCATED] * 2))

    with caplog.at_level("WARNING"), pytest.raises(GenerationError) as exc:
        _gen(max_attempts=1)

    assert "invalid JSON" in str(exc.value) and "finish_reason=MAX_TOKENS" in str(
        exc.value
    )
    # The log carries the text around the failure, not just the healthy start.
    assert TRUNCATED[-20:] in caplog.text


def test_timeout_is_retried_then_falls_back(monkeypatch):
    models = _FakeModels([httpx.ReadTimeout("timed out")] * 3 + [VALID])
    _patch_client(monkeypatch, models)

    entries = _gen(max_attempts=3)

    assert len(entries) == 2
    assert models.calls == ["gemini-flash-latest"] * 3 + ["gemini-flash-lite-latest"]


def _fact(text: str, excerpt: str = "excerpt") -> dict:
    return {
        "type": "fact",
        "text": text,
        "source_url": "https://example.com",
        "source_excerpt": excerpt,
    }


def test_runaway_field_is_skipped_and_the_rest_kept(monkeypatch):
    runaway = _fact("ok", excerpt="word " * 1000)
    _patch_client(monkeypatch, _FakeModels([json.dumps([runaway, _fact("kept")])]))

    entries = _gen()

    assert [e.text for e in entries] == ["kept"]


def test_reply_that_is_only_a_runaway_entry_is_retried(monkeypatch):
    runaway = json.dumps([_fact("ok", excerpt="word " * 1000)])
    models = _FakeModels([runaway, VALID])
    _patch_client(monkeypatch, models)

    entries = _gen()

    assert len(entries) == 2
    assert models.calls == ["gemini-flash-latest"] * 2


def test_field_at_the_length_limit_is_accepted(monkeypatch):
    longest = _fact("x" * generator.MAX_FIELD_CHARS)
    _patch_client(monkeypatch, _FakeModels([json.dumps([longest])]))

    assert len(_gen()) == 1


def test_retries_transient_503_then_succeeds(monkeypatch):
    slept: list[float] = []
    models = _FakeModels([_err(503, "high demand"), _err(503, "high demand"), VALID])
    _patch_client(monkeypatch, models)

    entries = _gen(sleep=slept.append)

    assert len(entries) == 2
    assert models.calls == ["gemini-flash-latest"] * 3
    assert slept == [10.0, 20.0]  # backoff between the two failures


def test_falls_back_to_second_model_after_exhausting_retries(monkeypatch):
    models = _FakeModels([_err(503)] * 3 + [VALID])
    _patch_client(monkeypatch, models)

    entries = _gen(max_attempts=3)

    assert len(entries) == 2
    assert models.calls == ["gemini-flash-latest"] * 3 + ["gemini-flash-lite-latest"]


def test_daily_quota_switches_model_without_retrying(monkeypatch):
    quota = _err(
        429, "Quota exceeded ... GenerateRequestsPerDayPerProjectPerModel-FreeTier"
    )
    models = _FakeModels([quota, VALID])
    _patch_client(monkeypatch, models)

    _gen()

    assert models.calls == ["gemini-flash-latest", "gemini-flash-lite-latest"]


def test_unknown_model_404_switches_model(monkeypatch):
    models = _FakeModels([_err(404, "not found"), VALID])
    _patch_client(monkeypatch, models)

    _gen()

    assert models.calls == ["gemini-flash-latest", "gemini-flash-lite-latest"]


def test_every_model_failing_raises_with_all_failures_listed(monkeypatch):
    models = _FakeModels([_err(503)] * 6)
    _patch_client(monkeypatch, models)

    with pytest.raises(GenerationError) as exc:
        _gen(max_attempts=3)

    assert models.calls.count("gemini-flash-latest") == 3
    assert models.calls.count("gemini-flash-lite-latest") == 3
    assert "every model" in str(exc.value) and "503" in str(exc.value)


def test_non_retryable_client_error_raises_immediately(monkeypatch):
    models = _FakeModels([_err(400, "credit balance too low")])
    _patch_client(monkeypatch, models)

    with pytest.raises(GenerationError):
        _gen()

    assert models.calls == ["gemini-flash-latest"]


def test_no_fallback_when_same_as_primary(monkeypatch):
    models = _FakeModels([_err(503)] * 2)
    _patch_client(monkeypatch, models)

    with pytest.raises(GenerationError):
        _gen(fallback_model="gemini-flash-latest", max_attempts=2)

    assert models.calls == ["gemini-flash-latest"] * 2
