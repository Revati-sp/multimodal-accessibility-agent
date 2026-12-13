import { describe, expect, it, vi } from 'vitest';
import { encodeWavPcm16, floatChunksToWav16k } from '../src/speech/wav';
import { createWhisperSpeechAdapter, postWav, type WavCapture } from '../src/speech/whisperSpeech';

function wavCapture(wav: Uint8Array): () => WavCapture {
  return () => ({
    ready: Promise.resolve(),
    stop: async () => wav,
    abort() {},
  });
}

describe('Whisper microphone adapter', () => {
  it('encodes 16 kHz mono 16-bit WAV', () => {
    const wav = floatChunksToWav16k([new Float32Array(16_000)], 16_000);
    expect(wav.byteLength).toBe(44 + 32_000);
    expect(String.fromCharCode(...wav.slice(0, 4))).toBe('RIFF');
    expect(String.fromCharCode(...wav.slice(8, 12))).toBe('WAVE');
    const view = new DataView(wav.buffer);
    expect(view.getUint16(20, true)).toBe(1);
    expect(view.getUint16(22, true)).toBe(1);
    expect(view.getUint32(24, true)).toBe(16_000);
    expect(view.getUint16(34, true)).toBe(16);
  });

  it('posts the recording and returns the transcript', async () => {
    const wav = encodeWavPcm16(new Int16Array(1600));
    const fetchImpl = vi.fn(async (_url: string, init?: RequestInit) => {
      expect(String(init?.body)).not.toContain('/api/v1/tasks');
      return new Response(
        JSON.stringify({
          transcript: 'Read my assignment deadline',
          model: 'faster-whisper-small',
          audio_ms: 100,
          latency_ms: 20,
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    });
    const finals: string[] = [];
    const errors: string[] = [];
    const adapter = createWhisperSpeechAdapter({
      baseUrl: 'http://gw.test',
      fetchImpl: fetchImpl as unknown as typeof fetch,
      capture: wavCapture(wav),
    });
    const session = adapter.start({
      onStart() {},
      onInterim() {},
      onFinal(text) {
        finals.push(text);
      },
      onError(code) {
        errors.push(code);
      },
      onEnd() {},
    });
    session.stop();
    await vi.waitFor(() => expect(finals).toEqual(['Read my assignment deadline']));
    expect(errors).toEqual([]);
    expect(fetchImpl).toHaveBeenCalledOnce();
    const [url, init] = fetchImpl.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://gw.test/api/v1/speech/transcribe');
    expect(init.method).toBe('POST');
    expect((init.headers as Record<string, string>)['Content-Type']).toBe('audio/wav');
    expect(String(url)).not.toContain('/api/v1/tasks');
  });

  it('reports a failed recognizer without a transcript', async () => {
    const wav = encodeWavPcm16(new Int16Array(1600));
    const fetchImpl = vi.fn(async () => new Response(JSON.stringify({ detail: 'transcription failed' }), { status: 503 }));
    const errors: string[] = [];
    const adapter = createWhisperSpeechAdapter({
      baseUrl: '',
      fetchImpl: fetchImpl as unknown as typeof fetch,
      capture: wavCapture(wav),
    });
    const session = adapter.start({
      onStart() {},
      onInterim() {},
      onFinal() {
        throw new Error('should not accept a transcript');
      },
      onError(code) {
        errors.push(code);
      },
      onEnd() {},
    });
    session.stop();
    await vi.waitFor(() => expect(errors).toEqual(['other']));
  });
});

describe('postWav', () => {
  it('rejects an oversized response status without calling another route', async () => {
    const fetchImpl = vi.fn(async () => new Response(JSON.stringify({ detail: 'audio is larger than 60 seconds' }), { status: 422 }));
    await expect(postWav({ baseUrl: 'http://gw.test', fetchImpl: fetchImpl as unknown as typeof fetch }, new Uint8Array(44))).rejects.toMatchObject({
      kind: 'validation',
    });
    expect(fetchImpl).toHaveBeenCalledOnce();
  });
});
