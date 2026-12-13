import { afterEach, describe, expect, it, vi } from 'vitest';
import { createBrowserSpeechAdapter } from '../src/speech/speechInput';

class FakeRecognition {
  static latest: FakeRecognition | undefined;
  lang = '';
  continuous = false;
  interimResults = false;
  onstart: (() => void) | null = null;
  onresult: ((event: {
    resultIndex: number;
    results: { length: number; [index: number]: { isFinal: boolean; length: number; 0: { transcript: string } } };
  }) => void) | null = null;
  onerror: ((event: { error: string }) => void) | null = null;
  onend: (() => void) | null = null;
  starts = 0;

  constructor() {
    FakeRecognition.latest = this;
  }

  start() {
    this.starts += 1;
    this.onstart?.();
  }

  stop() {
    this.onend?.();
  }

  abort() {
    this.onerror?.({ error: 'aborted' });
    this.onend?.();
  }

  emit(transcript: string, isFinal: boolean) {
    this.onresult?.({
      resultIndex: 0,
      results: { length: 1, 0: { isFinal, length: 1, 0: { transcript } } },
    });
  }
}

function installRecognition() {
  const w = window as unknown as { SpeechRecognition?: new () => FakeRecognition };
  w.SpeechRecognition = FakeRecognition;
}

describe('browser speech dictation', () => {
  afterEach(() => {
    vi.useRealTimers();
    delete (window as unknown as { SpeechRecognition?: unknown }).SpeechRecognition;
    FakeRecognition.latest = undefined;
  });

  it('keeps listening through a pause and keeps the words already heard', () => {
    vi.useFakeTimers();
    installRecognition();
    const finals: string[] = [];
    let ended = 0;
    const errors: string[] = [];
    const session = createBrowserSpeechAdapter().start(
      {
        onStart() {},
        onInterim() {},
        onFinal(text) {
          finals.push(text);
        },
        onError(code) {
          errors.push(code);
        },
        onEnd() {
          ended += 1;
        },
      },
      { untilStopped: true },
    );
    const recognition = FakeRecognition.latest;
    expect(recognition?.continuous).toBe(true);
    recognition?.emit('Read my assignment', false);
    recognition?.onerror?.({ error: 'no-speech' });
    recognition?.onend?.();
    expect(finals).toEqual([]);
    expect(errors).toEqual([]);
    expect(ended).toBe(0);
    vi.advanceTimersByTime(150);
    expect(recognition?.starts).toBe(2);
    recognition?.emit('deadline and add it to my calendar', true);
    session.stop();
    expect(finals).toEqual(['Read my assignment deadline and add it to my calendar']);
    expect(ended).toBe(1);
  });

  it('still ends a short command after one phrase', () => {
    installRecognition();
    const finals: string[] = [];
    let ended = 0;
    createBrowserSpeechAdapter().start({
      onStart() {},
      onInterim() {},
      onFinal(text) {
        finals.push(text);
      },
      onError() {},
      onEnd() {
        ended += 1;
      },
    });
    const recognition = FakeRecognition.latest;
    expect(recognition?.continuous).toBe(false);
    recognition?.emit('pause', true);
    recognition?.onend?.();
    expect(finals).toEqual(['pause']);
    expect(ended).toBe(1);
    expect(recognition?.starts).toBe(1);
  });
});
