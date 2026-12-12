"""E1 core: prompt, answer parsing and the VoiceSystem logic, with an injectable model backend.

No torch or transformers here, so unit tests run anywhere. ``e1.py`` adds the real model.
E1 is an audio-native open-weight model (Qwen2.5-Omni-3B) behind the shared VoiceSystem interface.

Component: Evaluation and Research Layer. The model hears the raw clip (no separate speech recognizer) and answers with one
JSON object: intent, normalized slots and what it heard. It is a whole-utterance system: ``feed``
only buffers, ``finish`` runs the model once, and the runner scores it on real wall time.

Honesty rules (team CLAUDE.md, README section 2):
- the model never sees gold labels or the manifest transcript; it gets only audio, whether a task
  is active, the reference clock and (optionally) the timezone and execution phase;
- output that is not valid JSON or names an unknown intent is NOT turned into a guess: ``finish``
  raises ``E1OutputError`` with the raw text, so the runner records the trial as ERROR (wrong);
- slot values that are not in the frozen normalized form are dropped (scored as missing) and the
  drop is written into ``raw``.

"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta
from typing import Any, Callable, Mapping

from experiments.voice.interface import INTENTS, SAMPLE_RATE, Detection, check_slots

DEFAULT_MODEL_ID = 'Qwen/Qwen2.5-Omni-3B'
MODEL_LICENSE = 'qwen-research (Qwen2.5-Omni-3B model card)'
E1_VERSION = 'e1-v2'  # v2: week date table, stricter slot rule, intent examples

# Backend: (pcm16 mono bytes at 16 kHz, prompt text) -> raw model text.
Backend = Callable[[bytes, str], str]

PROMPT_TEMPLATE = """You control a task assistant. Listen to the user's spoken audio and classify it.

Context:
- A task is currently running: {active_task}{phase}
- Current date and time: {clock} ({weekday}){tz}
- Dates of the next 7 days: {week}

Intents (choose exactly one):
- CREATE_TASK: a new request or question that needs work, e.g. adding a reminder or looking something up.
- PAUSE: pause the CURRENT running task for now ("pause", "hold on", "wait a second").
- RESUME: continue the CURRENT paused task ("continue", "keep going", "go on", "you can carry on").
- STOP: cancel the CURRENT running task ("stop", "cancel it").
- STATUS: asks how the CURRENT running task is going.
- APPROVE / REJECT: says yes or no to what the assistant is about to do ("yes", "go ahead", "do it" / "no", "don't").
- CORRECT: changes a detail of the current or just-given request ("no, actually Thursday").
- CONVERSATION: anything else, including back-channels on their own ("uh huh", "mm-hmm", "okay", "right").

Slots: include a slot ONLY if the user actually said that detail. Never invent or default a value.
If no detail was said, use "slots": {{}}. For a correction give the FINAL value.
- "date": "YYYY-MM-DD"; resolve weekdays and "today"/"tomorrow" with the dates listed above
- "time": "HH:MM" in 24-hour format
- "person": a person's name as spoken
- "remind_offset_minutes": minutes before the event, only if said ("15 minutes before")

Answer with ONLY one JSON object and nothing else:
{{"intent": "<INTENT>", "slots": {{}}, "heard": "<what the user said, numbers as digits>"}}"""

_FENCE = re.compile(r'^\s*```(?:json)?\s*(.*?)\s*```\s*$', re.S)
_OBJECT = re.compile(r'\{.*\}', re.S)


class E1OutputError(ValueError):
    """The model's answer could not be used. The message carries the raw text for the log."""


def build_prompt(*, active_task: bool, reference_clock: str, timezone: str | None = None,
                 execution_phase: str | None = None) -> str:
    clock = datetime.fromisoformat(reference_clock)
    week = ', '.join(f"{(clock + timedelta(days=i)).strftime('%A')} = {(clock + timedelta(days=i)).date().isoformat()}"
                     for i in range(7))
    return PROMPT_TEMPLATE.format(
        week=week,
        active_task='yes' if active_task else 'no',
        phase=f' (phase: {execution_phase})' if (active_task and execution_phase) else '',
        clock=reference_clock,
        weekday=clock.strftime('%A'),
        tz=f', timezone {timezone}' if timezone else '',
    )


