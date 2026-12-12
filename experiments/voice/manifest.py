"""Clip manifest (team plan, section 5.1): one JSON object per line, for the evaluator only.

The manifest is never passed to a model: gold intent, gold slots and the reference transcript must
not reach any prompt. Paths in ``file`` are relative to the manifest. Audio is 16 kHz mono 16-bit
WAV and is never committed. Loading fails loudly with the line number; ``audit`` then checks that
labels agree with the transcript and reference clock (weekday, day number, today/tomorrow, time).

    PYTHONPATH=. python -m experiments.voice.manifest audit experiments/voice/manifests/pilot.jsonl
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from experiments.voice.eval.audio import AudioFormatError, check_target
from experiments.voice.interface import CONTROL_INTENTS, INTENTS, check_slots

OWN_SOURCES = ('accesspilot', 'tts')
PUBLIC_SOURCES = ('speech_commands', 'slurp')  # separate smoke tests, never one headline number with ours
SOURCES = OWN_SOURCES + PUBLIC_SOURCES

CATEGORIES = (
    'clean_request',            # "Add my CS 601 essay deadline to my calendar"
    'date_time',                # "Thursday the 3rd at 4:30 pm, remind me two days before"
    'stop_pause_active',        # "stop" / "pause" while a task is marked active
    'mid_sentence_correction',  # "... on Friday, no, actually Thursday"
    'backchannel',              # "uh-huh", "okay": must NOT be taken as a command
    'multi_part',               # several steps in one request
    'task_replay',              # utterances replayed from a real task trace
    'barge_in',                 # "stop" over the app's own speech (after Friday)
    'public_command_word',      # Speech Commands "stop"
    'public_non_command_word',  # Speech Commands words that are not commands
    'public_spoken_intent',     # SLURP utterances
)
EXECUTION_PHASES = ('planning', 'executing', 'waiting_on_tool', 'speaking', 'verifying')
TIMINGS = ('labelled', 'estimated')  # 'estimated' = computed (e.g. from energy), reported apart

# The date resolver (services/speech_intent/dates.py) needs an IANA zone, which the plan's manifest example does not carry.
# A clip may give `timezone`; otherwise this default is used, recorded as such, and the
# reference clock's UTC offset must match it on that date.
DEFAULT_TIMEZONE = 'America/Los_Angeles'

_REQUIRED = ('clip_id', 'file', 'source', 'category', 'speaker_id', 'active_task', 'reference_clock',
             'transcript', 'gold_intent')
_OPTIONAL = {'gold_slots': dict, 'execution_phase': None, 'command_onset_ms': None,
             'command_offset_ms': None, 'noise_condition': 'clean', 'timezone': None,
             'timing': 'labelled', 'notes': None}


class ManifestError(ValueError):
    pass


@dataclass(frozen=True)
class Clip:
    clip_id: str
    file: str
    source: str
    category: str
    speaker_id: str
    active_task: bool
    reference_clock: str
    transcript: str
    gold_intent: str
    gold_slots: Mapping[str, Any] = field(default_factory=dict)
    execution_phase: str | None = None
    command_onset_ms: int | None = None
    command_offset_ms: int | None = None
    noise_condition: str = 'clean'
    timezone: str = DEFAULT_TIMEZONE
    timezone_source: str = 'manifest'  # 'manifest' or 'default'
    timing: str = 'labelled'
    notes: str | None = None
    duration_ms: int | None = None     # from the WAV header when audio is checked

    @property
    def has_command(self) -> bool:
        return self.gold_intent in CONTROL_INTENTS

    @property
    def is_public(self) -> bool:
        return self.source in PUBLIC_SOURCES

    @property
    def reference_date(self) -> date:
        return datetime.fromisoformat(self.reference_clock).astimezone(ZoneInfo(self.timezone)).date()


@dataclass(frozen=True)
class Manifest:
    path: Path
    clips: tuple[Clip, ...]
    sha256: str  # of the manifest bytes; recorded in metadata.json

    def audio_path(self, clip: Clip) -> Path:
        return (self.path.parent / clip.file).resolve()

    @property
    def is_public(self) -> bool:
        return self.clips[0].is_public


def load_manifest(path: str | Path, *, check_audio: bool = True) -> Manifest:
    path = Path(path)
    raw = path.read_bytes()
    clips: list[Clip] = []
    seen: set[str] = set()
    for number, line in enumerate(raw.decode('utf-8').splitlines(), start=1):
        if not line.strip():
            continue
        try:
            clip = _parse(json.loads(line))
            if clip.clip_id in seen:
                raise ManifestError(f'duplicate clip_id {clip.clip_id!r}')
            if clips and clip.is_public != clips[0].is_public:
                raise ManifestError('public clips (speech_commands, slurp) and our own clips go in separate '
                                    'manifests; they are reported separately')
            if check_audio:
                clip = _with_audio(clip, (path.parent / clip.file).resolve())
        except (ManifestError, json.JSONDecodeError, ValueError) as exc:
            raise ManifestError(f'{path.name} line {number}: {exc}') from None
        seen.add(clip.clip_id)
        clips.append(clip)
    if not clips:
        raise ManifestError(f'{path.name}: no clips')
    return Manifest(path=path, clips=tuple(clips), sha256=hashlib.sha256(raw).hexdigest())


def _parse(obj: Any) -> Clip:
    if not isinstance(obj, dict):
        raise ManifestError('each line must be a JSON object')
    missing = [k for k in _REQUIRED if k not in obj]
    if missing:
        raise ManifestError(f'missing {", ".join(missing)}')
    unknown = sorted(set(obj) - set(_REQUIRED) - set(_OPTIONAL))
    if unknown:  # catches typos such as "command_offest_ms"
        raise ManifestError(f'unknown field(s) {", ".join(unknown)}')
    values = {k: obj.get(k, default() if callable(default) else default) for k, default in _OPTIONAL.items()}
    values.update({k: obj[k] for k in _REQUIRED})

    for key in ('clip_id', 'file', 'speaker_id', 'transcript', 'noise_condition'):
        if not isinstance(values[key], str) or not values[key].strip():
            raise ManifestError(f'{key} must be a non-empty string')
    _one_of('source', values['source'], SOURCES)
    _one_of('category', values['category'], CATEGORIES)
    _one_of('gold_intent', values['gold_intent'], INTENTS)
    _one_of('timing', values['timing'], TIMINGS)
    if not isinstance(values['active_task'], bool):
        raise ManifestError('active_task must be true or false')
    phase = values['execution_phase']
    if phase is not None:
        _one_of('execution_phase', phase, EXECUTION_PHASES)
        if not values['active_task']:
            raise ManifestError('execution_phase is only for clips with active_task true')
    check_slots(values['gold_slots'])
    if values['timezone'] is None:
        values['timezone'], values['timezone_source'] = DEFAULT_TIMEZONE, 'default'
    _check_clock(values['reference_clock'], values['timezone'])

    onset, offset = values['command_onset_ms'], values['command_offset_ms']
    if (onset is None) != (offset is None):
        raise ManifestError('command_onset_ms and command_offset_ms go together')
    if onset is not None:
        for name, v in (('command_onset_ms', onset), ('command_offset_ms', offset)):
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ManifestError(f'{name} must be a non-negative int')
        if onset >= offset:
            raise ManifestError('command_onset_ms must be before command_offset_ms')
    if values['gold_intent'] in CONTROL_INTENTS and onset is None:
        raise ManifestError(f'{values["gold_intent"]} clips need command_onset_ms/command_offset_ms')
    if values['category'] == 'stop_pause_active' and (
            values['gold_intent'] not in CONTROL_INTENTS or not values['active_task']):
        raise ManifestError('stop_pause_active clips must be PAUSE/STOP with active_task true')
    if values['category'].startswith('public_') != (values['source'] in PUBLIC_SOURCES):
        raise ManifestError('public_* categories are only for public sources, and public sources only use them')
    return Clip(**values)


def _with_audio(clip: Clip, audio: Path) -> Clip:
    try:
        duration_ms = check_target(audio).duration_ms
    except AudioFormatError as exc:
        raise ManifestError(str(exc).replace(audio.name, clip.file, 1)) from None
    if clip.command_offset_ms is not None and clip.command_offset_ms > duration_ms:
        raise ManifestError(f'command_offset_ms {clip.command_offset_ms} is past the end ({duration_ms} ms)')
    return replace(clip, duration_ms=duration_ms)


def _check_clock(reference_clock: Any, timezone: Any) -> None:
    if not isinstance(reference_clock, str):
        raise ManifestError('reference_clock must be an ISO 8601 string')
    try:
        clock = datetime.fromisoformat(reference_clock)
    except ValueError:
        raise ManifestError(f'reference_clock {reference_clock!r} is not ISO 8601') from None
    if clock.tzinfo is None:
        raise ManifestError('reference_clock needs a UTC offset, e.g. 2026-12-01T10:00:00-08:00')
    if not isinstance(timezone, str):
        raise ManifestError('timezone must be an IANA name, e.g. America/Los_Angeles')
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ManifestError(f'unknown timezone {timezone!r}') from None
    if clock.utcoffset() != clock.astimezone(zone).utcoffset():
        raise ManifestError(f'reference_clock offset does not match {timezone} on that date')


def _one_of(name: str, value: Any, allowed: tuple[str, ...]) -> None:
    if value not in allowed:
        raise ManifestError(f'{name} {value!r} is not one of {", ".join(allowed)}')


# ---------------------------------------------------------------------------------------------
# Label audit: do the gold slots agree with what was said and the reference clock?
# Transcripts write numbers as digits ("4:30 pm", "the 3rd") so they can be checked.

_WEEKDAYS = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
_MONTHS = ('january', 'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september',
           'october', 'november', 'december')
_DATE_WORDS = re.compile(r'\b(' + '|'.join(_WEEKDAYS) + r'|today|tomorrow|tonight)\b'
                         r'|\b\d{1,2}(st|nd|rd|th)\b|\b(' + '|'.join(_MONTHS) + r')\s+\d{1,2}\b')
_DAY_NUMBER = re.compile(r'\b(\d{1,2})(?:st|nd|rd|th)\b|\b(?:' + '|'.join(_MONTHS) + r')\s+(\d{1,2})\b')
_TIME = re.compile(r'\b(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)|\b([01]?\d|2[0-3]):([0-5]\d)\b|\b(noon|midnight)\b')
_CORRECTION = re.compile(r'\b(no|actually|instead|i mean|sorry|make it|change it to)\b')


@dataclass(frozen=True)
class AuditIssue:
    clip_id: str
    message: str


def audit(manifest: Manifest) -> list[AuditIssue]:
    issues: list[AuditIssue] = []
    for clip in manifest.clips:
        issues += [AuditIssue(clip.clip_id, m) for m in _audit_clip(clip)]
    return issues


def _audit_clip(clip: Clip) -> list[str]:
    text = clip.transcript.lower()
    out: list[str] = []
    gold_date = clip.gold_slots.get('date')
    gold_time = clip.gold_slots.get('time')
    mentions_date = bool(_DATE_WORDS.search(text))
    # When the speaker corrects themselves, the LAST mention is the intended value.
    use_last = clip.category == 'mid_sentence_correction' or bool(_CORRECTION.search(text))
    # Public smoke-test clips are labelled for intent only, so unlabelled dates/times are expected there.

    if gold_date is not None:
        d = date.fromisoformat(gold_date)
        if d < clip.reference_date:
            out.append(f'gold date {gold_date} is before the reference date {clip.reference_date}')
        weekdays = re.findall(r'\b(' + '|'.join(_WEEKDAYS) + r')\b', text)
        if weekdays:
            said = weekdays[-1:] if use_last else weekdays
            if _WEEKDAYS[d.weekday()] not in said:
                out.append(f'gold date {gold_date} is a {_WEEKDAYS[d.weekday()].title()}, '
                           f'transcript says {" / ".join(w.title() for w in said)}')
        days = [int(a or b) for a, b in _DAY_NUMBER.findall(text)]
        if days:
            said_days = days[-1:] if use_last else days
            if d.day not in said_days:
                out.append(f'gold date {gold_date} is day {d.day}, transcript says {said_days}')
        if not weekdays and not days:
            relative = re.findall(r'\b(today|tonight|tomorrow)\b', text)
            if relative:
                offset = 1 if (relative[-1] if use_last else relative[0]) == 'tomorrow' else 0
                expected = clip.reference_date + timedelta(days=offset)
                if d != expected:
                    out.append(f'gold date {gold_date} but "{relative[-1]}" from {clip.reference_date} '
                               f'is {expected.isoformat()}')
            elif not mentions_date:
                out.append(f'gold date {gold_date} cannot be checked: no date words in the transcript')
    elif mentions_date and clip.gold_intent in ('CREATE_TASK', 'CORRECT') and not clip.is_public:
        out.append('transcript mentions a date but gold_slots has no date')

    times = _times(text)
    if gold_time is not None:
        if not times:
            out.append(f'gold time {gold_time} cannot be checked: write times as digits, e.g. "4:30 pm"')
        else:
            said = times[-1:] if use_last else times
            if gold_time not in said:
                out.append(f'gold time {gold_time}, transcript says {" / ".join(said)}')
    elif times and clip.gold_intent in ('CREATE_TASK', 'CORRECT') and not clip.is_public:
        out.append('transcript mentions a time but gold_slots has no time')
    return out


def _times(text: str) -> list[str]:
    found = []
    for hour12, minute12, meridiem, hour24, minute24, word in _TIME.findall(text):
        if word:
            found.append('12:00' if word == 'noon' else '00:00')
        elif meridiem:
            h = int(hour12)
            if not 1 <= h <= 12:
                continue
            h = h % 12 + (12 if meridiem.startswith('p') else 0)
            found.append(f'{h:02d}:{int(minute12 or 0):02d}')
        else:
            found.append(f'{int(hour24):02d}:{minute24}')
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Validate a clip manifest and audit its labels.')
    parser.add_argument('command', choices=['audit'])
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--no-audio', action='store_true', help='skip audio file checks')
    args = parser.parse_args(argv)
    try:
        manifest = load_manifest(args.manifest, check_audio=not args.no_audio)
    except ManifestError as exc:
        print(f'INVALID {exc}', file=sys.stderr)
        return 2
    issues = audit(manifest)
    defaulted = sum(c.timezone_source == 'default' for c in manifest.clips)
    kind = 'public smoke-test' if manifest.is_public else 'own'
    print(f'{args.manifest}: {len(manifest.clips)} {kind} clips, sha256 {manifest.sha256[:12]}, '
          f'{defaulted} using default timezone {DEFAULT_TIMEZONE}')
    for issue in issues:
        print(f'CHECK {issue.clip_id}: {issue.message}')
    print('labels OK' if not issues else f'{len(issues)} label issue(s): fix or confirm before scoring')
    return 1 if issues else 0


if __name__ == '__main__':
    raise SystemExit(main())
