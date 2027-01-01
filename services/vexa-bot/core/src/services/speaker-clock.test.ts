/**
 * Speaker events must stay on the recording's timeline when the host clock is stepped.
 *
 * The Docker VM moves its wall clock back and forth by 2-4 s, also during meetings.
 * The recorded audio does not follow those steps, so a speaker event stamped with the
 * wall clock lands seconds away from the words it belongs to.
 *
 * Uses the real BrowserAudioService and the real page code in a real browser; only the
 * page's wall clock is replaced, so that the test can step it.
 */
import { existsSync } from 'fs';
import path from 'path';
import { chromium } from 'playwright';
import type { Browser, Page } from 'playwright';
import { startGoogleRecording } from '../platforms/googlemeet/recording';
import { startTeamsRecording } from '../platforms/msteams/recording';
import type { BotConfig } from '../types';

// The Meet sweep (500 ms) and the Teams debounce (300 ms) report a little late.
const TOLERANCE_MS = 900;
let passed = 0;
let failed = 0;

function check(name: string, ok: boolean, detail: unknown): void {
  console.log(`${ok ? 'PASS' : 'FAIL'} ${name}${ok ? '' : `\n  ${JSON.stringify(detail)}`}`);
  if (ok) passed++;
  else failed++;
}

const PLATFORMS = [
  {
    name: 'google_meet' as const,
    start: startGoogleRecording,
    html: `
      <style>button, [data-participant-id] { display: block; width: 160px; height: 24px; }</style>
      <button aria-label="Leave call">Leave</button>
      <div id="tile" data-participant-id="p1"><span class="notranslate">Test Person</span></div>`,
    target: 'tile',
    speakingClass: 'speaking',
  },
  {
    name: 'teams' as const,
    start: startTeamsRecording,
    html: `
      <div role="menuitem" data-acc-element-id="p1" style="width: 160px; height: 24px">
        <div id="outline" data-tid="voice-level-stream-outline"></div>
      </div>`,
    target: 'outline',
    speakingClass: 'vdi-frame-occlusion',
  },
];

async function run(browser: Browser, platform: (typeof PLATFORMS)[number]): Promise<void> {
  const page: Page = await browser.newPage();
  await page.exposeFunction('logBot', () => undefined);
  await page.setContent(platform.html);
  await page.addScriptTag({ path: path.join(__dirname, '../browser-utils.global.js') });
  await page.evaluate(async () => {
    const state = window as any;
    const wallClock = Date.now.bind(Date);
    // Already stepped once since the page was opened, e.g. in the waiting room.
    state.__stepMs = 3000;
    Date.now = () => wallClock() + state.__stepMs;

    const context = new AudioContext();
    const tone = context.createOscillator();
    const output = context.createMediaStreamDestination();
    tone.connect(output);
    tone.start();
    const service = new state.VexaBrowserUtils.BrowserAudioService({
      targetSampleRate: 16000, bufferSize: 4096, inputChannels: 1, outputChannels: 1,
    });
    await service.initializeAudioProcessor(output.stream);
    service.setupAudioDataProcessor(() => undefined);
    const deadline = performance.now() + 10_000;
    while (service.getSessionAudioStartTime() === null) {
      if (performance.now() > deadline) throw new Error('no audio reached the processor');
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    state.__audioStartedAt = performance.now();
    state.__vexaAudioService = service;
  });

  const botConfig = {
    platform: platform.name,
    meetingUrl: 'https://example.invalid/test-fixture',
    botName: 'Kabosu',
    token: 'fixture-token',
    connectionId: `fixture-${platform.name}`,
    nativeMeetingId: 'test-fixture',
    redisUrl: 'redis://fixture.invalid',
    automaticLeave: { waitingRoomTimeout: 60_000, noOneJoinedTimeout: 60_000, everyoneLeftTimeout: 60_000 },
    meeting_id: 1,
    recordingEnabled: false,
  } as BotConfig;
  const recordingRun = platform.start(page, botConfig).catch(() => undefined);
  await page.waitForTimeout(1500);

  // Same steps as seen in production: 2 s back, then 4 s forward.
  for (const [label, stepMs] of [['no step', 0], ['2 s back', -2000], ['4 s forward', 4000]] as const) {
    const result = await page.evaluate(async ({ stepMs, target, speakingClass }) => {
      const state = window as any;
      state.__stepMs += stepMs;
      const before = (state.__vexaSpeakerEvents || []).length;
      const element = document.getElementById(target)!;
      const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));
      const startedAt = performance.now() - state.__audioStartedAt;
      element.classList.add(speakingClass);
      await wait(1000);
      const endedAt = performance.now() - state.__audioStartedAt;
      element.classList.remove(speakingClass);
      await wait(1000);
      return { expected: [startedAt, endedAt], events: (state.__vexaSpeakerEvents || []).slice(before) };
    }, { stepMs, target: platform.target, speakingClass: platform.speakingClass });

    const times: number[] = result.events.map((event: any) => event.relative_timestamp_ms);
    const types: string[] = result.events.map((event: any) => event.event_type);
    // Meet reports a change twice: from the class change and from its 500 ms sweep.
    check(
      `${platform.name}: start and end are both recorded (${label})`,
      /^(SPEAKER_START,)+(SPEAKER_END,?)+$/.test(types.join(',')),
      result.events,
    );
    check(
      `${platform.name}: speaker times stay on the audio timeline (${label})`,
      times.length >= 2 && times.every((time, i) => {
        const late = time - result.expected[types[i] === 'SPEAKER_START' ? 0 : 1];
        return late > -50 && late < TOLERANCE_MS;
      }),
      { types, times, expected: result.expected },
    );
    check(`${platform.name}: speaker times are whole milliseconds (${label})`, times.length > 0 && times.every(Number.isInteger), times);
  }

  await page.close();
  await Promise.race([recordingRun, new Promise((resolve) => setTimeout(resolve, 1000))]);
}

async function main(): Promise<void> {
  const executablePath = [
    process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    chromium.executablePath(),
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/usr/bin/google-chrome',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
  ].find((candidate): candidate is string => !!candidate && existsSync(candidate));
  if (!executablePath) throw new Error('Chromium executable is unavailable');

  const browser = await chromium.launch({
    executablePath, headless: true, args: ['--no-sandbox', '--autoplay-policy=no-user-gesture-required'],
  });
  try {
    for (const platform of PLATFORMS) await run(browser, platform);
  } finally {
    await browser.close();
  }
  console.log(`\n${passed} passed, ${failed} failed`);
  process.exit(failed > 0 ? 1 : 0);
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
