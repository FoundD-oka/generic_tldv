import { existsSync } from 'fs';
import { chromium } from 'playwright';
import type { Browser, Page } from 'playwright';
import { joinNoticePostTime, MeetingChatService, waitUntil } from './chat';

const NOTICE = 'この会議は議事録の作成のために録画されています。';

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

interface FixtureOptions {
  labels?: 'ja' | 'en';
  open?: boolean;          // the chat panel is already open
  chatDisabled?: boolean;  // the host turned chat off
  noChatButton?: boolean;
  ignoreEnter?: boolean;   // Enter does not empty the input
  ignoreFirstToggle?: boolean;
  pin?: 'dialog' | 'direct' | 'stuck' | 'missing';  // default: dialog
  foreignDialog?: boolean; // an unrelated confirmation is already on screen
  toolbarHidden?: boolean; // Meet hides the toolbar until the pointer moves
  inputReadyAfterMs?: number; // the input starts disabled
  oldPinnedNotice?: boolean;  // the same notice is still pinned from an earlier join
  deliveryDelayMs?: number;   // the sent message shows up late
}

// Mirrors the parts of the signed-in Meet DOM observed on 2026-12-22: a toolbar
// toggle and a side panel that share data-panel-id="2", plus the always visible
// Gemini editor with its own send button placed before the chat panel. A sent
// message gets a pin button that shows on hover and opens a confirmation dialog.
async function openFixture(browser: Browser, options: FixtureOptions = {}): Promise<Page> {
  const page = await browser.newPage();
  await page.setContent('<!doctype html><body></body>');
  await page.evaluate((opts) => {
    const ja = opts.labels !== 'en';
    const state = {
      sent: [] as string[], gemini: [] as string[], toggles: 0,
      pinned: 0, unpinned: 0, foreignOk: 0,
    };
    (window as any).__fixture = state;
    document.body.innerHTML = `
      <div role="combobox" contenteditable="true" id="gemini" aria-label="${ja ? 'Gemini に相談' : 'Ask Gemini message'}">&nbsp;</div>
      <button id="gemini-send" aria-label="${ja ? '送信' : 'Send'}">s</button>
      ${opts.noChatButton ? '' : `<button id="toggle" data-panel-id="2" aria-expanded="false" aria-label="${ja ? '全員とチャット' : 'Chat with everyone'}">chat</button>`}
      <div id="host"></div><div id="dialogs"></div>`;
    const dialogs = document.getElementById('dialogs')!;
    const showDialog = (onOk: () => void) => {
      dialogs.innerHTML = `<div role="dialog" aria-modal="true" style="position:fixed;inset:0;background:#fff">
        <button data-mdc-dialog-action="cancel">cancel</button><button data-mdc-dialog-action="ok">ok</button></div>`;
      dialogs.querySelector('[data-mdc-dialog-action="cancel"]')!.addEventListener('click', () => { dialogs.innerHTML = ''; });
      dialogs.querySelector('[data-mdc-dialog-action="ok"]')!.addEventListener('click', () => { onOk(); });
    };
    let messageCount = 0;
    const addMessage = (list: Element, text: string, alreadyPinned = false) => {
      const id = `spaces/x/messages/${++messageCount}`;
      const pinLabel = ja ? 'メッセージを固定' : 'Pin message';
      const item = document.createElement('div');
      item.setAttribute('data-message-id', id);
      item.innerHTML = `<div>${text}</div>` + (opts.pin === 'missing' ? '' :
        `<button data-message-id="${id}" aria-label="${pinLabel}" style="display:none">keep</button>`);
      list.appendChild(item);
      const pin = item.querySelector('button');
      if (!pin) return;
      item.addEventListener('mouseenter', () => { pin.style.display = ''; });
      const done = () => {
        state.pinned++;
        dialogs.innerHTML = '';
        pin.setAttribute('aria-label', ja ? 'メッセージの固定を解除' : 'Unpin message');
      };
      if (alreadyPinned) { done(); state.pinned = 0; }
      pin.addEventListener('click', () => {
        if (pin.getAttribute('aria-label') !== pinLabel) { state.unpinned++; return; }
        if (opts.pin === 'direct') done();
        else showDialog(opts.pin === 'stuck' ? () => undefined : done);
      });
    };
    if (opts.foreignDialog) {
      showDialog(() => { state.foreignOk++; });
      (dialogs.firstElementChild as HTMLElement).style.cssText = 'position:fixed;right:0;bottom:0';
    }
    document.getElementById('gemini')!.addEventListener('input', () => state.gemini.push('input'));
    document.getElementById('gemini-send')!.addEventListener('click', () => state.gemini.push('send'));
    const toggle = document.getElementById('toggle');
    if (!toggle) return;
    const host = document.getElementById('host')!;
    const setOpen = (open: boolean) => {
      toggle.setAttribute('aria-expanded', String(open));
      host.innerHTML = open
        ? `<aside><div data-panel-id="2"><textarea ${opts.chatDisabled ? 'disabled' : ''} aria-label="${ja ? 'メッセージを送信' : 'Send a message'}"></textarea><div id="list"></div></div></aside>`
        : '';
      const input = host.querySelector('textarea');
      if (open && opts.oldPinnedNotice) addMessage(host.querySelector('#list')!, opts.oldText!, true);
      if (input && opts.inputReadyAfterMs) {
        input.disabled = true;
        setTimeout(() => { input.disabled = false; }, opts.inputReadyAfterMs);
      }
      input?.addEventListener('keydown', (event) => {
        if (event.key !== 'Enter') return;
        event.preventDefault();
        state.sent.push(input.value);
        if (opts.ignoreEnter) return;
        const text = input.value;
        setTimeout(() => addMessage(host.querySelector('#list')!, text), opts.deliveryDelayMs ?? 0);
        input.value = '';
      });
    };
    if (opts.toolbarHidden) {
      toggle.style.visibility = 'hidden';
      document.addEventListener('mousemove', () => { toggle.style.visibility = ''; });
    }
    if (opts.open) setOpen(true);
    toggle.addEventListener('click', () => {
      state.toggles++;
      if (opts.ignoreFirstToggle && state.toggles === 1) return;
      setOpen(toggle.getAttribute('aria-expanded') !== 'true');
    });
  }, { ...options, oldText: NOTICE });
  return page;
}

