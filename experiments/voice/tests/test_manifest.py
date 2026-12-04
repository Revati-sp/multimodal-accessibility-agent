import json

import pytest

from experiments.voice.manifest import DEFAULT_TIMEZONE, ManifestError, audit, load_manifest, main
from experiments.voice.tests.conftest import clip_line, write_wav

PLAN_EXAMPLE = {  # the team plan's example line (section 5.1), unchanged
    "clip_id": "ap-0042", "file": "clips/ap-0042.wav", "source": "accesspilot",
    "category": "mid_sentence_correction", "speaker_id": "s03", "active_task": True,
    "execution_phase": "waiting_on_tool", "reference_clock": "2026-12-01T10:00:00-08:00",
    "transcript": "add it on friday no actually thursday", "gold_intent": "CORRECT",
    "gold_slots": {"date": "2026-12-03"}, "command_onset_ms": 1840, "command_offset_ms": 2310,
    "noise_condition": "clean",
}


def test_plan_example_line_loads_with_default_timezone(make_manifest):
    manifest = load_manifest(make_manifest([PLAN_EXAMPLE], wav_ms=3000))
    clip = manifest.clips[0]
    assert (clip.timezone, clip.timezone_source) == (DEFAULT_TIMEZONE, 'default')
    assert clip.execution_phase == 'waiting_on_tool' and clip.noise_condition == 'clean'
    assert clip.duration_ms == 3000 and not clip.has_command and not manifest.is_public
    assert str(clip.reference_date) == '2026-12-01'
    assert audit(manifest) == []  # Dec 3 2026 is a Thursday: the label agrees with "actually thursday"


def test_explicit_timezone_is_kept(make_manifest):
    clip = load_manifest(make_manifest([clip_line(timezone='America/New_York',
                                                  reference_clock='2026-12-01T10:00:00-05:00')])).clips[0]
    assert (clip.timezone, clip.timezone_source) == ('America/New_York', 'manifest')


def test_valid_manifest_loads_with_duration_and_hash(make_manifest):
    path = make_manifest([clip_line(), clip_line(clip_id='ap-0002', file='clips/ap-0002.wav')], wav_ms=2000)
    manifest = load_manifest(path)
    assert [c.clip_id for c in manifest.clips] == ['ap-0001', 'ap-0002']
    assert manifest.clips[0].has_command and manifest.audio_path(manifest.clips[0]).is_file()
    assert len(manifest.sha256) == 64 and load_manifest(path).sha256 == manifest.sha256


def test_check_audio_false_skips_audio(make_manifest):
    path = make_manifest([clip_line()])
    (path.parent / 'clips' / 'ap-0001.wav').unlink()
    assert load_manifest(path, check_audio=False).clips[0].duration_ms is None
    with pytest.raises(ManifestError, match='line 1: audio not found'):
        load_manifest(path)


