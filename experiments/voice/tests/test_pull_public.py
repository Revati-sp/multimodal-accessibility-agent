import json
import math

import pytest

from experiments.voice.eval.pull_public import estimate_word_span, slurp, speech_commands
from experiments.voice.manifest import audit, load_manifest
from experiments.voice.tests.test_audio import write_samples


def word_clip(path, silence_ms=300, word_ms=400, total_ms=1000):
    """Silence, then a loud 300 Hz tone (the 'word'), then silence."""
    path.parent.mkdir(parents=True, exist_ok=True)
    samples = []
    for i in range(total_ms * 16):
        t_ms = i / 16
        loud = silence_ms <= t_ms < silence_ms + word_ms
        samples.append(int((12000 if loud else 30) * math.sin(2 * math.pi * 300 * i / 16000)))
    return write_samples(path, samples)


def test_energy_span_finds_the_word(tmp_path):
    onset, end = estimate_word_span(word_clip(tmp_path / 'w.wav'))
    assert 280 <= onset <= 320 and 680 <= end <= 720


@pytest.fixture
def sc_root(tmp_path):
    root = tmp_path / 'speech_commands_v0.02'
    test = []
    for word in ('stop', 'dog', 'go', 'house'):
        for n in range(3):
            rel = f'{word}/{n:08x}_nohash_0.wav'
            word_clip(root / rel)
            if n < 2:
                test.append(rel)  # file 2 of each word is training data and must never be picked
    (root / 'testing_list.txt').write_text('\n'.join(test) + '\n')
    return root


def test_speech_commands_smoke_manifest(sc_root, tmp_path):
    path = speech_commands(sc_root, tmp_path / 'public', per_class=2)
    manifest = load_manifest(path)
    assert manifest.is_public and len(manifest.clips) == 4
    stops = [c for c in manifest.clips if c.gold_intent == 'STOP']
    others = [c for c in manifest.clips if c.gold_intent == 'CONVERSATION']
    assert len(stops) == 2 and len(others) == 2
    assert all(c.timing == 'estimated' and 280 <= c.command_onset_ms <= 320 for c in stops)
    assert all(c.category == 'public_non_command_word' and c.transcript in ('dog', 'house') for c in others)
    assert not any('00000002' in (c.notes or '') for c in manifest.clips)  # test split only
    assert not any(c.transcript == 'go' for c in manifest.clips)          # ambiguous words excluded
    assert audit(manifest) == []
    again = speech_commands(sc_root, tmp_path / 'public2', per_class=2)
    assert again.read_text() == path.read_text().replace('public/', 'public2/')  # deterministic selection


def test_speech_commands_needs_testing_list(tmp_path):
    with pytest.raises(SystemExit, match='testing_list.txt not found'):
        speech_commands(tmp_path, tmp_path / 'out')


def test_slurp_smoke_manifest_maps_intents(tmp_path):
    audio = tmp_path / 'slurp_real'
    records = []
    for i, (scenario, action, sentence) in enumerate([
            ('calendar', 'set', 'add a meeting with sam on friday at 3 pm'),
            ('calendar', 'set', 'remind me about the dentist tomorrow'),
            ('weather', 'query', 'is it going to rain on friday'),
            ('music', 'play', 'play some jazz'),
            ('calendar', 'query', 'what is on my calendar'),  # not used: no clean mapping
    ]):
        word_clip(audio / f'audio-{i}.wav')
        records.append({'slurp_id': i, 'sentence': sentence, 'scenario': scenario, 'action': action,
                        'intent': f'{scenario}_{action}', 'recordings': [{'file': f'audio-{i}.wav'}]})
    jsonl = tmp_path / 'test.jsonl'
    jsonl.write_text(''.join(json.dumps(r) + '\n' for r in records))
    manifest = load_manifest(slurp(jsonl, audio, tmp_path / 'public', per_class=5))
    by_id = {c.clip_id: c for c in manifest.clips}
    assert set(by_id) == {'slurp-0', 'slurp-1', 'slurp-2', 'slurp-3'}
    assert by_id['slurp-0'].gold_intent == 'CREATE_TASK' and not by_id['slurp-0'].active_task
    assert by_id['slurp-2'].gold_intent == 'CONVERSATION' and by_id['slurp-2'].active_task
    assert all(c.gold_slots == {} and c.category == 'public_spoken_intent' for c in manifest.clips)
    assert audit(manifest) == []  # intent-only labels: unlabelled dates are expected for public clips
