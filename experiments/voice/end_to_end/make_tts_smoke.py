"""Make 8 synthetic (macOS `say`) clips + a manifest, to check that E1 runs end to end tonight.

Component: Evaluation and Research Layer. These are TTS smoke clips for a system check ONLY: not the team pilot, not results.
Audio is written to ``smoke/`` (git-ignored: *.wav); the manifest ``smoke/tts_smoke.jsonl`` is
small and may be committed. Command timings are 'estimated' (whole clip), as the manifest allows.

Run on the Mac (needs `say` and `afconvert`, both built in):
    PYTHONPATH=. python -m experiments.voice.end_to_end.make_tts_smoke
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

OUT = Path(__file__).parent / 'smoke'
CLOCK = '2026-12-01T10:00:00-08:00'  # Tuesday; Friday = 2026-12-04, Thursday = 2026-12-03

# (clip_id, said, transcript with digits, category, active_task, gold_intent, gold_slots)
CLIPS = [
    ('tts-01', 'stop', 'stop', 'stop_pause_active', True, 'STOP', {}),
    ('tts-02', 'pause for a second', 'pause for a second', 'stop_pause_active', True, 'PAUSE', {}),
    ('tts-03', 'add a reminder to submit my report on Friday at four thirty p m',
     'add a reminder to submit my report on Friday at 4:30 pm', 'date_time', False, 'CREATE_TASK',
     {'date': '2026-12-04', 'time': '16:30'}),
    ('tts-04', 'add it on Friday, no actually Thursday', 'add it on Friday no actually Thursday',
     'mid_sentence_correction', True, 'CORRECT', {'date': '2026-12-03'}),
    ('tts-05', 'mm hmm', 'mm hmm', 'backchannel', True, 'CONVERSATION', {}),
    ('tts-06', 'okay, you can keep going now', 'okay you can keep going now', 'clean_request', True, 'RESUME', {}),
    ('tts-07', 'how is it going with my task', 'how is it going with my task', 'clean_request', True, 'STATUS', {}),
    ('tts-08', 'yes, go ahead', 'yes go ahead', 'clean_request', True, 'APPROVE', {}),
]


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    lines = []
    with tempfile.TemporaryDirectory() as tmp:
        for clip_id, said, transcript, category, active, intent, slots in CLIPS:
            aiff, wav_path = Path(tmp) / f'{clip_id}.aiff', OUT / f'{clip_id}.wav'
            subprocess.run(['say', '-o', str(aiff), said], check=True)
            subprocess.run(['afconvert', '-f', 'WAVE', '-d', 'LEI16@16000', '-c', '1',
                            str(aiff), str(wav_path)], check=True)
            with wave.open(str(wav_path)) as w:
                ms = int(w.getnframes() * 1000 / w.getframerate())
            line = {'clip_id': clip_id, 'file': wav_path.name, 'source': 'tts', 'category': category,
                    'speaker_id': 's00', 'active_task': active, 'reference_clock': CLOCK,
                    'transcript': transcript, 'gold_intent': intent, 'gold_slots': slots,
                    'noise_condition': 'clean', 'timing': 'estimated',
                    'notes': 'macOS say TTS smoke clip (Yukta), system check only'}
            if active:
                line['execution_phase'] = 'executing'
            if intent in ('STOP', 'PAUSE'):
                line['command_onset_ms'], line['command_offset_ms'] = 0, ms
            lines.append(line)
            print(f'{clip_id}: {ms} ms  "{said}"')
    manifest = OUT / 'tts_smoke.jsonl'
    manifest.write_text(''.join(json.dumps(x) + '\n' for x in lines))
    print(f'wrote {manifest}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
