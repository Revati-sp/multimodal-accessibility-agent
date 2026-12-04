"""Turn trials into metric rows (one per trial) and summaries (team plan, section 6).

Definitions (all decided before seeing results; also in the README):

- **Intent accuracy:** the LAST final detection's intent equals ``gold_intent``. No final detection,
  or an ERROR trial, counts as wrong (``NONE``). NOT_RUN trials are excluded and listed instead.
- **Slot exact match:** every gold slot equals the predicted one (extra predicted slots ignored);
  field-level accuracy per slot as well. Only clips with gold slots count.
- **Correction success:** CORRECT clips whose final intent is CORRECT and whose slots all match.
- **Control detection** = any PAUSE or STOP detection (partial or final). A detection whose audio
  ended before ``command_onset_ms`` cannot come from the command: it is counted as *premature*
  and ignored for latency.
- **Missed critical command:** a PAUSE/STOP clip with no control detection emitted by
  ``command_offset_ms + window_ms`` of wall time (default window 3000 ms). Reported separately
  from misclassification.
- **False stops:** control events on clips whose gold intent is not PAUSE/STOP. A partial that is
  then confirmed by a final of the same intent is one event. Rate = events per minute of that
  non-command audio (the eligible denominator), with count and minutes reported.
- **Observed control latency:** ``emitted_wall_ms`` of the first control detection minus
  ``command_offset_ms``. In replay the command's end is played at wall time = its audio time, so
  this includes compute and queueing. Reported for the first partial and the first final.
- **Audio-context delay:** that detection's ``audio_end_ms`` minus ``command_offset_ms`` (excludes
  compute; can be negative for early detection).
- **Within target:** latency <= 1000 ms over all command clips (missed = not within). The 1 s is
  a project target, not a standard.
- **Retracted stops:** partial PAUSE/STOP never confirmed by a final of the same intent.
- **WER:** of the last final detection's transcript (or the last transcript given) vs the gold
  transcript; corpus WER = total errors / total reference words, on clips that have a transcript.
- **RTF:** processing time inside the system / audio duration.
"""
from __future__ import annotations

import json
from collections import defaultdict
from typing import Any, Iterable

from experiments.voice.eval.stats import percentile, wilson, word_errors
from experiments.voice.eval.trial import NOT_RUN, OK, TrialResult
from experiments.voice.interface import CONTROL_INTENTS, SLOT_FORMATS

DEFAULT_WINDOW_MS = 3000
TARGET_MS = 1000  # project target, not a published standard
SLOT_KEYS = tuple(SLOT_FORMATS)