@pytest.mark.parametrize('overrides, message', [
    ({'gold_intent': 'DELETE'}, "gold_intent 'DELETE'"),
    ({'category': 'misc'}, "category 'misc'"),
    ({'source': 'youtube'}, "source 'youtube'"),
    ({'active_task': 'yes'}, 'active_task must be true or false'),
    ({'transcript': ' '}, 'transcript must be a non-empty string'),
    ({'speaker_id': None}, 'speaker_id must be a non-empty string'),
    ({'noise_condition': ''}, 'noise_condition must be a non-empty string'),
    ({'execution_phase': 'thinking'}, "execution_phase 'thinking'"),
    ({'category': 'clean_request', 'gold_intent': 'CREATE_TASK', 'active_task': False,
      'command_onset_ms': None, 'command_offset_ms': None}, 'only for clips with active_task true'),
    ({'command_onset_ms': None, 'command_offset_ms': None}, 'STOP clips need command_onset_ms'),
    ({'command_offset_ms': None}, 'go together'),
    ({'command_onset_ms': 900, 'command_offset_ms': 800}, 'before command_offset_ms'),
    ({'command_onset_ms': -1}, 'non-negative int'),
    ({'command_offset_ms': 5000}, 'past the end'),
    ({'gold_slots': {'date': '12/03/2026'}}, 'not normalized'),
    ({'gold_slots': {'time': '4:30 pm'}}, 'not normalized'),
    ({'gold_slots': {'day': 'thursday'}}, "unknown slot 'day'"),
    ({'reference_clock': '2026-12-01T10:00:00'}, 'needs a UTC offset'),
    ({'reference_clock': 'tomorrow'}, 'not ISO 8601'),
    ({'timezone': 'Mars/Olympus'}, 'unknown timezone'),
    ({'reference_clock': '2026-12-01T10:00:00-07:00'}, 'does not match America/Los_Angeles'),
    ({'command_offest_ms': 800}, 'unknown field'),
    ({'speaker': 's01'}, 'unknown field'),  # old name from the first draft
    ({'gold_intent': 'CREATE_TASK'}, 'stop_pause_active clips must be PAUSE/STOP'),
    ({'active_task': False, 'execution_phase': None}, 'stop_pause_active clips must be PAUSE/STOP with active_task'),
    ({'category': 'public_command_word'}, 'public_* categories are only for public sources'),
    ({'source': 'speech_commands'}, 'public_* categories are only for public sources'),
])
def test_bad_lines_are_rejected_with_line_number(make_manifest, overrides, message):
    good = clip_line(clip_id='ap-0000', file='clips/ap-0000.wav')
    path = make_manifest([good, clip_line(**overrides)], wav_ms=2000)
    with pytest.raises(ManifestError, match='line 2') as err:
        load_manifest(path)
    assert message in str(err.value)


def test_public_and_own_clips_cannot_share_a_manifest(make_manifest):
    public = clip_line(clip_id='sc-1', file='clips/sc-1.wav', source='speech_commands',
                       category='public_command_word', active_task=True, execution_phase=None)
    assert load_manifest(make_manifest([public])).is_public
    with pytest.raises(ManifestError, match='line 2: public clips .* separate manifests'):
        load_manifest(make_manifest([clip_line(), public]))


def test_missing_field_is_named(make_manifest):
    line = clip_line()
    del line['reference_clock']
    with pytest.raises(ManifestError, match='line 1: missing reference_clock'):
        load_manifest(make_manifest([line]))


def test_duplicate_ids_rejected(make_manifest):
    with pytest.raises(ManifestError, match="line 2: duplicate clip_id 'ap-0001'"):
        load_manifest(make_manifest([clip_line(), clip_line()]))


def test_not_json_and_not_object(make_manifest):
    with pytest.raises(ManifestError, match='line 1'):
        load_manifest(make_manifest([], raw='{not json\n'))
    with pytest.raises(ManifestError, match='line 1: each line must be a JSON object'):
        load_manifest(make_manifest([], raw='[1, 2]\n'))


def test_empty_manifest_rejected(make_manifest):
    with pytest.raises(ManifestError, match='no clips'):
        load_manifest(make_manifest([], raw='\n\n'))


@pytest.mark.parametrize('wav_kwargs, message', [
    ({'rate': 44_100}, '44100 Hz'),
    ({'channels': 2}, '2 ch'),
    ({'width': 1}, '8-bit'),
])
def test_wrong_audio_format_rejected_not_converted(make_manifest, wav_kwargs, message):
    path = make_manifest([clip_line()], wav_kwargs=wav_kwargs)
    with pytest.raises(ManifestError, match='convert explicitly') as err:
        load_manifest(path)
    assert message in str(err.value)


def test_non_wav_file_rejected(make_manifest):
    path = make_manifest([clip_line(file='clips/bad.wav')])
    (path.parent / 'clips' / 'bad.wav').write_bytes(b'not audio')
    with pytest.raises(ManifestError, match='not a PCM WAV'):
        load_manifest(path)


def test_blank_lines_are_skipped_and_numbering_kept(make_manifest, tmp_path):
    write_wav(tmp_path / 'manifests' / 'clips' / 'ap-0001.wav', 2000)
    raw = '\n' + json.dumps(clip_line()) + '\n\n' + json.dumps(clip_line(gold_intent='NOPE', clip_id='x')) + '\n'
    with pytest.raises(ManifestError, match='line 4'):
        load_manifest(make_manifest([], raw=raw))