// Meetings scheduled in Calendar: the panel holds an embedded Google Chat.
async function openGoogleChatFixture(
  browser: Browser,
  options: { ignoreEnter?: boolean; deliveryMs?: number; frozen?: boolean; readOnly?: boolean } = {},
): Promise<Page> {
  const page = await browser.newPage();
  const sent: string[] = [];
  await page.exposeFunction('__chatSent', (text: string) => { sent.push(text); });
  (page as any).__sent = sent;
  await page.route('**/*', (route) => route.fulfill({
    contentType: 'text/html; charset=utf-8',
    body: route.request().url().startsWith('https://chat.google.com/embed/')
      ? `<!doctype html><body><button aria-label="Google Workspace ツール">+</button>
          ${options.readOnly ? '' : '<div role="textbox" contenteditable="true" aria-label="履歴がオンになっています"></div>'}
          <script>const box = document.querySelector('[role=textbox]');
          ${options.frozen ? 'setTimeout(() => { for (;;) {} }, 0);' : ''}
          if (box) box.addEventListener('keydown', (e) => { if (e.key !== 'Enter') return; e.preventDefault();
            const text = box.innerText.trim(); setTimeout(() => window.__chatSent(text), ${options.deliveryMs ?? 0}); ${options.ignoreEnter ? '' : "box.innerHTML = '<br>';"} });</script>`
      : '<!doctype html><body></body>',
  }));
  await page.goto('https://meet.google.com/test');
  await page.evaluate(() => {
    const state = { gemini: [] as string[] };
    (window as any).__fixture = state;
    document.body.innerHTML = `
      <div role="textbox" contenteditable="true" id="gemini" aria-label="Gemini に相談">&nbsp;</div>
      <button id="gemini-send" aria-label="送信">s</button>
      <button id="toggle" data-panel-id="2" aria-expanded="false" aria-label="全員とチャット">chat</button>
      <aside><div data-panel-id="2" id="panel" style="display:none"></div></aside>`;
    document.getElementById('gemini')!.addEventListener('input', () => state.gemini.push('input'));
    document.getElementById('gemini-send')!.addEventListener('click', () => state.gemini.push('send'));
    const toggle = document.getElementById('toggle')!;
    const panel = document.getElementById('panel')!;
    toggle.addEventListener('click', () => {
      const open = toggle.getAttribute('aria-expanded') !== 'true';
      toggle.setAttribute('aria-expanded', String(open));
      panel.style.display = open ? '' : 'none'; // the frame survives closing, as in Meet
      if (open && !panel.firstChild) {
        const frame = document.createElement('iframe');
        frame.src = 'https://chat.google.com/embed/space/TEST?origin=https%3A%2F%2Fmeet.google.com';
        panel.appendChild(frame);
      }
    });
  });
  return page;
}

