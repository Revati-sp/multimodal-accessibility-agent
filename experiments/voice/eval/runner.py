"""Run voice systems on a manifest and write the results (team plan, sections 5–6).

    PYTHONPATH=. python -m experiments.voice.eval.runner \\
        --manifest experiments/voice/manifests/pilot.jsonl --systems M1,M1-F,E1 [--mode realtime]

Modes:
- ``realtime`` (default, for results): a producer thread releases each 20 ms frame when its end has
  been "played" (wall time = playback start + audio_end_ms). The system is fed frames in order;
  if it is slower than real time, frames queue up and the lag shows in its latency.
- ``virtual`` (for tests and quick checks): no sleeping. A virtual clock does the same arithmetic:
  a frame is available at its audio end; the system starts it when both it and the frame are
  ready; the clock advances by the measured compute time.

In both modes the RUNNER stamps ``emitted_wall_ms`` on every detection when it is returned.
The manifest is audited first and the run is refused if labels disagree with transcripts, unless
``--allow-label-issues``. Systems that cannot load are recorded ``NOT_RUN`` with the reason; a
clip that raises is recorded ``ERROR`` and the run continues. Real systems are never given gold
labels; only test doubles are primed with the clip.
"""
from __future__ import annotations

import argparse
import dataclasses
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any, Sequence

from experiments.voice.eval.audio import iter_frames
from experiments.voice.eval.trial import ERROR, NOT_RUN, OK, TrialResult
from experiments.voice.interface import Detection, VoiceSystem, reset_for_trial, system_info
from experiments.voice.manifest import Clip, Manifest, audit, load_manifest
from experiments.voice.systems import SystemUnavailable, load_system

MODES = ('realtime', 'virtual')
DEFAULT_RESULTS = Path('experiments/voice/results')


class RunRefused(RuntimeError):
    pass


def run_trial(system: VoiceSystem, manifest: Manifest, clip: Clip, *, mode: str = 'realtime',
              repeat: int = 0) -> TrialResult:
    if mode not in MODES:
        raise ValueError(f'mode must be one of {MODES}')
    info = system_info(system)
    test_double = bool(getattr(system, 'is_test_double', False))
    result = TrialResult(clip=clip, system=system.name, repeat=repeat, status=OK, mode=mode,
                         test_double=test_double, system_version=str(info.get('version', '')),
                         inference=str(info.get('inference', '')))
    try:
        # Frames are read before the clock starts, so disk I/O is not timed.
        frames = list(iter_frames(manifest.audio_path(clip), expected_ms=clip.duration_ms))
    except Exception as exc:  # noqa: BLE001 - e.g. the file changed after the manifest was loaded
        return _failed(result, exc, 'audio')
    result.frames = len(frames)
    try:
        if test_double:
            system.prime(clip)  # only fakes may see the gold labels
        reset_for_trial(system, active_task=clip.active_task, reference_clock=clip.reference_clock,
                        timezone=clip.timezone, execution_phase=clip.execution_phase)
    except Exception as exc:  # noqa: BLE001 - recorded, not raised
        return _failed(result, exc, 'reset')
    (_realtime if mode == 'realtime' else _virtual)(system, frames, result)
    return result


def _accept(out: Any, stamp_ms: float, result: TrialResult) -> None:
    if not isinstance(out, list) or not all(isinstance(d, Detection) for d in out):
        raise TypeError(f'feed()/finish() must return list[Detection], got {type(out).__name__}')
    # The runner's stamp always wins: a system cannot report its own (possibly optimistic) time.
    result.detections += [dataclasses.replace(d, emitted_wall_ms=round(stamp_ms, 3)) for d in out]


def _virtual(system: VoiceSystem, frames: list[tuple[int, bytes]], result: TrialResult) -> None:
    clock = 0.0
    try:
        for end_ms, frame in frames:
            start = max(clock, end_ms)
            result.max_queue_lag_ms = max(result.max_queue_lag_ms, start - end_ms)
            c0 = time.perf_counter()
            out = system.feed(frame, end_ms)
            spent = (time.perf_counter() - c0) * 1000
            result.processing_ms += spent
            clock = start + spent
            _accept(out, clock, result)
        c0 = time.perf_counter()
        out = system.finish()
        spent = (time.perf_counter() - c0) * 1000
        result.processing_ms += spent
        clock = max(clock, frames[-1][0]) + spent
        _accept(out, clock, result)
    except Exception as exc:  # noqa: BLE001
        _failed(result, exc, 'run')
    result.wall_total_ms = clock


