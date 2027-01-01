import { existsSync } from 'fs';
import { chromium } from 'playwright';
import type { Browser, Page } from 'playwright';
import { startGoogleRecording } from '../platforms/googlemeet/recording';
import { getParticipantRoster } from './participant-roster';
import { keepSpeakerEvent, readSpeakerEvents } from './speaker-event-store';
import type { BotConfig } from '../types';

let passed = 0;
let failed = 0;

function expect(name: string, actual: unknown, expected: unknown): void {
  if (JSON.stringify(actual) === JSON.stringify(expected)) {
    console.log(`PASS ${name}`);
    passed++;
  } else {
    console.log(`FAIL ${name}`);
    console.log(`  expected: ${JSON.stringify(expected)}`);
    console.log(`  actual:   ${JSON.stringify(actual)}`);
    failed++;
  }
}

async function waitForRosterNames(expected: string[], timeoutMs = 2500): Promise<string[]> {
  const deadline = Date.now() + timeoutMs;
  let names: string[] = [];
  while (Date.now() < deadline) {
    names = getParticipantRoster().map((entry) => entry.participant_name).sort();
    if (expected.every((name) => names.includes(name))) return names;
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  return names;
}

async function closeRecording(page: Page, browser: Browser, recordingRun: Promise<void>): Promise<void> {
  await page.close();
  await browser.close();
  await Promise.race([
    recordingRun.catch(() => undefined),
    new Promise<void>((resolve) => setTimeout(resolve, 1000)),
  ]);
}

async function main(): Promise<void> {
  const executableCandidates = [
    process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    chromium.executablePath(),
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/usr/bin/google-chrome',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
  ].filter((candidate): candidate is string => !!candidate);
  const executablePath = executableCandidates.find((candidate) => existsSync(candidate));
  if (!executablePath) {
    console.log('SKIP Google Meet roster DOM fixture: Chromium executable is unavailable');
    return;
  }

  const browser = await chromium.launch({ executablePath, headless: true, args: ['--no-sandbox'] });
  const page = await browser.newPage();
  await page.exposeFunction('logBot', () => undefined);
  await page.setContent(`
    <style>
      button, section, [data-participant-id], [data-self-name] {
        display: block; width: 160px; height: 24px;
      }
    </style>
    <button aria-label="People" aria-controls="people-panel" aria-expanded="true">People</button>
    <button aria-label="Leave call">Leave</button>
    <section id="people-panel" role="region">
      <div data-self-name="Kabosu">
        <div data-participant-id="bot" class="speaking"><span class="notranslate">Kabosu (Du)</span></div>
      </div>
      <div data-participant-id="silent" class="speaking"><span class="notranslate">Silent Person</span></div>
    </section>
    <div id="tiles">
      <div id="migrating" data-participant-id="migrating" class="speaking">
        <span class="notranslate">Migrating Person</span>
      </div>
      <div id="bot-self-tile" data-participant-id="bot-self-tile" class="speaking">
        <button aria-label="背景とエフェクト"></button>
      </div>
      <div data-participant-id="presentation-ja">
        <button aria-label="メイン画面の Silent Person さんの共有画面の固定を解除します"></button>
      </div>
      <div data-participant-id="presentation-ja-pin">
        <button aria-label="Silent Person さんの共有画面をメイン画面に固定します"></button>
      </div>
      <div data-participant-id="presentation-en">
        <button aria-label="Unpin Silent Person's presentation from your main screen"></button>
      </div>
    </div>
  `);
  await page.evaluate(() => {
    (window as any).VexaBrowserUtils = {};
    (window as any).__vexaAudioService = {
      getSessionAudioStartTime: () => Date.now() - 1000,
      disconnect: () => undefined,
    };
  });

  const botConfig: BotConfig = {
    platform: 'google_meet',
    meetingUrl: 'https://meet.google.com/test-fixture',
    botName: 'Kabosu',
    token: 'fixture-token',
    connectionId: 'fixture-connection',
    nativeMeetingId: 'test-fixture',
    redisUrl: 'redis://fixture.invalid',
    automaticLeave: {
      waitingRoomTimeout: 60_000,
      noOneJoinedTimeout: 60_000,
      everyoneLeftTimeout: 60_000,
    },
    meeting_id: 1,
    recordingEnabled: false,
  };

  // Left over from an earlier recording, on both sides.
  const staleEvent = { event_type: 'SPEAKER_START', participant_name: 'Earlier Meeting', participant_id: 'x', relative_timestamp_ms: 1 };
  keepSpeakerEvent(staleEvent);
  await page.evaluate((event) => { (window as any).__vexaSpeakerEvents = [event]; }, staleEvent);

  const recordingRun = startGoogleRecording(page, botConfig);
  const names = await waitForRosterNames(['Migrating Person', 'Silent Person']);

  await page.evaluate(() => {
    const panel = document.getElementById('people-panel');
    const migrating = document.getElementById('migrating');
    if (panel && migrating) {
      panel.appendChild(migrating);
      migrating.classList.remove('speaking');
    }
  });
  await page.waitForTimeout(100);

  await page.evaluate(() => {
    const oldButton = document.querySelector('button[aria-controls="people-panel"]');
    const oldPanel = document.getElementById('people-panel');
    const newButton = document.createElement('button');
    newButton.setAttribute('aria-label', 'People');
    newButton.setAttribute('aria-controls', 'replacement-people-panel');
    newButton.setAttribute('aria-expanded', 'true');
    newButton.textContent = 'People';
    oldButton?.replaceWith(newButton);
    oldPanel?.remove();

    const replacementPanel = document.createElement('section');
    replacementPanel.id = 'replacement-people-panel';
    replacementPanel.setAttribute('role', 'region');
    replacementPanel.innerHTML = `
      <div data-participant-id="replacement-silent" class="speaking">
        <span class="notranslate">Replacement Silent Person</span>
      </div>
    `;
    document.body.appendChild(replacementPanel);
  });
  const namesAfterButtonReplacement = await waitForRosterNames(
    ['Replacement Silent Person'],
    3000,
  );

  const speakerEvents = await page.evaluate(() =>
    ((window as any).__vexaSpeakerEvents || []).map((event: any) => ({
      event_type: event.event_type,
      participant_name: event.participant_name,
    })),
  );

  expect('silent People-panel participant is accumulated', names.includes('Silent Person'), true);
  expect('participant tile is accumulated', names.includes('Migrating Person'), true);
  expect('nested localized self participant is excluded', names.includes('Kabosu (Du)'), false);
  expect(
    'replacement People button and controlled panel are reacquired',
    namesAfterButtonReplacement.includes('Replacement Silent Person'),
    true,
  );
  expect(
    'pre-opened People-panel rows never emit speaker events',
    speakerEvents.some((event: any) => event.participant_name === 'Silent Person'),
    false,
  );
  expect(
    'replacement People-panel rows never emit speaker events',
    speakerEvents.some((event: any) => event.participant_name === 'Replacement Silent Person'),
    false,
  );
  expect(
    'stale tile observer cannot emit END after the tile moves into People panel',
    speakerEvents.filter((event: any) => event.participant_name === 'Migrating Person').map((event: any) => event.event_type),
    ['SPEAKER_START'],
  );

  const allNames = [...names, ...namesAfterButtonReplacement];
  expect(
    'Meet control labels are never accumulated as participant names',
    allNames.filter((name) => /背景とエフェクト|固定|main screen/i.test(name)),
    [],
  );
  expect(
    'bot self tile without a name span is reported under the bot name',
    speakerEvents.some((event: any) => event.participant_name === 'Kabosu'),
    true,
  );
  expect(
    'Meet control labels never appear as speaker names',
    speakerEvents.filter((event: any) => /背景とエフェクト|固定|main screen/i.test(event.participant_name)),
    [],
  );

  // The call ends first: Meet replaces the page before the bot reads the events.
  const readPageEvents = () => page.evaluate(() => (window as any).__vexaSpeakerEvents || []);
  // A failing hand-over must not disturb detection. The event still arrives here,
  // so that the comparison after the navigation covers every event.
  const pageErrors: string[] = [];
  page.on('pageerror', (error) => pageErrors.push(error.message));
  for (const failure of ['throw', 'reject']) {
    const eventsBefore = (await readPageEvents()).length;
    await page.evaluate((mode) => {
      const state = window as any;
      state.__realKeep = state.__realKeep || state.__vexaKeepSpeakerEvent;
      state.__vexaKeepSpeakerEvent = (event: unknown) => {
        state.__realKeep(event);
        if (mode === 'throw') throw new Error('hand-over failed');
        return Promise.reject(new Error('hand-over failed'));
      };
      document.getElementById('bot-self-tile')?.classList.remove('speaking');
    }, failure);
    await page.waitForTimeout(700);
    await page.evaluate(() => document.getElementById('bot-self-tile')?.classList.add('speaking'));
    await page.waitForTimeout(700);
    const types = (await readPageEvents()).slice(eventsBefore).map((event: any) => event.event_type);
    expect(
      `detection keeps working when the hand-over fails (${failure})`,
      [types.includes('SPEAKER_END'), types.includes('SPEAKER_START')],
      [true, true],
    );
  }
  expect('a failing hand-over raises no page error', pageErrors, []);

  const eventsBeforeUnload = await readPageEvents();
  expect('speaker events exist before the page goes away', eventsBeforeUnload.length > 0, true);
  expect(
    'an earlier recording is not mixed in',
    eventsBeforeUnload.filter((event: any) => event.participant_name === 'Earlier Meeting'),
    [],
  );
  await page.goto('data:text/html,<title>Google Meet home</title>');
  expect('the page loses its speaker events when it navigates', (await readPageEvents()).length, 0);
  expect('speaker events survive the page navigating away', await readSpeakerEvents(page), eventsBeforeUnload);

  await closeRecording(page, browser, recordingRun);
  expect('speaker events survive the page being closed', await readSpeakerEvents(page), eventsBeforeUnload);
  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed > 0) process.exit(1);
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