# --- label audit -------------------------------------------------------------------------------
# Reference clock 2026-12-01 (a Tuesday) in Los Angeles.

def _request(transcript, slots, **kw):
    base = dict(clip_id='r', file='clips/r.wav', category='date_time', gold_intent='CREATE_TASK',
                active_task=False, execution_phase=None, command_onset_ms=None, command_offset_ms=None,
                transcript=transcript, gold_slots=slots)
    base.update(kw)
    return clip_line(**base)


@pytest.mark.parametrize('transcript, slots, problem', [
    ('add my essay on thursday the 3rd at 4:30 pm', {'date': '2026-12-03', 'time': '16:30'}, None),
    ('add my essay on friday', {'date': '2026-12-03'}, 'is a Thursday, transcript says Friday'),
    ('add it on the 4th', {'date': '2026-12-03'}, 'is day 3, transcript says [4]'),
    ('add it on december 3', {'date': '2026-12-03'}, None),
    ('remind me tomorrow', {'date': '2026-12-02'}, None),
    ('remind me tomorrow', {'date': '2026-12-01'}, '"tomorrow" from 2026-12-01 is 2026-12-02'),
    ('remind me today at noon', {'date': '2026-12-01', 'time': '12:00'}, None),
    ('add it at 4 pm on thursday', {'date': '2026-12-03', 'time': '04:00'}, 'gold time 04:00, transcript says 16:00'),
    ('add it at 16:30 on thursday', {'date': '2026-12-03', 'time': '16:30'}, None),
    ('add it on thursday at four thirty', {'date': '2026-12-03', 'time': '16:30'}, 'write times as digits'),
    ('add it on monday', {'date': '2026-11-30'}, 'before the reference date'),
    ('add it to my calendar', {'date': '2026-12-03'}, 'no date words'),
    ('add it on thursday', {}, 'mentions a date but gold_slots has no date'),
    ('add it on thursday at 5 pm', {'date': '2026-12-03'}, 'mentions a time but gold_slots has no time'),
])
def test_audit_checks_labels_against_transcript_and_clock(make_manifest, transcript, slots, problem):
    issues = audit(load_manifest(make_manifest([_request(transcript, slots)])))
    if problem is None:
        assert issues == []
    else:
        assert len(issues) == 1 and problem in issues[0].message, issues


def test_audit_uses_the_last_value_in_a_correction(make_manifest):
    friday = audit(load_manifest(make_manifest([_request(
        'add it on thursday no actually friday at 3 pm no 4 pm',
        {'date': '2026-12-04', 'time': '16:00'}, category='mid_sentence_correction', gold_intent='CORRECT')])))
    assert friday == []
    wrong = audit(load_manifest(make_manifest([_request(
        'add it on thursday no actually friday', {'date': '2026-12-03'},
        clip_id='w', file='clips/w.wav', category='mid_sentence_correction', gold_intent='CORRECT')])))
    assert len(wrong) == 1 and 'transcript says Friday' in wrong[0].message


def test_audit_ignores_control_clips_without_slots(make_manifest):
    assert audit(load_manifest(make_manifest([clip_line(transcript='stop it on friday')]))) == []


def test_audit_cli(make_manifest, capsys):
    good = make_manifest([PLAN_EXAMPLE], wav_ms=3000)
    assert main(['audit', str(good)]) == 0
    out = capsys.readouterr().out
    assert '1 own clips' in out and 'labels OK' in out and '1 using default timezone' in out
    bad = make_manifest([_request('add it on friday', {'date': '2026-12-03'})])
    assert main(['audit', str(bad)]) == 1
    assert 'CHECK r: gold date 2026-12-03 is a Thursday' in capsys.readouterr().out
    (bad.parent / 'clips' / 'r.wav').unlink()
    assert main(['audit', str(bad)]) == 2
    assert main(['audit', str(bad), '--no-audio']) == 1