def _realtime(system: VoiceSystem, frames: list[tuple[int, bytes]], result: TrialResult) -> None:
    released: queue.Queue = queue.Queue()
    stop = threading.Event()
    t0 = time.perf_counter()

    def release() -> None:
        for end_ms, frame in frames:
            delay = t0 + end_ms / 1000 - time.perf_counter()
            if delay > 0 and stop.wait(delay):
                return
            released.put((end_ms, frame))
        released.put(None)

    producer = threading.Thread(target=release, name='voice-replay', daemon=True)
    producer.start()
    try:
        while (item := released.get()) is not None:
            end_ms, frame = item
            c0 = time.perf_counter()
            result.max_queue_lag_ms = max(result.max_queue_lag_ms, (c0 - t0) * 1000 - end_ms)
            out = system.feed(frame, end_ms)
            c1 = time.perf_counter()
            result.processing_ms += (c1 - c0) * 1000
            _accept(out, (c1 - t0) * 1000, result)
        c0 = time.perf_counter()
        out = system.finish()
        c1 = time.perf_counter()
        result.processing_ms += (c1 - c0) * 1000
        _accept(out, (c1 - t0) * 1000, result)
    except Exception as exc:  # noqa: BLE001
        _failed(result, exc, 'run')
    finally:
        stop.set()
        producer.join()
    result.wall_total_ms = (time.perf_counter() - t0) * 1000


def _failed(result: TrialResult, exc: BaseException, where: str) -> TrialResult:
    result.status = ERROR
    result.error = f'{where}: {type(exc).__name__}: {str(exc)[:300]}'
    return result


def run(manifest: Manifest, system_names: Sequence[str], *, mode: str = 'realtime', repeats: int = 1,
        warmup: int = 1, limit: int | None = None, allow_label_issues: bool = False,
        system_kwargs: dict[str, dict[str, Any]] | None = None, log=print) -> dict[str, Any]:
    """Run every system on every clip; return trials and per-system info (not yet written)."""
    if repeats < 1 or warmup < 0:
        raise ValueError('repeats must be >= 1 and warmup >= 0')
    issues = audit(manifest)
    if issues and not allow_label_issues:
        listed = '; '.join(f'{i.clip_id}: {i.message}' for i in issues[:5])
        raise RunRefused(f'{len(issues)} label issue(s) ({listed}). Fix them, or pass '
                         '--allow-label-issues after a second reviewer has confirmed the labels.')
    clips = manifest.clips[:limit] if limit else manifest.clips
    trials: list[TrialResult] = []
    systems: dict[str, dict[str, Any]] = {}
    for name in system_names:
        try:
            system = load_system(name, **(system_kwargs or {}).get(name, {}))
        except SystemUnavailable as exc:
            systems[name] = _not_run(name, str(exc), clips, trials, mode)
            log(f'{name}: NOT_RUN ({exc})')
            continue
        except Exception as exc:  # noqa: BLE001 - a model that fails to initialise is NOT_RUN, not a crash
            reason = f'{name}: initialisation failed: {type(exc).__name__}: {str(exc)[:300]}'
            systems[name] = _not_run(name, reason, clips, trials, mode)
            log(reason)
            continue
        info = system_info(system)
        gpu_reset = _reset_gpu_peak()
        # Warm-up trials (model loading, caches) are run separately and never scored.
        warm = [run_trial(system, manifest, clips[0], mode=mode, repeat=-1) for _ in range(warmup)]
        done = []
        for repeat in range(repeats):
            for clip in clips:
                trial = run_trial(system, manifest, clip, mode=mode, repeat=repeat)
                trial.system = name  # rows are keyed by the registry name given on the command line
                done.append(trial)
        trials += done
        systems[name] = {'status': OK, 'info': info, 'test_double': bool(getattr(system, 'is_test_double', False)),
                         'warmup_trials': len(warm), 'warmup_errors': sum(t.status != OK for t in warm),
                         'peak_rss_mb': _peak_rss_mb(), 'peak_gpu_mb': _peak_gpu_mb() if gpu_reset else None}
        log(f'{name}: {len(done)} trials, {sum(t.status == ERROR for t in done)} errors')
    return {'trials': trials, 'systems': systems, 'clips': clips, 'issues': issues, 'mode': mode,
            'repeats': repeats, 'warmup': warmup}


