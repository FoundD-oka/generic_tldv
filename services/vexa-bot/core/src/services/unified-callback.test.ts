import { callStatusChangeCallback } from './unified-callback';

let passed = 0;
let failed = 0;

function expect(name: string, actual: unknown, expected: unknown) {
  if (actual === expected) {
    console.log(`PASS ${name}`);
    passed++;
  } else {
    console.log(`FAIL ${name}`);
    console.log(`  expected: ${JSON.stringify(expected)}`);
    console.log(`  actual:   ${JSON.stringify(actual)}`);
    failed++;
  }
}

async function testInternalSecretHeader() {
  const calls: any[] = [];
  const originalFetch = globalThis.fetch;
  const originalSecret = process.env.INTERNAL_API_SECRET;

  (globalThis as any).fetch = async (url: string, init: any) => {
    calls.push({ url, init });
    return {
      ok: true,
      json: async () => ({ status: 'processed' }),
    } as Response;
  };

  try {
    process.env.INTERNAL_API_SECRET = 'env-secret';
    await callStatusChangeCallback(
      {
        meetingApiCallbackUrl: 'http://meeting-api:8080/bots/internal/callback/exited',
        connectionId: 'conn-123',
        container_name: 'meeting-42',
        internalSecret: 'bot-config-secret',
      },
      'completed',
      'self_initiated_leave',
      0,
    );

    expect('status_change endpoint', calls[0].url, 'http://meeting-api:8080/bots/internal/callback/status_change');
    expect('content type header', calls[0].init.headers['Content-Type'], 'application/json');
    expect('internal secret prefers bot config', calls[0].init.headers['X-Internal-Secret'], 'bot-config-secret');
  } finally {
    globalThis.fetch = originalFetch;
    if (originalSecret === undefined) {
      delete process.env.INTERNAL_API_SECRET;
    } else {
      process.env.INTERNAL_API_SECRET = originalSecret;
    }
  }
}

async function testParticipantRosterIsOptionalAndForwarded() {
  const calls: any[] = [];
  const originalFetch = globalThis.fetch;
  (globalThis as any).fetch = async (_url: string, init: any) => {
    calls.push(JSON.parse(init.body));
    return { ok: true, json: async () => ({ status: 'processed' }) } as Response;
  };

  try {
    const config = {
      meetingApiCallbackUrl: 'http://meeting-api:8080/bots/internal/callback/exited',
      connectionId: 'conn-123',
      container_name: 'meeting-42',
    };
    await callStatusChangeCallback(config, 'active');
    await callStatusChangeCallback(
      config,
      'completed',
      'self_initiated_leave',
      0,
      undefined,
      undefined,
      undefined,
      undefined,
      undefined,
      undefined,
      [{
        participant_id: 'participant-1',
        participant_name: 'Alice',
        first_seen_at_ms: 1000,
        last_seen_at_ms: 2000,
        source: 'people_panel',
      }],
    );

    expect('roster omitted on ordinary callbacks', 'participant_roster' in calls[0], false);
    expect('roster forwarded on terminal callback', calls[1].participant_roster[0].participant_name, 'Alice');
  } finally {
    globalThis.fetch = originalFetch;
  }
}

// After a day-long meeting the exit report holds ~24 MB of speaker events and
// meeting-api was measured to answer after 5.5 s. A join report must still give up early.
async function testExitReportWaitsLongerThanJoinReports() {
  const limits: number[] = [];
  const originalFetch = globalThis.fetch;
  const originalSetTimeout = globalThis.setTimeout;
  (globalThis as any).setTimeout = (callback: any, ms: number, ...rest: any[]) => {
    limits.push(ms);
    return originalSetTimeout(callback, ms, ...rest);
  };
  (globalThis as any).fetch = async () => ({ ok: true, json: async () => ({ status: 'processed' }) }) as Response;
  const config = {
    meetingApiCallbackUrl: 'http://meeting-api:8080/bots/internal/callback/exited',
    connectionId: 'conn-123',
    container_name: 'meeting-42',
  };
  try {
    for (const status of ['joining', 'awaiting_admission', 'active', 'completed', 'failed'] as const) {
      await callStatusChangeCallback(config, status);
    }
    expect('time limits per status', limits.join(), '5000,5000,5000,45000,45000');
  } finally {
    globalThis.fetch = originalFetch;
    globalThis.setTimeout = originalSetTimeout;
  }
}

// After a stop request meeting-api stores the report but keeps the status until the
// container is gone. Repeating it would send ~24 MB three times.
async function testDeferredExitReportIsNotRepeated() {
  let calls = 0;
  const originalFetch = globalThis.fetch;
  (globalThis as any).fetch = async () => {
    calls += 1;
    return { ok: true, json: async () => ({ status: 'deferred' }) } as Response;
  };
  try {
    await callStatusChangeCallback({
      meetingApiCallbackUrl: 'http://meeting-api:8080/bots/internal/callback/exited',
      connectionId: 'conn-123',
      container_name: 'meeting-42',
    }, 'completed');
    expect('deferred exit report is sent once', calls, 1);
  } finally {
    globalThis.fetch = originalFetch;
  }
}

async function main() {
  await testInternalSecretHeader();
  await testParticipantRosterIsOptionalAndForwarded();
  await testExitReportWaitsLongerThanJoinReports();
  await testDeferredExitReportIsNotRepeated();
  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed > 0) {
    process.exit(1);
  }
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
