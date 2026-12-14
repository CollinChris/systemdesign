"""Generates new content-bank entries via the Gemini API when the bank runs low.

Resilience matters more than cleverness here: the app gets one shot per day,
and for five weeks a single 503 on the wrong day meant the bank never grew.
So each call retries transient errors with backoff, then falls back to a
second model (free-tier quotas are per model), and only then gives up.

A 200 is not success either. On 13 Dec 2026 the primary model answered 200
with JSON that did not parse, and because parsing happened after the retry
loop that one bad reply ended the day's top-up. Unusable output (bad JSON,
wrong shape, no valid entries) and transport errors such as timeouts are now
failed attempts like any other: retried, then handed to the fallback model.

Asking for schema-constrained output (response_schema) was tried as part of
that fix and dropped: in live testing it produced the runaway reply that
MAX_FIELD_CHARS now guards against, and plain JSON mode did not.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable

import httpx
from google import genai
from google.genai import errors, types

from system_design_app.models import Entry

logger = logging.getLogger(__name__)

GENERATION_PROMPT = """Generate {count} new system design learning entries as a JSON array.

Each entry must be an object with exactly these fields:
- "type": either "fact" or "quiz"
- "text": (only for type "fact") a single interesting, specific system design fact, 1-3 sentences
- "question" and "answer": (only for type "quiz") a system design interview-style question \
and its answer, each 1-3 sentences
- "source_url": a real, working URL to an article, paper, or documentation page that \
supports this entry
- "source_excerpt": a short paraphrase (1-2 sentences) of that source's relevant content

Mix fact and quiz types. Cover distinct system design topics (e.g. caching, load \
balancing, consistency models, sharding, queues, rate limiting, CDNs, consensus). \
Avoid duplicating any of these existing entries: {existing_summaries}

Respond with ONLY the JSON array, no other text."""

# Entries are asked to be 1-3 sentences per field and run to about 300
# characters. A model that loses the thread can return valid JSON holding one
# endless field (seen in testing, Dec 2026), which would also overflow
# Telegram's 4096-character message limit when its day came.
MAX_FIELD_CHARS = 1000

# The primary model spends 30-45s thinking before it answers (measured Dec
# 2026), so the old 60s limit left little room.
REQUEST_TIMEOUT_MS = 120_000

# 429 = per-minute rate limit or daily quota; 5xx = "high demand" / transient.
RETRYABLE_CODES = {429, 500, 502, 503, 504}
# A model that doesn't exist for this key: no point retrying it, try the fallback.
SWITCH_MODEL_CODES = {404}


class GenerationError(RuntimeError):
    """Raised when the Gemini API fails or returns unusable content."""


class UnusableResponseError(GenerationError):
    """A 200 whose body cannot be turned into entries. Worth another attempt."""


def _call(client: genai.Client, model: str, prompt: str) -> tuple[str, str]:
    """Returns (text, finish_reason); the reason tells truncation from garbage."""
    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    candidates = getattr(response, "candidates", None) or []
    reason = getattr(candidates[0], "finish_reason", None) if candidates else None
    return response.text or "", getattr(reason, "name", None) or str(reason)


def _check_field_lengths(entry: Entry) -> None:
    for name, value in entry.to_dict().items():
        if isinstance(value, str) and len(value) > MAX_FIELD_CHARS:
            raise ValueError(
                f"entry {entry.id} field {name!r} is {len(value)} characters "
                f"(limit {MAX_FIELD_CHARS})"
            )


def _parse_entries(
    raw_text: str, finish_reason: str, model: str, start_id: int
) -> list[Entry]:
    try:
        raw_entries = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        # The start of a bad reply looks fine; the part that broke is at exc.pos.
        logger.warning(
            "%s reply is not valid JSON (finish_reason=%s, %d chars, %s); "
            "text around the error: %r",
            model,
            finish_reason,
            len(raw_text),
            exc,
            raw_text[max(0, exc.pos - 150) : exc.pos + 150],
        )
        raise UnusableResponseError(
            f"invalid JSON ({exc.msg} at char {exc.pos} of {len(raw_text)}, "
            f"finish_reason={finish_reason})"
        ) from exc

    if not isinstance(raw_entries, list):
        raise UnusableResponseError("response was not a JSON array")

    entries: list[Entry] = []
    for offset, raw in enumerate(raw_entries):
        try:
            entry = Entry.from_dict({**raw, "id": start_id + offset})
            _check_field_lengths(entry)
            entries.append(entry)
        except (KeyError, ValueError, TypeError) as exc:
            logger.warning("skipping malformed generated entry: %s", exc)

    if not entries:
        raise UnusableResponseError("response held no usable entries")
    return entries


def _request_with_retries(
    client: genai.Client,
    models: list[str],
    prompt: str,
    start_id: int,
    max_attempts: int,
    sleep: Callable[[float], None],
) -> tuple[list[Entry], str]:
    """Try each model in order, `max_attempts` times each with backoff on
    transient errors and unusable replies. Returns (entries, model_used) or
    raises GenerationError listing every failure."""
    failures: list[str] = []
    for model in models:
        delay = 10.0
        for attempt in range(1, max_attempts + 1):
            try:
                raw_text, finish_reason = _call(client, model, prompt)
                return _parse_entries(raw_text, finish_reason, model, start_id), model
            except (UnusableResponseError, httpx.TransportError) as exc:
                # Neither is an API error with a status code, and both are
                # worth the same remedy: try again, then try the other model.
                problem = str(exc) or type(exc).__name__
                failures.append(f"{model} attempt {attempt}: {problem[:120]}")
                if attempt == max_attempts:
                    break
                logger.warning(
                    "%s failed: %s (attempt %d/%d); retrying in %.0fs",
                    model,
                    problem,
                    attempt,
                    max_attempts,
                    delay,
                )
                sleep(delay)
                delay *= 2
            except errors.APIError as exc:
                code = getattr(exc, "code", None)
                failures.append(f"{model} attempt {attempt}: {code} {str(exc)[:80]}")
                if "PerDay" in str(exc) or code in SWITCH_MODEL_CODES:
                    # Daily quota gone or model unavailable for this key: next model.
                    logger.warning(
                        "%s unusable today (%s); trying next model", model, code
                    )
                    break
                if code not in RETRYABLE_CODES or attempt == max_attempts:
                    if code not in RETRYABLE_CODES:
                        raise GenerationError(
                            f"Gemini API request failed: {exc}"
                        ) from exc
                    break
                logger.warning(
                    "%s returned %s (attempt %d/%d); retrying in %.0fs",
                    model,
                    code,
                    attempt,
                    max_attempts,
                    delay,
                )
                sleep(delay)
                delay *= 2
    raise GenerationError("Gemini failed on every model: " + "; ".join(failures))


def generate_entries(
    api_key: str,
    model: str,
    count: int,
    existing_entries: list[Entry],
    start_id: int,
    fallback_model: str | None = None,
    max_attempts: int = 3,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Entry]:
    # The SDK retries 429s silently with its own backoff; disable that so the
    # loop above owns the schedule and the logs show what happened.
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=REQUEST_TIMEOUT_MS,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    existing_summaries = "; ".join(
        (e.text or e.question or "")[:80] for e in existing_entries[-20:]
    )
    prompt = GENERATION_PROMPT.format(
        count=count, existing_summaries=existing_summaries or "none"
    )
    models = [model] + (
        [fallback_model] if fallback_model and fallback_model != model else []
    )

    entries, model_used = _request_with_retries(
        client, models, prompt, start_id, max_attempts, sleep
    )
    logger.info(
        "generated %d new content bank entries via %s", len(entries), model_used
    )
    return entries
