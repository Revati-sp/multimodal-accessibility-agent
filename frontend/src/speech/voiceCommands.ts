/**
 * Spoken or typed task-control commands for the Task Progress screen.
 *
 * The phrase rules are a faithful TypeScript port of the intent classifier
 * (services/speech_intent/intent.py: _EXACT, _PREFIXES, _POLITE, _normalize), so the same words
 * mean the same thing in the browser and on the backend. If that file changes, update this one
 * and tests/voiceCommands.test.ts together.
 */

export type CommandKind = 'PAUSE' | 'RESUME' | 'STOP' | 'STATUS' | 'APPROVE' | 'REJECT' | 'CORRECT';

const EXACT: Record<string, CommandKind> = {
  pause: 'PAUSE',
  'hold on': 'PAUSE',
  resume: 'RESUME',
  continue: 'RESUME',
  'go ahead': 'RESUME',
  stop: 'STOP',
  cancel: 'STOP',
  'never mind': 'STOP',
  status: 'STATUS',
  'what happened': 'STATUS',
  'what is happening': 'STATUS',
  'what is the status': 'STATUS',
  approve: 'APPROVE',
  approved: 'APPROVE',
  confirm: 'APPROVE',
  confirmed: 'APPROVE',
  'i approve': 'APPROVE',
  reject: 'REJECT',
  rejected: 'REJECT',
  'i reject': 'REJECT',
  deny: 'REJECT',
  denied: 'REJECT',
  'do not approve': 'REJECT',
  correct: 'CORRECT',
  change: 'CORRECT',
  instead: 'CORRECT',
  actually: 'CORRECT',
};

// Longer prefixes first so "do not approve" is not read as approval.
const PREFIXES: [string, CommandKind][] = [
  ['do not approve', 'REJECT'],
  ['reject', 'REJECT'],
  ['approve', 'APPROVE'],
  ['what happened', 'STATUS'],
  ['what is happening', 'STATUS'],
  ['what is the status', 'STATUS'],
  ['hold on', 'PAUSE'],
  ['never mind', 'STOP'],
  ['go ahead', 'RESUME'],
  ['pause', 'PAUSE'],
  ['resume', 'RESUME'],
  ['continue', 'RESUME'],
  ['stop', 'STOP'],
  ['cancel', 'STOP'],
  ['status', 'STATUS'],
  ['actually', 'CORRECT'],
  ['instead', 'CORRECT'],
  ['change', 'CORRECT'],
  ['correct', 'CORRECT'],
];

const POLITE = ['please ', 'can you ', 'could you ', 'would you '];

export function normalizeCommand(value: string): string {
  let text = value.trim().toLowerCase().replace(/’/g, "'");
  text = text.replace(/what's/g, 'what is').replace(/whats/g, 'what is');
  text = text.replace(/don't/g, 'do not').replace(/dont/g, 'do not');
  const cleaned = [...text].map((ch) => (/[\p{L}\p{N}' -]/u.test(ch) ? ch : ' ')).join('');
  return cleaned.split(/\s+/).filter(Boolean).join(' ');
}

/** Returns the command, or null when the text is not a control command (never guessed). */
export function classifyCommand(value: string): CommandKind | null {
  let candidate = normalizeCommand(value);
  if (!candidate) return null;
  for (const polite of POLITE) {
    if (candidate.startsWith(polite)) {
      candidate = candidate.slice(polite.length);
      break;
    }
  }
  const exact = EXACT[candidate];
  if (exact) return exact;
  for (const [prefix, kind] of PREFIXES) {
    if (candidate.startsWith(`${prefix} `)) return kind;
  }
  return null;
}

/**
 * What the UI does with each command. Pause, stop, resume and status act at once (stop and pause
 * must always be honoured). Changes that need review never act blind: approve/reject open the
 * approval review, and a correction opens the correction form pre-filled for checking.
 */
export type CommandAction = 'send' | 'summary' | 'review-approval' | 'review-correction';

export function actionFor(kind: CommandKind): CommandAction {
  switch (kind) {
    case 'PAUSE':
    case 'RESUME':
    case 'STOP':
      return 'send';
    case 'STATUS':
      return 'summary';
    case 'APPROVE':
    case 'REJECT':
      return 'review-approval';
    case 'CORRECT':
      return 'review-correction';
  }
}
