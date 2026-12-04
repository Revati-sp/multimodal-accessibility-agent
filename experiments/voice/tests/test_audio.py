import array
import sys
import wave

import pytest

from experiments.voice.eval.audio import AudioFormatError, check_target, frame_count, iter_frames, read_info
from experiments.voice.interface import FRAME_BYTES, FRAME_MS, FRAME_SAMPLES
from experiments.voice.manifest import ManifestError, load_manifest
from experiments.voice.tests.conftest import clip_line, write_wav


def write_samples(path, samples, rate=16_000):
    data = array.array('h', samples)
    if sys.byteorder == 'big':
        data.byteswap()
    with wave.open(str(path), 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(data.tobytes())
    return path


def as_samples(frame):
    data = array.array('h')
    data.frombytes(frame)
    if sys.byteorder == 'big':
        data.byteswap()
    return data.tolist()


@pytest.mark.parametrize('samples, frames', [(0, 0), (1, 1), (320, 1), (321, 2), (32_000, 100)])
def test_frame_count_rounds_up(samples, frames):
    assert frame_count(samples) == frames


def test_frames_are_exact_consecutive_and_last_one_padded(tmp_path):
    samples = [(i % 2000) - 1000 for i in range(32_160)]  # 2010 ms: 100.5 frames
    path = write_samples(tmp_path / 'a.wav', samples)
    frames = list(iter_frames(path, expected_ms=2010))
    assert len(frames) == 101
    assert [t for t, _ in frames] == list(range(FRAME_MS, 102 * FRAME_MS, FRAME_MS))  # frame ENDS
    assert all(len(f) == FRAME_BYTES for _, f in frames)
    decoded = [s for _, f in frames for s in as_samples(f)]
    assert decoded[:len(samples)] == samples          # nothing changed or dropped
    assert decoded[len(samples):] == [0] * (101 * FRAME_SAMPLES - len(samples))  # zero padding only


def test_exact_multiple_has_no_padding_frame(tmp_path):
    path = write_samples(tmp_path / 'b.wav', [7] * 640)
    frames = list(iter_frames(path))
    assert len(frames) == 2 and as_samples(frames[-1][1]) == [7] * 320


def test_changed_file_is_detected(tmp_path):
    path = write_wav(tmp_path / 'c.wav', 1000)
    with pytest.raises(AudioFormatError, match='manifest said 2000 ms'):
        list(iter_frames(path, expected_ms=2000))


@pytest.mark.parametrize('kwargs, message', [({'rate': 8000}, '8000 Hz'), ({'channels': 2}, '2 ch'),
                                             ({'width': 1}, '8-bit')])
def test_wrong_format_is_rejected_not_converted(tmp_path, kwargs, message):
    path = write_wav(tmp_path / 'd.wav', 100, **kwargs)
    with pytest.raises(AudioFormatError, match='convert explicitly') as err:
        list(iter_frames(path))
    assert message in str(err.value)


def test_empty_missing_and_non_wav(tmp_path):
    with pytest.raises(AudioFormatError, match='no audio'):
        check_target(write_samples(tmp_path / 'e.wav', []))
    with pytest.raises(AudioFormatError, match='audio not found'):
        read_info(tmp_path / 'nope.wav')
    (tmp_path / 'f.wav').write_bytes(b'RIFF junk')
    with pytest.raises(AudioFormatError, match='not a PCM WAV'):
        read_info(tmp_path / 'f.wav')


def test_manifest_rejects_empty_audio(make_manifest):
    path = make_manifest([clip_line(command_onset_ms=None, command_offset_ms=None, gold_intent='CONVERSATION',
                                    category='backchannel')])
    write_samples(path.parent / 'clips' / 'ap-0001.wav', [])
    with pytest.raises(ManifestError, match='line 1: clips/ap-0001.wav: no audio'):
        load_manifest(path)
