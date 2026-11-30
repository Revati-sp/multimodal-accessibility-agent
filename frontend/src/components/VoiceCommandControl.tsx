import { useEffect, useRef, useState, type FormEvent } from 'react';
import { useMicrophone } from '../hooks/useMicrophone';
import type { SpeechInputAdapter } from '../speech/speechInput';
import { classifyCommand, type CommandKind } from '../speech/voiceCommands';
import { useAnnouncer } from './AccessibleStatus';

interface VoiceCommandControlProps {
  browserAdapter: SpeechInputAdapter;
  /** Called with a recognised command and the exact words, for the page to act on. */
  onCommand(kind: CommandKind, text: string): void;
}

const EXAMPLES = '“pause”, “stop”, “resume”, “what happened”, “approve”, or “actually change it to Thursday at 4 pm”';

/**
 * Speak or type a command while a task runs. Pause and stop are always honoured. Commands that
 * need review (approve, reject, change) only open the review screen; they never act blind.
 */
export function VoiceCommandControl({ browserAdapter, onCommand }: VoiceCommandControlProps) {
  const mic = useMicrophone();
  const { announce, speech } = useAnnouncer();
  const [typed, setTyped] = useState('');
  const [message, setMessage] = useState<string>();
  const count = useRef(0);

  const handle = (text: string, source: 'voice' | 'typed') => {
    const kind = classifyCommand(text);
    count.current += 1;
    if (!kind) {
      const msg = `“${text}” is not a command, so nothing was sent. Try ${EXAMPLES}.`;
      setMessage(msg);
      announce({ key: `command:${count.current}`, concise: 'Not a command. Nothing was sent.', detailed: msg });
      return;
    }
    const msg = `${source === 'voice' ? 'Heard' : 'Command'}: “${text}”.`;
    setMessage(msg);
    announce({ key: `command:${count.current}`, concise: msg });
    onCommand(kind, text);
  };

  // A spoken command is acted on as soon as it is recognised (pause/stop must be honoured promptly).
  useEffect(() => {
    if (mic.state === 'ready' && mic.transcript) {
      const text = mic.transcript;
      mic.clear();
      handle(text, 'voice');
    }
    // `handle` and `mic` are recreated each render; react only to a new finished transcript.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mic.state, mic.transcript]);

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const text = typed.trim();
    if (!text) return;
    setTyped('');
    handle(text, 'typed');
  };

  const listening = mic.state === 'requesting-permission' || mic.state === 'recording' || mic.state === 'processing';

  return (
    <div className="command-control">
      <h3 id="command-heading">Speak or type a command</h3>
      <p id="command-help" className="hint">
        Examples: {EXAMPLES}. Pause and stop are sent straight away. Approve, reject and changes open a review first.
      </p>
      <form className="command-form" onSubmit={submit} aria-labelledby="command-heading">
        <label htmlFor="command-input">Command</label>
        <div className="command-row">
          <input
            id="command-input"
            type="text"
            autoComplete="off"
            value={typed}
            onChange={(e) => setTyped(e.target.value)}
            aria-describedby="command-help"
          />
          <button type="submit">Send command</button>
        </div>
      </form>
      <div className="button-row">
        {!listening ? (
          <button
            type="button"
            disabled={!browserAdapter.supported}
            onClick={() => {
              speech.stop(); // do not talk over the user, or let speech output be heard as a command
              mic.start(browserAdapter);
            }}
          >
            <span aria-hidden="true">🎙 </span>Speak a command
          </button>
        ) : (
          <>
            {mic.state === 'recording' && (
              <button type="button" className="primary" onClick={mic.stop}>
                Done speaking
              </button>
            )}
            <button type="button" onClick={mic.cancel}>
              Cancel listening
            </button>
          </>
        )}
      </div>
      {!browserAdapter.supported && <p className="hint">Voice commands are not supported in this browser. Type a command instead.</p>}
      {listening && <p className="hint">Listening for a command…</p>}
      {mic.errorMessage && (mic.state === 'denied' || mic.state === 'error') && <p className="field-error">{mic.errorMessage}</p>}
      {message && (
        <p className="control-feedback" data-testid="command-feedback">
          {message}
        </p>
      )}
    </div>
  );
}