async function read(page: Page) {
  return page.evaluate(() => ({
    ...(window as any).__fixture,
    expanded: document.getElementById('toggle')?.getAttribute('aria-expanded') ?? null,
    locked: !!(window as any).__vexaChatSendInFlight,
    dialogOpen: !!document.querySelector('[role="dialog"]'),
  }));
}

async function testPostingTime(): Promise<void> {
  const admitted = Date.parse('2026-12-23T00:58:10Z');
  // The format meeting-api sends (Python isoformat).
  expect('early bot: held until the given time',
    joinNoticePostTime(admitted, '2026-12-23T01:02:00+00:00'), Date.parse('2026-12-23T01:02:00Z'));
  expect('early bot: an offset is respected',
    joinNoticePostTime(admitted, '2026-12-23T10:02:00+09:00'), Date.parse('2026-12-23T01:02:00Z'));
  expect('late bot: posted without waiting', joinNoticePostTime(admitted, '2026-12-23T00:50:00+00:00'), admitted);
  expect('no scheduled time: posted without waiting', joinNoticePostTime(admitted), admitted);
  expect('unreadable time: posted without waiting', joinNoticePostTime(admitted, 'soon'), admitted);

  const start = Date.now();
  expect('waits until the time', await waitUntil(start + 700, () => false), true);
  const waited = Date.now() - start;
  expect('waited the whole time, and not much longer', waited >= 700 && waited < 1500, true);
  expect('a past time does not wait', await waitUntil(start - 1000, () => false), true);

  let stop = false;
  setTimeout(() => { stop = true; }, 200);
  const stopStart = Date.now();
  expect('a leaving bot stops waiting', await waitUntil(stopStart + 60000, () => stop), false);
  expect('a leaving bot stops waiting promptly', Date.now() - stopStart < 1500, true);
  expect('a leaving bot does not post even when the time has come', await waitUntil(0, () => true), false);
}