PROMPT_SHA256 = hashlib.sha256(PROMPT_TEMPLATE.encode()).hexdigest()


def parse_answer(raw: str) -> tuple[str, dict[str, Any], str | None, list[str]]:
    """-> (intent, valid slots, heard text, notes about dropped slots). Raises E1OutputError."""
    text = raw.strip()
    fenced = _FENCE.match(text)
    if fenced:
        text = fenced.group(1)
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        found = _OBJECT.search(text)
        if not found:
            raise E1OutputError(f'no JSON object in model output: {raw[:300]!r}') from None
        try:
            obj = json.loads(found.group(0))
        except json.JSONDecodeError:
            raise E1OutputError(f'invalid JSON in model output: {raw[:300]!r}') from None
    if not isinstance(obj, dict):
        raise E1OutputError(f'model output is not a JSON object: {raw[:300]!r}')
    intent = obj.get('intent')
    if not isinstance(intent, str) or intent.strip().upper() not in INTENTS:
        raise E1OutputError(f'unknown intent {intent!r} in model output: {raw[:300]!r}')
    intent = intent.strip().upper()

    slots: dict[str, Any] = {}
    notes: list[str] = []
    given = obj.get('slots') or {}
    if not isinstance(given, Mapping):
        notes.append(f'slots ignored (not an object): {given!r}')
        given = {}
    for key, value in given.items():
        if value is None or value == '':
            continue
        if key == 'remind_offset_minutes' and isinstance(value, str) and value.strip().isdigit():
            value = int(value.strip())  # a digit string is the same number; anything else is dropped
        try:
            check_slots({key: value})
        except ValueError as exc:
            notes.append(f'dropped slot {key}={value!r}: {exc}')
            continue
        slots[key] = value
    heard = obj.get('heard')
    return intent, slots, heard if isinstance(heard, str) else None, notes


class E1Core:
    """Whole-utterance VoiceSystem around a backend (pcm bytes, prompt) -> raw text."""
    name = 'E1'

    def __init__(self, backend: Backend, *, model_id: str = DEFAULT_MODEL_ID, max_new_tokens: int = 96,
                 info: Mapping[str, Any] | None = None) -> None:
        self.model_id = model_id
        self.max_new_tokens = int(max_new_tokens)
        self._info: dict[str, Any] = dict(info or {})
        self._backend = backend
        self._buffer = bytearray()
        self._last_ms = 0.0
        self._prompt = ''

    def reset(self, active_task: bool, reference_clock: str, timezone: str | None = None,
              execution_phase: str | None = None) -> None:
        self._buffer.clear()
        self._last_ms = 0.0
        self._prompt = build_prompt(active_task=active_task, reference_clock=reference_clock,
                                    timezone=timezone, execution_phase=execution_phase)

    def feed(self, pcm_frame: bytes, audio_end_ms: float) -> list[Detection]:
        self._buffer.extend(pcm_frame)
        self._last_ms = audio_end_ms
        return []

    def finish(self) -> list[Detection]:
        if not self._prompt:
            raise RuntimeError('reset() must be called before finish()')
        raw = self._backend(bytes(self._buffer), self._prompt)
        intent, slots, heard, notes = parse_answer(raw)
        log = raw if not notes else raw + '\n[E1 notes] ' + '; '.join(notes)
        return [Detection(audio_end_ms=self._last_ms, intent=intent, slots=slots,
                          transcript=heard, is_final=True, raw=log)]

    def describe(self) -> dict[str, Any]:
        info = {
            'system': self.name, 'version': E1_VERSION, 'architecture': 'audio-native (no separate ASR)',
            'model': self.model_id, 'model_id': self.model_id, 'license': MODEL_LICENSE,
            'inference': 'local', 'location': 'local', 'device': 'not loaded (test backend)', 'weights': 'not loaded (test backend)',
            'output': 'text only (talker disabled)', 'decoding': 'greedy (do_sample=False)',
            'max_new_tokens': self.max_new_tokens, 'prompt_sha256': PROMPT_SHA256,
            'input': f'whole utterance, {SAMPLE_RATE} Hz mono, after the clip ends',
            'retry_policy': 'none',
        }
        info.update(self._info)
        return info
