import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { test } from 'node:test';
import { chromium } from 'playwright';
import { startGoogleRecording, stopGoogleRecording } from '../platforms/googlemeet/recording';
import { MeetingChatService } from './chat';
import type { BotConfig } from '../types';

const NOTICE = 'この会議は議事録の作成のために録画されています。';

test('posting the notice while everybody is silent does not end the recording', { timeout: 60_000 }, async () => {
  const executablePath = [
    process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    chromium.executablePath(),
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/usr/bin/chromium',
  ].find((candidate) => candidate && existsSync(candidate));
  assert.ok(executablePath, 'Chromium is required for the integration test');

  const browser = await chromium.launch({ executablePath, headless: true, args: ['--no-sandbox'] });
  const page = await browser.newPage();
  const logs: string[] = [];
  await page.exposeFunction('logBot', (line: string) => { logs.push(line); });
  await page.setContent('<!doctype html><body></body>');
  // Japanese Meet during a presentation: no participant tiles, so people are only
  // counted in the People panel. That panel and the chat share one side panel, and
  // the People panel comes back three seconds after the chat was closed.
  await page.evaluate(() => {
    const state = { sent: [] as string[], lowestCount: 99 };
    (window as any).__fixture = state;
    document.body.innerHTML = `
      <button aria-label="通話から退出">leave</button>
      <button id="toggle" data-panel-id="2" aria-expanded="false" aria-label="全員とチャット">chat</button>
      <aside id="side"></aside>`;
    const side = document.getElementById('side')!;
    const toggle = document.getElementById('toggle')!;
    (window as any).__showPeople = () => {
      side.innerHTML = '<div data-panel-id="1">' + ['えま', '参加者A', '参加者B'].map((name, i) =>
        `<div role="listitem" data-participant-id="p${i}"><span class="notranslate">${name}</span></div>`).join('') + '</div>';
    };
    (window as any).__showPeople();
    toggle.addEventListener('click', () => {
      const open = toggle.getAttribute('aria-expanded') !== 'true';
      toggle.setAttribute('aria-expanded', String(open));
      side.innerHTML = open ? '<div data-panel-id="2"><textarea></textarea></div>' : '';
      if (!open) { setTimeout((window as any).__showPeople, 3000); return; }
      const input = side.querySelector('textarea')!;
      input.addEventListener('keydown', (event) => {
        if (event.key !== 'Enter') return;
        event.preventDefault();
        state.sent.push(input.value);
        input.value = '';
      });
    });
    setInterval(() => {
      const count = (window as any).getGoogleMeetActiveParticipantsCount?.();
      if (count !== undefined) state.lowestCount = Math.min(state.lowestCount, count);
    }, 100);
    (window as any).VexaBrowserUtils = {
      BrowserAudioService: class {
        async findMediaElements() { return [document.createElement('audio')]; }
        async createCombinedAudioStream() { return {}; }
        async initializeAudioProcessor() { return {}; }
        getSessionAudioStartTime() { return Date.now(); }
        disconnect() {}
        setupAudioDataProcessor() {}
      },
      BrowserMediaRecorderPipeline: class {
        async start() {}
        getMediaRecorder() { return null; }
        async stop() {}
      },
    };
  });

  const config: BotConfig = {
    platform: 'google_meet', meetingUrl: 'https://meet.google.com/fixture',
    nativeMeetingId: 'fixture', meeting_id: 1, botName: 'カボス',
    token: 'fixture-token', connectionId: 'notice-fixture', redisUrl: 'redis://fixture.invalid',
    recordingEnabled: false, transcribeEnabled: false,
    // What calendar-service sends: leave one second after everybody else left.
    automaticLeave: { waitingRoomTimeout: 60_000, noOneJoinedTimeout: 600_000, everyoneLeftTimeout: 1000 },
  };
  let ended: string | null = null;
  const recording = startGoogleRecording(page, config)
    .then(() => { ended = 'completed'; }, (error: any) => { ended = String(error?.message || error); });
  const pause = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));
  try {
    const seenBy = Date.now() + 15_000;
    while (!logs.some((line) => line.includes('Speakers identified')) && Date.now() < seenBy) await pause(100);
    assert.ok(logs.some((line) => line.includes('Speakers identified')), 'the fixture must count several people');

    const result = await new MeetingChatService(page as any, 'google_meet', 1, 'カボス').postJoinNotice(NOTICE);
    assert.equal(result.posted, true);
    await pause(6000);
    const state = await page.evaluate(() => (window as any).__fixture);
    assert.deepEqual(state.sent, [NOTICE]);
    assert.ok(state.lowestCount <= 1, 'the fixture must make the bot look alone for a moment');
    assert.equal(ended, null, 'the recording must go on');
    const pausedFor = await page.evaluate(() => (window as any).__vexaAloneCheckPausedUntil - Date.now());
    assert.ok(pausedFor > 0 && pausedFor <= 30_000, `the pause must run out by itself, left: ${pausedFor}`);

    // Once the pause is over, an empty meeting still ends the recording.
    await page.evaluate(() => {
      (window as any).__vexaAloneCheckPausedUntil = Date.now();
      document.getElementById('side')!.innerHTML = '';
    });
    await Promise.race([recording, pause(6000)]);
    assert.match(String(ended), /GOOGLE_MEET_BOT_LEFT_ALONE_TIMEOUT/);
  } finally {
    await stopGoogleRecording().catch(() => undefined);
    await page.close();
    await browser.close();
  }
});

test('the posting time reaches the bot through BOT_CONFIG', async () => {
  let received: any;
  const indexPath = require.resolve('../index');
  const original = require.cache[indexPath];
  require.cache[indexPath] = { id: indexPath, filename: indexPath, loaded: true,
    exports: { runBot: async (config: any) => { received = config; } } } as any;
  const previous = process.env.BOT_CONFIG;
  process.env.BOT_CONFIG = JSON.stringify({
    platform: 'google_meet', meetingUrl: 'https://meet.google.com/abc-defg-hij', botName: 'カボス',
    redisUrl: 'redis://fixture.invalid', joinChatNotice: NOTICE,
    joinChatNoticeNotBefore: '2026-12-23T01:02:00+00:00',
  });
  try {
    require('../docker');
    assert.equal(received?.joinChatNotice, NOTICE);
    assert.equal(received?.joinChatNoticeNotBefore, '2026-12-23T01:02:00+00:00');
  } finally {
    if (previous === undefined) delete process.env.BOT_CONFIG; else process.env.BOT_CONFIG = previous;
    if (original) require.cache[indexPath] = original; else delete require.cache[indexPath];
  }
  // index.ts cannot be loaded without starting a bot, so check the hand-over in its source.
  const source = readFileSync(join(__dirname, '../../src/index.ts'), 'utf8');
  assert.match(source, /joinNoticePostTime\([^;]*currentBotConfig\?\.joinChatNoticeNotBefore\)/);
});