async function main(): Promise<void> {
  await testPostingTime();

  const executablePath = [
    process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    chromium.executablePath(),
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/usr/bin/google-chrome',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
  ].find((candidate): candidate is string => !!candidate && existsSync(candidate));
  if (!executablePath) {
    // The notice tells people they are recorded; do not let this pass unverified.
    throw new Error('Chromium executable is unavailable');
  }

  const browser = await chromium.launch({ executablePath, headless: true, args: [
    '--no-sandbox',
    // Meet runs the embedded Google Chat in its own process, so a frozen chat
    // does not freeze the meeting page.
    '--isolate-origins=https://chat.google.com',
  ] });
  const service = (page: Page, platform = 'google_meet') =>
    new MeetingChatService(page as any, platform, 1, 'カボス');

  try {
    for (const labels of ['ja', 'en'] as const) {
      const page = await openFixture(browser, { labels });
      expect(`[${labels}] notice is reported as posted`, (await service(page).postJoinNotice(NOTICE)).posted, true);
      const state = await read(page);
      expect(`[${labels}] notice is sent exactly once to the chat`, state.sent, [NOTICE]);
      expect(`[${labels}] Gemini editor and its send button are untouched`, state.gemini, []);
      expect(`[${labels}] panel opened by the bot is closed again`, state.expanded, 'false');
      expect(`[${labels}] panel lock is released`, state.locked, false);
      expect(`[${labels}] notice is pinned once and the dialog is gone`,
        [state.pinned, state.unpinned, state.dialogOpen], [1, 0, false]);
      await page.close();
    }

    {
      const page = await openFixture(browser, { pin: 'direct' });
      expect('pin without a confirmation dialog: posted', (await service(page).postJoinNotice(NOTICE)).posted, true);
      const state = await read(page);
      expect('pin without a confirmation dialog: pinned once', [state.pinned, state.unpinned], [1, 0]);
      await page.close();
    }

    for (const pin of ['missing', 'stuck'] as const) {
      const page = await openFixture(browser, { pin });
      expect(`pin ${pin}: the notice still counts as posted`, (await service(page).postJoinNotice(NOTICE)).posted, true);
      const state = await read(page);
      expect(`pin ${pin}: posted once, no dialog left, panel closed, unlocked`,
        [state.sent, state.dialogOpen, state.expanded, state.locked], [[NOTICE], false, 'false', false]);
      await page.close();
    }

    {
      const page = await openFixture(browser, { foreignDialog: true });
      expect('unrelated dialog on screen: posted', (await service(page).postJoinNotice(NOTICE)).posted, true);
      const state = await read(page);
      expect('unrelated dialog is neither confirmed nor closed',
        [state.foreignOk, state.pinned, state.dialogOpen], [0, 0, true]);
      await page.close();
    }

    {
      const page = await openGoogleChatFixture(browser);
      const result = await service(page).postJoinNotice(NOTICE);
      expect('Google Chat: posted', result, { posted: true, detail: 'posted to Google Chat' });
      const state = await read(page);
      expect('Google Chat: sent exactly once', (page as any).__sent, [NOTICE]);
      expect('Google Chat: Gemini untouched, panel closed, unlocked',
        [state.gemini, state.expanded, state.locked], [[], 'false', false]);
      expect('Google Chat: the embedded frame is released', await page.locator('iframe').count(), 0);
      await page.close();
    }

    {
      const page = await openGoogleChatFixture(browser, { ignoreEnter: true });
      expect('Google Chat unconfirmed: not reported as posted',
        (await service(page).postJoinNotice(NOTICE)).posted, false);
      expect('Google Chat unconfirmed: never repeated', (page as any).__sent, [NOTICE]);
      await page.close();
    }

    {
      const page = await openFixture(browser, { toolbarHidden: true });
      expect('hidden toolbar is woken up: posted', (await service(page).postJoinNotice(NOTICE)).posted, true);
      await page.close();
    }

    {
      const page = await openFixture(browser, { inputReadyAfterMs: 800 });
      expect('input that is briefly disabled: posted', (await service(page).postJoinNotice(NOTICE)).posted, true);
      expect('input that is briefly disabled: once', (await read(page)).sent, [NOTICE]);
      await page.close();
    }

    {
      const page = await openGoogleChatFixture(browser, { deliveryMs: 5000 });
      await service(page).postJoinNotice(NOTICE);
      expect('Google Chat slow delivery: the frame stays until the notice is out', (page as any).__sent, [NOTICE]);
      expect('Google Chat slow delivery: then it is released', await page.locator('iframe').count(), 0);
      await page.close();
    }

    {
      const page = await openGoogleChatFixture(browser, { readOnly: true });
      const result = await service(page).postJoinNotice(NOTICE, { maxAttempts: 1 });
      const state = await read(page);
      expect('Google Chat without an input: not posted, frame released, closed, unlocked',
        [result.posted, await page.locator('iframe').count(), state.expanded, state.locked], [false, 0, 'false', false]);
      await page.close();
    }

    {
      const page = await openGoogleChatFixture(browser, { frozen: true });
      const startedAt = Date.now();
      const result = await service(page).postJoinNotice(NOTICE, { maxAttempts: 1 });
      const state = await read(page);
      expect('Google Chat frozen: gives up in time, closed, unlocked',
        [result.posted, Date.now() - startedAt < 45000, state.expanded, state.locked], [false, true, 'false', false]);
      await page.close({ runBeforeUnload: false }).catch(() => undefined);
    }

    for (const deliveryDelayMs of [0, 1500, 9000]) {
      const page = await openFixture(browser, { oldPinnedNotice: true, deliveryDelayMs });
      const result = await service(page).postJoinNotice(NOTICE);
      const state = await read(page);
      expect(`rejoin, delivery after ${deliveryDelayMs}ms: the earlier pin is never removed`, state.unpinned, 0);
      expect(`rejoin, delivery after ${deliveryDelayMs}ms: pin state is reported truthfully`,
        [result.detail, state.pinned],
        deliveryDelayMs < 5000 ? ['posted and pinned', 1] : ['posted, NOT pinned', 0]);
      await page.close();
    }

    {
      const page = await openFixture(browser);
      expect('bot is already leaving: nothing is posted',
        await service(page).postJoinNotice(NOTICE, { shouldStop: () => true }),
        { posted: false, detail: 'bot is leaving' });
      let polls = 0; // stop arrives after the panel was opened and the text typed
      const late = await service(page).postJoinNotice(NOTICE, { shouldStop: () => ++polls > 1 });
      const state = await read(page);
      expect('stop during typing: nothing is posted, closed, unlocked',
        [late.posted, state.sent, state.expanded, state.locked], [false, [], 'false', false]);
      await page.close();
    }

    {
      const page = await openFixture(browser, { open: true });
      expect('already open panel: posted', (await service(page).postJoinNotice(NOTICE)).posted, true);
      const state = await read(page);
      expect('already open panel stays open', [state.expanded, state.toggles], ['true', 0]);
      await page.close();
    }

    {
      const page = await openFixture(browser);
      await page.evaluate(() => {
        (window as any).__vexaPeoplePanelSnapshotInFlight = true;
        setTimeout(() => {
          (window as any).__openedDuringSnapshot = (window as any).__fixture.toggles;
          (window as any).__vexaPeoplePanelSnapshotInFlight = false;
        }, 400);
      });
      expect('waits for a People panel snapshot, then posts', (await service(page).postJoinNotice(NOTICE)).posted, true);
      expect('panel is not touched during the snapshot',
        await page.evaluate(() => (window as any).__openedDuringSnapshot), 0);
      await page.close();
    }

    {
      const page = await openFixture(browser, { ignoreFirstToggle: true });
      expect('retries when the panel did not open', (await service(page).postJoinNotice(NOTICE)).posted, true);
      expect('a retry still posts only once', (await read(page)).sent, [NOTICE]);
      await page.close();
    }

    {
      const page = await openFixture(browser, { ignoreEnter: true });
      expect('unconfirmed send is reported as not posted', (await service(page).postJoinNotice(NOTICE)).posted, false);
      const state = await read(page);
      expect('unconfirmed send is never repeated', state.sent, [NOTICE]);
      expect('unconfirmed send releases the lock', state.locked, false);
      await page.close();
    }

    {
      const page = await openFixture(browser, { chatDisabled: true });
      expect('chat turned off by the host: false', (await service(page).postJoinNotice(NOTICE)).posted, false);
      const state = await read(page);
      expect('chat turned off by the host: nothing sent, closed, unlocked',
        [state.sent, state.expanded, state.locked], [[], 'false', false]);
      await page.close();
    }

    {
      const page = await openFixture(browser, { noChatButton: true });
      expect('no chat button: false without throwing', (await service(page).postJoinNotice(NOTICE, { maxAttempts: 1 })).posted, false);
      expect('no chat button: unlocked', (await read(page)).locked, false);
      await page.close();
      expect('closed page: false without throwing', (await service(page).postJoinNotice(NOTICE)).posted, false);
    }

    {
      const page = await openFixture(browser);
      expect('other platforms: not posted', (await service(page, 'teams').postJoinNotice(NOTICE)).posted, false);
      expect('empty text: not posted', (await service(page).postJoinNotice('')).posted, false);
      expect('nothing was sent', (await read(page)).sent, []);
      await page.close();
    }
  } finally {
    await browser.close();
  }

  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed > 0) process.exit(1);
  process.exit(0);
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