def score_trial(trial: TrialResult, *, window_ms: float = DEFAULT_WINDOW_MS) -> dict[str, Any]:
    clip = trial.clip
    row: dict[str, Any] = {
        'clip_id': clip.clip_id, 'system': trial.system, 'system_version': trial.system_version,
        'test_double': trial.test_double, 'inference': trial.inference, 'repeat': trial.repeat,
        'status': trial.status, 'error': trial.error or '', 'mode': trial.mode,
        'category': clip.category, 'source': clip.source, 'speaker_id': clip.speaker_id,
        'active_task': clip.active_task, 'execution_phase': clip.execution_phase or '',
        'noise_condition': clip.noise_condition, 'timing': clip.timing,
        'gold_intent': clip.gold_intent, 'gold_slots': json.dumps(dict(clip.gold_slots), sort_keys=True),
        'audio_ms': clip.duration_ms, 'has_command': clip.has_command,
    }
    if trial.status == NOT_RUN:
        return row

    dets = trial.detections
    finals = [d for d in dets if d.is_final]
    last = finals[-1] if finals else None
    pred_intent = last.intent if (last and trial.status == OK) else 'NONE'
    pred_slots = dict(last.slots) if (last and trial.status == OK) else {}
    transcript = last.transcript if last and last.transcript is not None else next(
        (d.transcript for d in reversed(dets) if d.transcript is not None), None)
    row.update({
        'pred_intent': pred_intent, 'pred_slots': json.dumps(pred_slots, sort_keys=True),
        'pred_transcript': transcript or '', 'raw': ((last.raw if last else None) or '')[:500],
        'n_detections': len(dets), 'intent_correct': pred_intent == clip.gold_intent,
        'processing_ms': round(trial.processing_ms, 3), 'wall_total_ms': round(trial.wall_total_ms, 3),
        'max_queue_lag_ms': round(trial.max_queue_lag_ms, 3),
        'rtf': round(trial.processing_ms / clip.duration_ms, 4) if clip.duration_ms else None,
    })

    gold = dict(clip.gold_slots)
    if gold:
        for key in SLOT_KEYS:
            row[f'{key}_correct'] = (pred_slots.get(key) == gold[key]) if key in gold else None
        row['slots_exact'] = all(pred_slots.get(k) == v for k, v in gold.items())
    if clip.gold_intent == 'CORRECT':
        row['correction_success'] = row['intent_correct'] and (row.get('slots_exact') is not False)

    control = [d for d in dets if d.intent in CONTROL_INTENTS]
    row['retracted_stops'] = sum(
        1 for i, d in enumerate(control)
        if not d.is_final and not any(e.is_final and e.intent == d.intent for e in control[i + 1:]))
    if clip.has_command:
        onset, offset = clip.command_onset_ms, clip.command_offset_ms
        row['premature_stops'] = sum(1 for d in control if d.audio_end_ms < onset)
        valid = [d for d in control if d.audio_end_ms >= onset and d.emitted_wall_ms <= offset + window_ms]
        first = valid[0] if valid else None
        first_final = next((d for d in valid if d.is_final), None)
        row['missed_command'] = first is None
        row['latency_first_ms'] = round(first.emitted_wall_ms - offset, 3) if first else None
        row['latency_final_ms'] = round(first_final.emitted_wall_ms - offset, 3) if first_final else None
        row['audio_context_ms'] = round(first.audio_end_ms - offset, 3) if first else None
        row['within_target'] = first is not None and first.emitted_wall_ms - offset <= TARGET_MS
    else:
        row['false_stops'] = _control_events(control)

    if transcript is not None:
        errors, ref_words = word_errors(clip.transcript, transcript)
        row['wer_errors'], row['wer_ref_words'] = errors, ref_words
        row['wer'] = round(errors / ref_words, 4) if ref_words else None
    return row


def _control_events(control: list) -> int:
    """Count control events; a partial followed by its own final (same intent) is one event."""
    events, pending = 0, None
    for d in control:
        if pending is not None and d.is_final and d.intent == pending:
            pending = None  # confirmation of the event already counted
            continue
        events += 1
        pending = None if d.is_final else d.intent
    return events


SUMMARY_FIELDS = (
    'system', 'group', 'test_double', 'inference', 'status', 'not_run_reason', 'n_trials', 'n_ok', 'n_error',
    'intent_n', 'intent_k', 'intent_acc', 'intent_lo', 'intent_hi',
    'slots_n', 'slots_k', 'slots_acc', 'slots_lo', 'slots_hi',
    *(f'{k}_{s}' for k in SLOT_KEYS for s in ('n', 'acc')),
    'correction_n', 'correction_k', 'correction_acc', 'correction_lo', 'correction_hi',
    'command_n', 'missed_k', 'missed_rate', 'missed_lo', 'missed_hi', 'premature_stops',
    'false_stops', 'noncommand_minutes', 'false_stops_per_min', 'retracted_stops',
    'latency_first_n', 'latency_first_p50', 'latency_first_p95',
    'latency_final_n', 'latency_final_p50', 'latency_final_p95',
    'audio_context_n', 'audio_context_p50', 'audio_context_p95',
    'within_target_k', 'within_target_rate',
    'wer_n', 'wer', 'rtf_n', 'rtf_mean', 'rtf_p95', 'max_queue_lag_ms',
)


