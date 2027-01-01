import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import http from 'node:http';
import { RecordingService } from './recording';

// Isolate capture from the executable bot entrypoint. Recording must keep its
// timestamp even when live transcription/SegmentPublisher is disabled.
const indexPath = require.resolve('../index');
require.cache[indexPath] = { exports: { getSegmentPublisher: () => null } } as NodeModule;
const { UnifiedRecordingPipeline } = require('./audio-pipeline');

// Nothing else keeps a chunk: a meeting-api restart must not cost 30 s of audio.
async function testChunkSurvivesAMeetingApiRestart() {
  const probe = http.createServer();
  await new Promise<void>((resolve) => probe.listen(0, '127.0.0.1', resolve));
  const { port } = probe.address() as { port: number };
  await new Promise<void>((resolve) => { probe.close(() => resolve()); });

  let received = 0;
  const server = http.createServer((req, res) => {
    req.resume();
    req.on('end', () => { received += 1; res.writeHead(201); res.end('{}'); });
  });
  const url = `http://127.0.0.1:${port}/internal/recordings/upload`;
  const service = new RecordingService(44, 'restart-test');
  const back = setTimeout(() => server.listen(port, '127.0.0.1'), 4000);
  try {
    const began = Date.now();
    await assert.rejects(service.uploadChunk(url, 'test', Buffer.from('last'), 1, true));
    assert.ok(Date.now() - began < 3000, 'the last chunk must not hold up a bot that is being stopped');
    await service.uploadChunk(url, 'test', Buffer.from('audio'), 0, false);
    assert.equal(received, 1);
    console.log('PASS a chunk survives a meeting-api restart');
  } finally {
    clearTimeout(back);
    await new Promise<void>((resolve) => { server.close(() => resolve()); });
  }
}

// Leaving the meeting and the exit report wait for the uploads, and the container is
// killed 90 s after a stop request. An unreachable meeting-api must not use that up.
async function testAnOutageDoesNotHoldUpALeavingBot() {
  for (const { outageMinutes, secondsPerAttempt, limit } of [
    { outageMinutes: 0, secondsPerAttempt: 0.05, limit: 5 },
    { outageMinutes: 10, secondsPerAttempt: 0.05, limit: 46 },
    { outageMinutes: 2, secondsPerAttempt: 30, limit: 46 }, // the server hangs
  ]) {
    const realSetTimeout = globalThis.setTimeout;
    const realNow = Date.now;
    let clock = 1_000_000;
    Date.now = () => clock;
    // Virtual clock: a timer moves the time on instead of waiting.
    (globalThis as any).setTimeout = (callback: any, ms = 0) => realSetTimeout(() => { clock += ms; callback(); }, 0);
    try {
      const service = new RecordingService(45, 'outage-test');
      (service as any)._sendUpload = async (_u: string, _t: string, _b: string, _d: Buffer, timeoutMs: number) => {
        clock += Math.min(secondsPerAttempt * 1000, timeoutMs);
        throw new Error('meeting-api is down');
      };
      const source = new EventEmitter() as EventEmitter & { start: () => Promise<void>; stop: () => Promise<void> };
      source.start = async () => undefined;
      source.stop = async () => {
        // The last audio arrives as an ordinary chunk; the final marker is empty.
        source.emit('chunk', { data: Buffer.from('last'), format: 'webm', seq: 998, isFinal: false });
        source.emit('chunk', { data: Buffer.alloc(0), format: 'webm', seq: 999, isFinal: true });
      };
      const pipeline = new UnifiedRecordingPipeline({
        source, recordingService: service, uploadUrl: 'http://127.0.0.1:1/', token: 'test', platform: 'gmeet',
      });
      await pipeline.start();
      for (let seq = 0; seq < outageMinutes * 2; seq++) {
        source.emit('chunk', { data: Buffer.from('audio'), format: 'webm', seq, isFinal: false });
      }
      const stopAt = clock;
      await pipeline.stop();
      const waited = (clock - stopAt) / 1000;
      assert.ok(waited <= limit, `outage ${outageMinutes} min: stop() took ${waited} s, limit ${limit} s`);
    } finally {
      globalThis.setTimeout = realSetTimeout;
      Date.now = realNow;
    }
  }
  console.log('PASS an outage does not hold up a leaving bot');
}

async function testCaptureTimestampSurvivesDelayedUploads() {
  const received: any[] = [];
  const server = http.createServer((req, res) => {
    const parts: Buffer[] = [];
    req.on('data', (chunk) => parts.push(chunk));
    req.on('end', () => {
      const body = Buffer.concat(parts).toString();
      const metadata = body.match(/name="metadata"\r\nContent-Type: application\/json\r\n\r\n([^\r]+)/);
      assert.ok(metadata, 'multipart upload contains metadata');
      received.push(JSON.parse(metadata[1]));
      res.writeHead(201);
      res.end('{}');
    });
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const address = server.address() as { port: number };
  const originalNow = Date.now;
  const start = Date.parse('2026-09-18T01:00:00Z');
  let now = start;
  Date.now = () => now;
  const source = new EventEmitter() as EventEmitter & { start: () => Promise<void>; stop: () => Promise<void> };
  source.start = async () => { source.emit('started'); };
  source.stop = async () => {
    source.emit('chunk', { data: Buffer.from('final'), format: 'webm', seq: 1, isFinal: true });
  };
  const recordingService = new RecordingService(42, 'timestamp-test');
  const pipeline = new UnifiedRecordingPipeline({
    source, recordingService,
    uploadUrl: `http://127.0.0.1:${address.port}/internal/recordings/upload`,
    token: 'test', platform: 'gmeet',
  });
  try {
    await pipeline.start();
    now += 30000;
    source.emit('started'); // duplicate signal must not move the time origin
    source.emit('chunk', { data: Buffer.from('first'), format: 'webm', seq: 0, isFinal: false });
    await pipeline.stop();
    assert.equal(received.length, 2);
    assert.deepEqual(received.map((m) => m.chunk_seq), [0, 1]);
    assert.deepEqual(received.map((m) => m.is_final), [false, true]);
    assert.ok(received.every((m) => m.start_time_utc === '2026-09-18T01:00:00.000Z'));
    assert.equal(recordingService.getStartTime(), start);
    console.log('PASS capture timestamps survive delayed chunk uploads without live transcription');
    const oneShot = new RecordingService(43, 'one-shot-timestamp-test');
    const oneShotStart = now;
    try {
      oneShot.start();
      oneShot.appendChunk(new Float32Array([0.1, -0.1]));
      now += 30000;
      await oneShot.upload(`http://127.0.0.1:${address.port}/internal/recordings/upload`, 'test');
      assert.equal(received.length, 3);
      assert.equal(received[2].start_time_utc, new Date(oneShotStart).toISOString());
      console.log('PASS one-shot upload retains capture time instead of upload time');
    } finally {
      await oneShot.cleanup();
    }
  } finally {
    Date.now = originalNow;
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
}

testChunkSurvivesAMeetingApiRestart().then(testAnOutageDoesNotHoldUpALeavingBot).then(testCaptureTimestampSurvivesDelayedUploads).catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
