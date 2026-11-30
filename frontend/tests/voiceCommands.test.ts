import { describe, expect, it } from 'vitest';
import { actionFor, classifyCommand } from '../src/speech/voiceCommands';

/** Same phrases checked against services/speech_intent/intent.py (see parity note in the PR). */
const PHRASES: [string, string | null][] = [
  ['pause', 'PAUSE'],
  ['Hold on!', 'PAUSE'],
  ['please pause the task', 'PAUSE'],
  ['resume', 'RESUME'],
  ['Go ahead', 'RESUME'],
  ['continue please', 'RESUME'],
  ['STOP', 'STOP'],
  ['never mind', 'STOP'],
  ['cancel that', 'STOP'],
  ["what's happening", 'STATUS'],
  ['What happened?', 'STATUS'],
  ['status', 'STATUS'],
  ['approve', 'APPROVE'],
  ['I approve', 'APPROVE'],
  ["don't approve", 'REJECT'],
  ['do not approve that', 'REJECT'],
  ['reject', 'REJECT'],
  ['denied', 'REJECT'],
  ['Actually change it to Thursday at 4 pm', 'CORRECT'],
  ['change the time to 5 pm', 'CORRECT'],
  ['instead make it Friday', 'CORRECT'],
  ['the weather is nice', null],
  ['create a reminder for my assignment', null],
  ['pauses are fine', null],
  ['', null],
];

describe('voice/typed command classifier (port of intent.py)', () => {
  it.each(PHRASES)('%j -> %s', (text, expected) => {
    expect(classifyCommand(text)).toBe(expected);
  });

  it('acts at once only for pause/resume/stop/status; never approves or corrects blind', () => {
    expect(actionFor('PAUSE')).toBe('send');
    expect(actionFor('STOP')).toBe('send');
    expect(actionFor('RESUME')).toBe('send');
    expect(actionFor('STATUS')).toBe('summary');
    expect(actionFor('APPROVE')).toBe('review-approval');
    expect(actionFor('REJECT')).toBe('review-approval');
    expect(actionFor('CORRECT')).toBe('review-correction');
  });
});
