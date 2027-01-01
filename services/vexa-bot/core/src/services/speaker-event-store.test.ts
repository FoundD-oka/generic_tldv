import { readFileSync } from 'fs';
import { join } from 'path';
import { getSpeakerEvents, keepSpeakerEvent, readSpeakerEvents, resetSpeakerEvents } from './speaker-event-store';

let failed = 0;
function expect(name: string, actual: unknown, expected: unknown): void {
  const ok = JSON.stringify(actual) === JSON.stringify(expected);
  console.log(`${ok ? 'PASS' : 'FAIL'} ${name}`);
  if (!ok) {
    console.log(`  expected: ${JSON.stringify(expected)}\n  actual:   ${JSON.stringify(actual)}`);
    failed++;
  }
}

const event = (type: string, ms: number) => ({
  event_type: type,
  participant_name: '山田太郎',
  participant_id: 'spaces/x/devices/1',
  relative_timestamp_ms: ms,
});
const pageWith = (read: () => unknown, closed = false): any => ({
  isClosed: () => closed,
  evaluate: async () => read(),
});

async function main(): Promise<void> {
  const start = event('SPEAKER_START', 1000);
  const end = event('SPEAKER_END', 2500);
  const unseen = event('SPEAKER_START', 4000);
  const crash = () => { throw new Error('Target crashed'); };

  resetSpeakerEvents();
  expect('a silent meeting stays empty', await readSpeakerEvents(pageWith(() => [])), []);
  expect('events of a page the bot keeps no copy of (Teams) are used', await readSpeakerEvents(pageWith(() => [start])), [start]);

  keepSpeakerEvent(start);
  keepSpeakerEvent(end);
  keepSpeakerEvent(null);
  keepSpeakerEvent('SPEAKER_START');
  expect('events are kept unchanged and in order, junk is dropped', getSpeakerEvents(), [start, end]);
  getSpeakerEvents().pop();
  expect('callers cannot change the kept events', getSpeakerEvents().length, 2);

  expect('an intact page is used even if a hand-over was missed', await readSpeakerEvents(pageWith(() => [start, end, unseen])), [start, end, unseen]);
  expect('a page that was replaced falls back to the copy', await readSpeakerEvents(pageWith(() => [])), [start, end]);
  expect('a crashed page falls back to the copy', await readSpeakerEvents(pageWith(crash)), [start, end]);
  expect('a closed page falls back to the copy', await readSpeakerEvents(pageWith(crash, true)), [start, end]);
  expect('a missing page falls back to the copy', await readSpeakerEvents(null), [start, end]);

  // performGracefulLeave is not exported and ends in process.exit, so check its
  // source: every non-Zoom exit reads through the store, whatever state the page
  // is in, and the result goes into the exit report.
  const exitPath = readFileSync(join(__dirname, '../index.ts'), 'utf8');
  expect('the exit path always reads through the store', /\} else \{\s*speakerEvents = await readSpeakerEvents\(page\);\s*\}/.test(exitPath), true);
  expect('the exit path does not read the page array itself', exitPath.includes('__vexaSpeakerEvents'), false);
  expect('the exit report carries the events', /^\s*speakerEvents\.length > 0 \? speakerEvents : undefined,/m.test(exitPath), true);

  if (failed > 0) process.exit(1);
}

main();
