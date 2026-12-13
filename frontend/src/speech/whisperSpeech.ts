/**
 * Records one utterance and sends it to POST /api/v1/speech/transcribe.
 * The returned text is a transcript only. This adapter never creates a task.
 */
import { ApiError, errorFromStatus } from '../api/errors';
import type { TokenProvider } from '../api/client';
import { INSTRUCTION_MAX_LENGTH } from '../api/contracts';
import type { SpeechInputAdapter, SpeechInputCallbacks, SpeechInputErrorCode } from './speechInput';
import { floatChunksToWav16k } from './wav';

const MIN_WAV_BYTES = 44 + 3200; // 100 ms of 16 kHz mono 16-bit PCM

export interface TranscriptPayload {
  transcript: string;
  model: string;
  audio_ms: number;
  latency_ms: number;
}

export interface WavCapture {
  ready: Promise<void>;
  stop(): Promise<Uint8Array>;
  abort(): void;
}

export interface WhisperAdapterOptions {
  baseUrl: string;
  timeoutMs?: number;
  getToken?: TokenProvider;
  fetchImpl?: typeof fetch;
  /** Test double. The default opens the microphone. */
  capture?: () => WavCapture;
}

function microphoneSupported(): boolean {
  return typeof navigator !== 'undefined' && typeof navigator.mediaDevices?.getUserMedia === 'function';
}

export function parseTranscriptPayload(raw: unknown): TranscriptPayload {
  if (typeof raw !== 'object' || raw === null) throw new ApiError('contract', 'Transcript response was not an object');
  const body = raw as Record<string, unknown>;
  if (typeof body.transcript !== 'string') throw new ApiError('contract', 'Transcript response had no transcript');
  if (typeof body.model !== 'string' || !body.model) throw new ApiError('contract', 'Transcript response had no model');
  if (typeof body.audio_ms !== 'number' || typeof body.latency_ms !== 'number') {
    throw new ApiError('contract', 'Transcript response had no timing');
  }
  return { transcript: body.transcript, model: body.model, audio_ms: body.audio_ms, latency_ms: body.latency_ms };
}

export async function postWav(options: WhisperAdapterOptions, wav: Uint8Array): Promise<TranscriptPayload> {
  const fetchImpl = options.fetchImpl ?? ((input, init) => fetch(input, init));
  const headers: Record<string, string> = { Accept: 'application/json', 'Content-Type': 'audio/wav' };
  const token = options.getToken ? await options.getToken() : null;
  if (token) headers.Authorization = `Bearer ${token}`;
  const controller = new AbortController();
  const timeoutMs = options.timeoutMs ?? 120_000;
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);
  const base = options.baseUrl.replace(/\/+$/, '');
  let response: Response;
  try {
    const copy = new ArrayBuffer(wav.byteLength);
    new Uint8Array(copy).set(wav);
    response = await fetchImpl(`${base}/api/v1/speech/transcribe`, {
      method: 'POST',
      headers,
      body: new Blob([copy], { type: 'audio/wav' }),
      signal: controller.signal,
    });
  } catch {
    throw timedOut
      ? new ApiError('timeout', `No response after ${Math.round(timeoutMs / 1000)} seconds`)
      : new ApiError('network', 'Network request failed');
  } finally {
    clearTimeout(timer);
  }
  const text = await response.text();
  let parsed: unknown;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      if (response.ok) throw new ApiError('contract', 'Transcript response was not JSON', response.status);
    }
  }
  if (!response.ok) throw errorFromStatus(response.status, parsed);
  return parseTranscriptPayload(parsed);
}

/** Opens the microphone and collects 16 kHz WAV until stop or abort. Does not upload. */
export function startMicrophoneWavCapture(): WavCapture {
  let aborted = false;
  let ctx: AudioContext | undefined;
  let stream: MediaStream | undefined;
  let processor: ScriptProcessorNode | undefined;
  const chunks: Float32Array[] = [];
  let inputRate = 48_000;

  const ready = (async () => {
    if (!microphoneSupported()) throw new DOMException('microphone unavailable', 'NotFoundError');
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
    });
    if (aborted) {
      stream.getTracks().forEach((track) => track.stop());
      throw new DOMException('aborted', 'AbortError');
    }
    ctx = new AudioContext();
    inputRate = ctx.sampleRate;
    const source = ctx.createMediaStreamSource(stream);
    processor = ctx.createScriptProcessor(4096, 1, 1);
    processor.onaudioprocess = (event) => {
      if (aborted) return;
      chunks.push(new Float32Array(event.inputBuffer.getChannelData(0)));
    };
    const mute = ctx.createGain();
    mute.gain.value = 0;
    source.connect(processor);
    processor.connect(mute);
    mute.connect(ctx.destination);
  })();

  const release = () => {
    processor?.disconnect();
    stream?.getTracks().forEach((track) => track.stop());
    void ctx?.close();
    processor = undefined;
    stream = undefined;
    ctx = undefined;
  };

  return {
    ready,
    async stop() {
      await ready;
      release();
      return floatChunksToWav16k(chunks, inputRate);
    },
    abort() {
      aborted = true;
      release();
    },
  };
}

function errorCode(err: unknown): SpeechInputErrorCode {
  if (err instanceof DOMException && (err.name === 'NotAllowedError' || err.name === 'SecurityError')) return 'not-allowed';
  if (err instanceof DOMException && err.name === 'AbortError') return 'aborted';
  if (err instanceof ApiError && (err.kind === 'network' || err.kind === 'timeout')) return 'network';
  if (err instanceof DOMException) return 'audio-capture';
  return 'other';
}

export function createWhisperSpeechAdapter(options: WhisperAdapterOptions): SpeechInputAdapter {
  const open = options.capture ?? startMicrophoneWavCapture;
  return {
    id: 'whisper',
    label: 'Whisper on the local gateway',
    supported: options.capture ? true : microphoneSupported(),
    start(callbacks: SpeechInputCallbacks) {
      let settled = false;
      let abortRequested = false;
      let capture: WavCapture | undefined;
      const finish = (code?: SpeechInputErrorCode, transcript?: string) => {
        if (settled) return;
        settled = true;
        if (transcript) callbacks.onFinal(transcript);
        else if (code) callbacks.onError(code);
        callbacks.onEnd();
      };
      const opening = (async () => {
        const next = open();
        capture = next;
        if (abortRequested) {
          next.abort();
          return;
        }
        await next.ready;
        if (!settled) callbacks.onStart();
      })();
      void opening.catch((err: unknown) => finish(errorCode(err)));
      return {
        stop() {
          void (async () => {
            try {
              await opening;
              if (!capture || settled) return;
              const wav = await capture.stop();
              if (wav.byteLength < MIN_WAV_BYTES) {
                finish('no-speech');
                return;
              }
              const result = await postWav(options, wav);
              const text = result.transcript.trim().slice(0, INSTRUCTION_MAX_LENGTH);
              if (text) finish(undefined, text);
              else finish('no-speech');
            } catch (err) {
              finish(errorCode(err));
            }
          })();
        },
        abort() {
          abortRequested = true;
          capture?.abort();
          finish('aborted');
        },
      };
    },
  };
}
