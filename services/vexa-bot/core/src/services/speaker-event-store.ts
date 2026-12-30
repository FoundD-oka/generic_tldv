/**
 * Bot-side copy of the Google Meet speaker events.
 *
 * The browser accumulates "who is speaking" in `window.__vexaSpeakerEvents`, and
 * the bot reads that array once on exit. When the call ends before the bot
 * leaves, Meet navigates to its home page after about a minute and the array is
 * gone, so every line of the transcript loses its speaker name. The page hands
 * over each event as it happens, and this copy outlives the page.
 */
import type { Page } from 'playwright';
import { log } from '../utils';

export interface SpeakerEvent {
  event_type: string;
  participant_name: string;
  participant_id: string;
  relative_timestamp_ms: number;
}

let keptEvents: SpeakerEvent[] = [];

export function resetSpeakerEvents(): void {
  keptEvents = [];
}

export function keepSpeakerEvent(event: unknown): void {
  if (!event || typeof event !== 'object') return;
  keptEvents.push(event as SpeakerEvent);
}

export function getSpeakerEvents(): SpeakerEvent[] {
  return keptEvents.slice();
}

/**
 * The events for the exit report: the page's own array while it is intact, and
 * the bot-side copy once the page navigated away, crashed or was closed.
 */
export async function readSpeakerEvents(page: Page | null | undefined): Promise<SpeakerEvent[]> {
  const kept = getSpeakerEvents();
  try {
    if (page && !page.isClosed()) {
      const pageEvents = await page.evaluate(() => (window as any).__vexaSpeakerEvents || []);
      log(`[Speaker Events] Read ${pageEvents.length} speaker events from browser context`);
      if (pageEvents.length >= kept.length) return pageEvents;
    }
  } catch (e: any) {
    log(`[Speaker Events] Failed to read: ${e?.message}`);
  }
  if (kept.length > 0) {
    log(`[Speaker Events] The page lost its events; using ${kept.length} kept by the bot`);
  }
  return kept;
}