def summarize(rows: Iterable[dict[str, Any]], *, not_run: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """One summary row per system for ALL clips and per category."""
    rows = list(rows)
    by_system: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_system[row['system']].append(row)
    out = []
    for system, system_rows in by_system.items():
        reason = (not_run or {}).get(system)
        groups = [('ALL', system_rows)] + sorted(
            ((f'category:{c}', [r for r in system_rows if r['category'] == c])
             for c in {r['category'] for r in system_rows}), key=lambda g: g[0])
        for group, group_rows in groups:
            out.append(_summary(system, group, group_rows, reason))
    return out


def _summary(system: str, group: str, rows: list[dict], not_run_reason: str | None) -> dict[str, Any]:
    scored = [r for r in rows if r['status'] != NOT_RUN]
    s: dict[str, Any] = {k: None for k in SUMMARY_FIELDS}
    s.update(system=system, group=group, test_double=rows[0]['test_double'], inference=rows[0]['inference'],
             status=NOT_RUN if not scored else OK, not_run_reason=not_run_reason or (rows[0]['error'] if not scored else ''),
             n_trials=len(rows), n_ok=sum(r['status'] == OK for r in rows),
             n_error=sum(r['status'] not in (OK, NOT_RUN) for r in rows))
    if not scored:
        return s

    def rate(prefix: str, values: list[bool]) -> None:
        k, n = sum(values), len(values)
        ci = wilson(k, n)
        s[f'{prefix}_n'], s[f'{prefix}_k'] = n, k
        s[f'{prefix}_acc' if prefix != 'missed' else 'missed_rate'] = round(k / n, 4) if n else None
        s[f'{prefix}_lo'], s[f'{prefix}_hi'] = (round(ci[0], 4), round(ci[1], 4)) if ci else (None, None)

    rate('intent', [r['intent_correct'] for r in scored])
    rate('slots', [r['slots_exact'] for r in scored if r.get('slots_exact') is not None])
    for key in SLOT_KEYS:
        vals = [r[f'{key}_correct'] for r in scored if r.get(f'{key}_correct') is not None]
        s[f'{key}_n'], s[f'{key}_acc'] = len(vals), (round(sum(vals) / len(vals), 4) if vals else None)
    rate('correction', [r['correction_success'] for r in scored if 'correction_success' in r])

    command = [r for r in scored if r['has_command']]
    s['command_n'] = len(command)
    missed = [r['missed_command'] for r in command]
    k, n = sum(missed), len(missed)
    s['missed_k'], s['missed_rate'] = k, (round(k / n, 4) if n else None)
    ci = wilson(k, n)
    s['missed_lo'], s['missed_hi'] = (round(ci[0], 4), round(ci[1], 4)) if ci else (None, None)
    s['premature_stops'] = sum(r.get('premature_stops', 0) for r in command)
    s['within_target_k'] = sum(r['within_target'] for r in command)
    s['within_target_rate'] = round(s['within_target_k'] / n, 4) if n else None
    for name in ('latency_first', 'latency_final', 'audio_context'):
        vals = [r[f'{name}_ms'] for r in command if r.get(f'{name}_ms') is not None]
        s[f'{name}_n'] = len(vals)
        s[f'{name}_p50'] = _round(percentile(vals, 50))
        s[f'{name}_p95'] = _round(percentile(vals, 95))

    noncommand = [r for r in scored if not r['has_command']]
    s['false_stops'] = sum(r['false_stops'] for r in noncommand)
    minutes = sum(r['audio_ms'] for r in noncommand) / 60000
    s['noncommand_minutes'] = round(minutes, 4)
    s['false_stops_per_min'] = round(s['false_stops'] / minutes, 4) if minutes else None
    s['retracted_stops'] = sum(r['retracted_stops'] for r in scored)

    with_text = [r for r in scored if r.get('wer_ref_words')]
    s['wer_n'] = len(with_text)
    s['wer'] = (round(sum(r['wer_errors'] for r in with_text) / sum(r['wer_ref_words'] for r in with_text), 4)
                if with_text else None)
    rtfs = [r['rtf'] for r in scored if r.get('rtf') is not None and r['status'] == OK]
    s['rtf_n'] = len(rtfs)
    s['rtf_mean'] = round(sum(rtfs) / len(rtfs), 4) if rtfs else None
    s['rtf_p95'] = _round(percentile(rtfs, 95), 4)
    lags = [r['max_queue_lag_ms'] for r in scored if r.get('max_queue_lag_ms') is not None]
    s['max_queue_lag_ms'] = _round(max(lags) if lags else None)
    return s


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)