def _not_run(name: str, reason: str, clips, trials: list[TrialResult], mode: str) -> dict[str, Any]:
    trials += [TrialResult(clip=c, system=name, repeat=0, status=NOT_RUN, mode=mode, error=reason) for c in clips]
    return {'status': NOT_RUN, 'reason': reason, 'info': {'system': name}}


def _reset_gpu_peak() -> bool:
    torch = sys.modules.get('torch')  # only if a system already imported it; never import it here
    try:
        if torch is not None and torch.cuda.is_available():
            torch.cuda.reset_peak_memory_stats()
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _peak_gpu_mb() -> float | None:
    torch = sys.modules.get('torch')
    try:
        return round(torch.cuda.max_memory_allocated() / 2**20, 1)
    except Exception:  # noqa: BLE001
        return None


def _peak_rss_mb() -> float | None:
    """Peak resident memory of this process so far (cumulative across systems run before)."""
    try:
        import resource
    except ImportError:  # Windows
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / 2**20 if sys.platform == 'darwin' else peak / 1024, 1)


def _parse_system_args(values: list[str]) -> dict[str, dict[str, Any]]:
    """--system-arg ORACLE.delay_ms=300 -> {'ORACLE': {'delay_ms': 300}} (numbers parsed)."""
    out: dict[str, dict[str, Any]] = {}
    for item in values:
        target, eq, value = item.partition('=')
        system, dot, key = target.partition('.')
        if not (eq and dot and system and key):
            raise ValueError(f'--system-arg must look like NAME.key=value, got {item!r}')
        for cast in (int, float):
            try:
                value = cast(value)
                break
            except ValueError:
                continue
        out.setdefault(system, {})[key] = value
    return out


def main(argv: list[str] | None = None) -> int:
    from experiments.voice.eval.report import write_run  # late import: report imports this module's types

    parser = argparse.ArgumentParser(description='Run voice systems on a clip manifest.')
    parser.add_argument('--manifest', required=True, type=Path)
    parser.add_argument('--systems', required=True, help='comma-separated names from systems.REGISTRY')
    parser.add_argument('--mode', choices=MODES, default='realtime')
    parser.add_argument('--repeats', type=int, default=1)
    parser.add_argument('--warmup', type=int, default=1, help='unscored warm-up trials per system (default 1)')
    parser.add_argument('--limit', type=int, help='only the first N clips (smoke checks)')
    parser.add_argument('--window-ms', type=float, default=3000, help='observation window for missed commands')
    parser.add_argument('--out', type=Path, default=DEFAULT_RESULTS)
    parser.add_argument('--system-arg', action='append', default=[], help='NAME.key=value passed to the system')
    parser.add_argument('--allow-label-issues', action='store_true')
    args = parser.parse_args(argv)

    manifest = load_manifest(args.manifest)
    try:
        outcome = run(manifest, [s.strip() for s in args.systems.split(',') if s.strip()], mode=args.mode,
                      repeats=args.repeats, warmup=args.warmup, limit=args.limit,
                      allow_label_issues=args.allow_label_issues,
                      system_kwargs=_parse_system_args(args.system_arg))
    except RunRefused as exc:
        print(f'REFUSED: {exc}', file=sys.stderr)
        return 2
    run_dir = write_run(outcome, manifest, out_root=args.out, window_ms=args.window_ms,
                        command=' '.join(sys.argv if argv is None else ['runner', *argv]))
    print(f'results: {run_dir}')
    print((run_dir / 'tables.md').read_text())
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
