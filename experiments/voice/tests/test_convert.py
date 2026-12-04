import json
import shutil
import wave

import pytest

from experiments.voice.eval import convert as conv
from experiments.voice.eval.audio import check_target, iter_frames
from experiments.voice.eval.convert import ConversionError, convert, main
from experiments.voice.tests.conftest import write_wav
from experiments.voice.tests.test_audio import as_samples, write_samples


def write_raw(path, raw, *, channels, width, rate=16_000):
    with wave.open(str(path), 'wb') as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(raw)
    return path


def read_all(path):
    return [s for _, f in iter_frames(path) for s in as_samples(f)][:check_target(path).samples]


def le16(*values):
    return b''.join(v.to_bytes(2, 'little', signed=True) for v in values)


@pytest.fixture
def no_ffmpeg(monkeypatch):
    monkeypatch.setattr(conv.shutil, 'which', lambda name: None)


def test_target_format_is_copied_byte_for_byte(tmp_path):
    src = write_samples(tmp_path / 'src.wav', [1, -2, 3] * 200)
    done = convert(src, tmp_path / 'out' / 'src.wav')
    assert done.method == 'copy' and done.output.read_bytes() == src.read_bytes()


def test_stereo_is_averaged_with_half_away_from_zero_rounding(tmp_path):
    raw = le16(100, 201, -100, -201, 1, 2, 32767, 32767, -32768, -32768)
    src = write_raw(tmp_path / 'st.wav', raw, channels=2, width=2)
    done = convert(src, tmp_path / 'st16.wav')
    assert done.method == 'pcm' and done.source_format == '16000 Hz, 2 ch, 16-bit'
    assert read_all(done.output) == [151, -151, 2, 32767, -32768]


def test_8_bit_unsigned_is_centred(tmp_path):
    src = write_raw(tmp_path / 'u8.wav', bytes([128, 255, 0]), channels=1, width=1)
    assert read_all(convert(src, tmp_path / 'o.wav').output) == [0, 127 << 8, -32768]


def test_24_and_32_bit_keep_the_top_16_bits(tmp_path):
    raw24 = b''.join(v.to_bytes(3, 'little', signed=True) for v in (0x7FFFFF, -1, -0x800000, 0x000100))
    src = write_raw(tmp_path / 's24.wav', raw24, channels=1, width=3)
    assert read_all(convert(src, tmp_path / 'o24.wav').output) == [32767, -1, -32768, 1]
    raw32 = b''.join(v.to_bytes(4, 'little', signed=True) for v in (0x7FFFFFFF, -0x80000000, 0x00010000))
    src = write_raw(tmp_path / 's32.wav', raw32, channels=1, width=4)
    assert read_all(convert(src, tmp_path / 'o32.wav').output) == [32767, -32768, 1]


def test_other_sample_rate_needs_ffmpeg(tmp_path, no_ffmpeg):
    src = write_wav(tmp_path / 'cd.wav', 100, rate=44_100)
    with pytest.raises(ConversionError, match='install ffmpeg'):
        convert(src, tmp_path / 'out.wav')
    assert not (tmp_path / 'out.wav').exists()


def test_non_wav_needs_ffmpeg(tmp_path, no_ffmpeg):
    src = tmp_path / 'rec.webm'
    src.write_bytes(b'\x1aE\xdf\xa3 not really webm')
    with pytest.raises(ConversionError, match='rec.webm needs resampling or decoding'):
        convert(src, tmp_path / 'rec.wav')


@pytest.mark.skipif(shutil.which('ffmpeg') is None,
                    reason='ffmpeg not installed: the resampling path is checked only where ffmpeg exists')
def test_ffmpeg_resamples_to_target(tmp_path):
    src = write_wav(tmp_path / 'cd.wav', 1000, rate=44_100, channels=2)
    done = convert(src, tmp_path / 'cd16.wav')
    assert done.method.startswith('ffmpeg') and abs(check_target(done.output).duration_ms - 1000) <= 1


def test_refuses_overwrite_self_and_missing(tmp_path):
    src = write_samples(tmp_path / 'a.wav', [0] * 320)
    out = write_samples(tmp_path / 'b.wav', [5] * 320)
    with pytest.raises(ConversionError, match='exists'):
        convert(src, out)
    assert as_samples(next(iter_frames(out))[1]) == [5] * 320  # untouched
    convert(src, out, overwrite=True)
    with pytest.raises(ConversionError, match='onto itself'):
        convert(src, src, overwrite=True)
    with pytest.raises(ConversionError, match='not found'):
        convert(tmp_path / 'missing.wav', tmp_path / 'm.wav')


def test_cli_converts_what_it_can_and_reports_failures(tmp_path, no_ffmpeg, capsys):
    good = write_raw(tmp_path / 'good.wav', le16(10, 20), channels=2, width=2)
    bad = write_wav(tmp_path / 'bad.wav', 100, rate=8000)
    assert main([str(good), str(bad), '--out-dir', str(tmp_path / 'out')]) == 1
    captured = capsys.readouterr()
    assert 'good.wav [16000 Hz, 2 ch, 16-bit]' in captured.out and 'via pcm' in captured.out
    assert '0 ms, 16000 Hz, 1 ch' in captured.out
    assert 'FAILED' in captured.err and 'bad.wav' in captured.err
    assert read_all(tmp_path / 'out' / 'good.wav') == [15]
    # one log line per successful conversion; file names only, no local paths
    (record,) = [json.loads(line) for line in (tmp_path / 'out' / 'conversion_log.jsonl').read_text().splitlines()]
    assert record['source'] == 'good.wav' and record['output'] == 'good.wav' and record['method'] == 'pcm'
    assert (record['sample_rate'], record['channels'], record['source_format']) == (16000, 1, '16000 Hz, 2 ch, 16-bit')
    assert len(record['source_sha256']) == len(record['output_sha256']) == 64
    assert str(tmp_path) not in json.dumps(record)
    assert main([str(good), '--out-dir', str(tmp_path / 'out')]) == 1  # exists, no --overwrite
    assert main([str(good), '--out-dir', str(tmp_path / 'out'), '--overwrite']) == 0


def test_cli_rejects_two_sources_with_the_same_name(tmp_path):
    (tmp_path / 'x').mkdir()
    a = write_samples(tmp_path / 'x' / 'same.wav', [0])
    b = write_samples(tmp_path / 'same.wav', [0])
    with pytest.raises(SystemExit):
        main([str(a), str(b), '--out-dir', str(tmp_path / 'out')])
