/**
 * Speech-input adapters. The UI depends only on `SpeechInputAdapter`, so the team's future ASR
 * service (speech_intent, Planning and Orchestration Layer) can replace the browser adapter without UI changes.
 *
 * Neither adapter records or stores audio in AccessPilot. The browser adapter uses the browser's
 * own Web Speech API, which in some browsers sends audio to the browser vendor's cloud service.
 */

export type SpeechInputErrorCode = 'not-allowed' | 'no-speech' | 'audio-capture' | 'network' | 'aborted' | 'other';

export interface SpeechInputCallbacks {
  onStart(): void;
  onInterim(text: string): void;
  onFinal(text: string): void;
  onError(code: SpeechInputErrorCode): void;
  onEnd(): void;
}

export interface SpeechSession {
  stop(): void;
  abort(): void;
}

export interface SpeechListenOptions {
  /**
   * Keep the microphone open until `stop()`. Chrome ends a recognition session on a short pause
   * even while the person is still speaking; this starts it again and keeps the words already heard.
   */
  untilStopped?: boolean;
}

export interface SpeechInputAdapter {
  readonly id: 'browser' | 'simulated' | 'whisper';
  readonly label: string;
  readonly supported: boolean;
  start(callbacks: SpeechInputCallbacks, options?: SpeechListenOptions): SpeechSession;
}

// Minimal structural typing for the (still non-standard) Web Speech recognition API.
interface RecognitionAlternative {
  transcript: string;
}
interface RecognitionResult {
  readonly isFinal: boolean;
  readonly length: number;
  [index: number]: RecognitionAlternative;
}
interface RecognitionEvent {
  readonly resultIndex: number;
  readonly results: { readonly length: number; [index: number]: RecognitionResult };
}
interface Recognition {
  lang: string;
  continuous: boolean;
  interimResults: boolean;
  onstart: (() => void) | null;
  onresult: ((event: RecognitionEvent) => void) | null;
  onerror: ((event: { error: string }) => void) | null;
  onend: (() => void) | null;
  start(): void;
  stop(): void;
  abort(): void;
}
type RecognitionConstructor = new () => Recognition;

function getRecognitionConstructor(): RecognitionConstructor | undefined {
  if (typeof window === 'undefined') return undefined;
  const w = window as unknown as { SpeechRecognition?: RecognitionConstructor; webkitSpeechRecognition?: RecognitionConstructor };
  return w.SpeechRecognition ?? w.webkitSpeechRecognition;
}

export function createBrowserSpeechAdapter(): SpeechInputAdapter {
  const Ctor = getRecognitionConstructor();
  return {
    id: 'browser',
    label: 'Browser speech recognition',
    supported: Boolean(Ctor),
    start(callbacks, options) {
      if (!Ctor) {
        callbacks.onError('other');
        callbacks.onEnd();
        return { stop() {}, abort() {} };
      }
      const recognition = new Ctor();
      const untilStopped = options?.untilStopped === true;
      recognition.lang = navigator.language || 'en-US';
      // One phrase for short commands. Task dictation stays open until the user stops it.
      recognition.continuous = untilStopped;
      recognition.interimResults = true;
      let finalText = '';
      let interim = '';
      let userEnded = false;
      let fatal = false;
      let delivered = false;
      let restartTimer: ReturnType<typeof setTimeout> | undefined;

      const appendPhrase = (chunk: string) => {
        const piece = chunk.replace(/\s+/g, ' ').trim();
        if (!piece) return;
        const base = finalText.trim();
        if (!base || piece.startsWith(base)) finalText = piece;
        else if (!base.endsWith(piece)) finalText = `${base} ${piece}`;
      };
      const spokenText = () => {
        const base = finalText.trim();
        const tail = interim.trim();
        if (!tail || base.endsWith(tail)) return base;
        return `${base} ${tail}`.trim();
      };
      const finish = () => {
        if (delivered) return;
        delivered = true;
        if (restartTimer) clearTimeout(restartTimer);
        const text = spokenText();
        if (text) callbacks.onFinal(text);
        callbacks.onEnd();
      };

      recognition.onstart = () => callbacks.onStart();
      recognition.onresult = (event) => {
        interim = '';
        for (let i = 0; i < event.results.length; i += 1) {
          const result = event.results[i];
          const text = result?.[0]?.transcript ?? '';
          if (result?.isFinal) {
            if (i >= event.resultIndex) appendPhrase(text);
          } else interim += text;
        }
        const heard = spokenText();
        if (heard) callbacks.onInterim(heard);
      };
      recognition.onerror = (event) => {
        const map: Record<string, SpeechInputErrorCode> = {
          'not-allowed': 'not-allowed',
          'service-not-allowed': 'not-allowed',
          'no-speech': 'no-speech',
          'audio-capture': 'audio-capture',
          network: 'network',
          aborted: 'aborted',
        };
        const code = map[event.error] ?? 'other';
        // A pause is not a failure while the user is still dictating. onend starts listening again.
        if (untilStopped && code === 'no-speech' && !userEnded) return;
        fatal = true;
        callbacks.onError(code);
      };
      recognition.onend = () => {
        if (delivered) return;
        if (untilStopped && !userEnded && !fatal) {
          // Chrome often ends before the latest words are marked final. Keep them.
          appendPhrase(interim);
          interim = '';
          const heard = spokenText();
          if (heard) callbacks.onInterim(heard);
          restartTimer = setTimeout(() => {
            restartTimer = undefined;
            if (delivered || userEnded || fatal) return;
            try {
              recognition.start();
            } catch {
              finish();
            }
          }, 150);
          return;
        }
        finish();
      };
      recognition.start();
      return {
        stop() {
          userEnded = true;
          if (restartTimer) {
            clearTimeout(restartTimer);
            restartTimer = undefined;
            finish();
            return;
          }
          recognition.stop();
        },
        abort() {
          userEnded = true;
          if (restartTimer) {
            clearTimeout(restartTimer);
            restartTimer = undefined;
          }
          recognition.abort();
        },
      };
    },
  };
}

/** Deliberately imperfect transcript so the review-and-correct step can be demonstrated. */
export const SIMULATED_TRANSCRIPT = 'Read my assignment dead line and create a reminder in my test calender.';

export function createSimulatedSpeechAdapter(delayMs = 400): SpeechInputAdapter {
  return {
    id: 'simulated',
    label: 'Simulated transcript (demo mode — no microphone used)',
    supported: true,
    start(callbacks) {
      let cancelled = false;
      const timers: ReturnType<typeof setTimeout>[] = [];
      const finish = () => {
        if (cancelled) return;
        callbacks.onFinal(SIMULATED_TRANSCRIPT);
        callbacks.onEnd();
      };
      timers.push(setTimeout(() => !cancelled && callbacks.onStart(), 0));
      timers.push(setTimeout(() => !cancelled && callbacks.onInterim('Read my assignment dead line'), delayMs / 2));
      timers.push(setTimeout(finish, delayMs));
      return {
        stop() {
          timers.forEach(clearTimeout);
          finish();
          cancelled = true;
        },
        abort() {
          cancelled = true;
          timers.forEach(clearTimeout);
          callbacks.onError('aborted');
          callbacks.onEnd();
        },
      };
    },
  };
}
