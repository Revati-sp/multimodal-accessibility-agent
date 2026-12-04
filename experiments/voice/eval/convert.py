"""Explicitly convert audio to the experiment format: 16 kHz, mono, 16-bit PCM WAV.

    PYTHONPATH=. python -m experiments.voice.eval.convert SRC [SRC ...] --out-dir DIR [--overwrite]

- A PCM WAV that is already 16 kHz only needs channel averaging and/or bit-depth change; that is
  done here in pure Python (no extra packages), so the result is the same on every machine.
- Anything else (another sample rate, FLAC, MP3, M4A, WebM, float WAV) is converted with ffmpeg,
  if it is installed. The ffmpeg version is printed so it can be recorded with the data.
- A source that is already in the target format is copied unchanged.
- Existing outputs are never overwritten unless --overwrite is given, and a file is never
  converted onto itself.
- Every conversion is appended to a log (default ``<out-dir>/conversion_log.jsonl``): file names,
  method, source format, output duration / sample rate / channels and SHA-256 of both files.
  Only file names are logged, not full local paths.
"""
from __future__ import annotations

import argparse
import array
import hashlib
import json
import shutil
import subprocess
import sys
import wave
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from experiments.voice.eval.audio import AudioFormatError, check_target, read_info
from experiments.voice.interface import SAMPLE_RATE, SAMPLE_WIDTH


class ConversionError(RuntimeError):
    pass


@dataclass(frozen=True)
class Converted:
    source: Path
    output: Path
    method: str          # 'copy' | 'pcm' | 'ffmpeg <version>'
    source_format: str   # e.g. '16000 Hz, 2 ch, 24-bit' or 'not a PCM WAV'
    duration_ms: int     # of the output
    sample_rate: int
    channels: int

    def log_record(self) -> dict:
        return {
            'converted_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'source': self.source.name, 'source_sha256': _sha256(self.source),
            'source_format': self.source_format, 'method': self.method,
            'output': self.output.name, 'output_sha256': _sha256(self.output),
            'duration_ms': self.duration_ms, 'sample_rate': self.sample_rate, 'channels': self.channels,
        }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def convert(source: str | Path, output: str | Path, *, overwrite: bool = False) -> Converted:
    source, output = Path(source), Path(output)
    if not source.is_file():
        raise ConversionError(f'not found: {source}')
    if source.resolve() == output.resolve():
        raise ConversionError(f'refusing to convert {source.name} onto itself')
    if output.exists() and not overwrite:
        raise ConversionError(f'{output} exists (use --overwrite)')
    output.parent.mkdir(parents=True, exist_ok=True)

    try:
        info = read_info(source)
    except AudioFormatError:
        info = None
    if info is not None and info.is_target:
        shutil.copyfile(source, output)
        method = 'copy'
    elif info is not None and info.rate == SAMPLE_RATE:
        _pcm_to_target(source, output)
        method = 'pcm'
    else:
        method = _ffmpeg(source, output)
    try:
        result = check_target(output)
    except AudioFormatError as exc:
        output.unlink(missing_ok=True)
        raise ConversionError(f'conversion of {source.name} did not produce the target format: {exc}') from None
    return Converted(source, output, method, info.describe() if info else 'not a PCM WAV',
                     result.duration_ms, result.rate, result.channels)


def _pcm_to_target(source: Path, output: Path) -> None:
    """Average channels and requantize to 16-bit. Same sample rate, so no resampling."""
    with wave.open(str(source), 'rb') as w:
        channels, width, raw = w.getnchannels(), w.getsampwidth(), w.readframes(w.getnframes())
    values = _decode(raw, width)
    if channels > 1:
        # Integer average per sample frame, rounded half away from zero.
        values = [_round_div(sum(values[i:i + channels]), channels) for i in range(0, len(values), channels)]
    out = array.array('h', values)
    if sys.byteorder == 'big':
        out.byteswap()
    with wave.open(str(output), 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(SAMPLE_WIDTH)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(out.tobytes())


def _decode(raw: bytes, width: int) -> list[int]:
    """PCM bytes -> signed 16-bit range ints (little-endian WAV)."""
    if width == 1:   # unsigned 8-bit
        return [(b - 128) << 8 for b in raw]
    if width == 2:
        data = array.array('h')
        data.frombytes(raw)
        if sys.byteorder == 'big':
            data.byteswap()
        return data.tolist()
    if width in (3, 4):  # keep the top 16 bits (truncation toward minus infinity)
        shift = 8 * width - 16
        return [int.from_bytes(raw[i:i + width], 'little', signed=True) >> shift
                for i in range(0, len(raw), width)]
    raise ConversionError(f'unsupported sample width {width} bytes')


def _round_div(total: int, n: int) -> int:
    q, r = divmod(abs(total), n)
    q += 1 if 2 * r >= n else 0
    return q if total >= 0 else -q


def _ffmpeg(source: Path, output: Path) -> str:
    exe = shutil.which('ffmpeg')
    if exe is None:
        raise ConversionError(f'{source.name} needs resampling or decoding: install ffmpeg '
                              '(macOS: brew install ffmpeg) and run again')
    version = subprocess.run([exe, '-version'], capture_output=True, text=True).stdout.split('\n', 1)[0]
    result = subprocess.run(
        [exe, '-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-i', str(source),
         '-vn', '-ac', '1', '-ar', str(SAMPLE_RATE), '-c:a', 'pcm_s16le', str(output)],
        capture_output=True, text=True)
    if result.returncode != 0:
        output.unlink(missing_ok=True)
        raise ConversionError(f'ffmpeg failed on {source.name}: {result.stderr.strip()[:300]}')
    return f'ffmpeg ({version.strip()})'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('sources', nargs='+', type=Path)
    parser.add_argument('--out-dir', required=True, type=Path)
    parser.add_argument('--overwrite', action='store_true')
    parser.add_argument('--log', type=Path, help='conversion log (default: <out-dir>/conversion_log.jsonl)')
    args = parser.parse_args(argv)
    names = [s.stem for s in args.sources]
    if len(set(names)) != len(names):
        parser.error('two sources have the same name; they would write the same output')
    log = args.log or args.out_dir / 'conversion_log.jsonl'
    failures = 0
    for source in args.sources:
        try:
            done = convert(source, args.out_dir / f'{source.stem}.wav', overwrite=args.overwrite)
        except ConversionError as exc:
            failures += 1
            print(f'FAILED {source}: {exc}', file=sys.stderr)
            continue
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open('a', encoding='utf-8') as f:
            f.write(json.dumps(done.log_record()) + '\n')
        print(f'{done.source} [{done.source_format}] -> {done.output} via {done.method}, '
              f'{done.duration_ms} ms, {done.sample_rate} Hz, {done.channels} ch')
    if failures < len(args.sources):
        print(f'log: {log}')
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
