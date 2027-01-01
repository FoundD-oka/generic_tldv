import { Page } from "playwright";
import { log } from "../../utils";
import { BotConfig } from "../../types";
import { RecordingService } from "../../services/recording";
import { getSegmentPublisher } from "../../index";
import { ensureBrowserUtils } from "../../utils/injection";
import { MediaRecorderCapture, UnifiedRecordingPipeline } from "../../services/audio-pipeline";
import { observeParticipantRoster, resetParticipantRoster } from "../../services/participant-roster";
import { keepSpeakerEvent, resetSpeakerEvents } from "../../services/speaker-event-store";
import { MeetingSilenceMonitor } from "../../services/meeting-silence";
import { SileroVAD } from "../../services/vad";
import {
  googleParticipantSelectors,
  googleSpeakingClassNames,
  googleSilenceClassNames,
  googleParticipantContainerSelectors,
  googleNameSelectors,
  googleSpeakingIndicators,
  googlePeopleButtonSelectors,
  googlePeoplePanelRootSelectors
} from "./selectors";

// Pack U.2 (v0.10.6): module-level pipeline holder so the leave path
// (leaveGoogleMeet → stopGoogleRecording) can drive shutdown without
// reaching back through window globals like the old __vexaFlushRecordingBlob.
let pipeline: UnifiedRecordingPipeline | null = null;
let recordingService: RecordingService | null = null;
let silenceMonitor: MeetingSilenceMonitor | null = null;
let silenceCheckInterval: ReturnType<typeof setInterval> | null = null;

export async function startGoogleRecording(page: Page, botConfig: BotConfig): Promise<void> {
  log("Starting Google Meet recording");
  resetParticipantRoster();
  resetSpeakerEvents();
  try {
    await page.exposeFunction('__vexaObserveParticipantRoster', (entries: unknown) => {
      observeParticipantRoster(entries, botConfig.botName, Date.now(), botConfig.connectionId);
    });
  } catch (error: any) {
    // A reused page may already have the binding. Keep recording functional;
    // browser-side accumulation is still available for the final snapshot.
    log(`[Participant Roster] Browser binding unavailable: ${error?.message}`);
  }
  try {
    await page.exposeFunction('__vexaKeepSpeakerEvent', keepSpeakerEvent);
  } catch (error: any) {
    // The page still accumulates the events for the read on exit.
    log(`[Speaker Events] Browser binding unavailable: ${error?.message}`);
  }

  // (Segment publisher session-start re-alignment is owned by
  // UnifiedRecordingPipeline — it subscribes to source.on('started')
  // which fires on the first audio sample. Same hook for all 3 platforms.)

  const wantsAudioCapture =
    !!botConfig.recordingEnabled &&
    (!Array.isArray(botConfig.captureModes) || botConfig.captureModes.includes("audio"));
  const sessionUid = botConfig.connectionId || `gm-${Date.now()}`;
  let resolveSilenceTimeout!: () => void;
  const silenceTimeout = new Promise<void>((resolve) => {
    // The binding is armed below only after the audio processor is ready.
    resolveSilenceTimeout = resolve;
  });

  // Pack U.2 (v0.10.6): unified audio pipeline. The bot encodes WebM/Opus
  // chunks via a browser-side MediaRecorder (BrowserMediaRecorderPipeline)
  // and uploads each chunk to meeting-api as it's produced; the master is
  // built server-side by recording_finalizer.py at bot_exit_callback. No
  // local-disk WAV scaffold, no __vexaSaveRecordingBlob full-blob path —
  // those were dead under chunked upload.
  if (wantsAudioCapture) {
    if (!botConfig.recordingUploadUrl || !botConfig.token) {
      log("[Google Recording] recordingUploadUrl or token missing — skipping audio capture");
    } else {
      // A separate mixed-audio VAD also works when live transcription is off.
      // Silence resolves startRecording normally so runMeetingFlow uses the
      // existing graceful leave path, including the final recording upload.
      try {
        silenceMonitor = new MeetingSilenceMonitor(
          await SileroVAD.create(),
          () => {
            log('[Meeting Silence] No speech for 10 minutes; ending the meeting and saving the recording.');
            resolveSilenceTimeout();
          },
          (error) => log(`[Meeting Silence] Detector failed; silence auto-leave disabled: ${error}`),
        );
        await page.exposeFunction('__vexaMeetingSpeechAudio', async (samples: number[]) => {
          await silenceMonitor?.observeAudio(new Float32Array(samples));
        });
        await page.exposeFunction('__vexaStartMeetingSilence', () => {
          silenceMonitor?.start();
          if (!silenceCheckInterval) {
            silenceCheckInterval = setInterval(() => silenceMonitor?.check(), 1000);
          }
          log('[Meeting Silence] Monitoring speech; auto-leave after 10 silent minutes.');
        });
      } catch (error) {
        silenceMonitor?.stop();
        silenceMonitor = null;
        log(`[Meeting Silence] Detector unavailable; silence auto-leave disabled: ${error}`);
      }
      recordingService = new RecordingService(botConfig.meeting_id, sessionUid);

      // Issue #25 — per-participant lane recording. Opt-in (cost scales with
      // participant count); default off keeps the bot byte-identical to the
      // pre-lane behavior.
      const recordLanesRequested =
        botConfig.recordParticipantLanes === true ||
        String(process.env.RECORD_PARTICIPANT_LANES || "").toLowerCase() === "true";
      // BUG-015/016 fix: prefer botConfig.maxRecordingLanes (wired through
      // bot_config by meeting-api, unlike MAX_RECORDING_LANES which nothing
      // sets in the bot container) over the env var. Parse explicitly with
      // Number.isFinite so an operator-set 0 means "lanes disabled" instead
      // of falling back to the maximum default — the old
      // `parseInt(...) || 8` mapped an explicit 0 (falsy) to 8.
      const configuredMaxLanes = botConfig.maxRecordingLanes;
      let maxLanes: number;
      if (typeof configuredMaxLanes === "number" && Number.isFinite(configuredMaxLanes)) {
        maxLanes = Math.max(0, Math.trunc(configuredMaxLanes));
      } else {
        const envRaw = process.env.MAX_RECORDING_LANES;
        const envParsed = envRaw !== undefined ? parseInt(envRaw, 10) : NaN;
        maxLanes = Number.isFinite(envParsed) ? Math.max(0, envParsed) : 8;
      }
      const recordLanes = recordLanesRequested && maxLanes > 0;
      if (recordLanesRequested && maxLanes === 0) {
        log("[Google Recording] Participant lane recording requested but maxLanes=0 — lanes disabled.");
      }

      // CRITICAL: inject browser-utils bundle BEFORE constructing the
      // MediaRecorderCapture pipeline. The pipeline's startBrowserCapture
      // callback runs page.evaluate which accesses
      // (window as any).VexaBrowserUtils.BrowserAudioService /
      // BrowserMediaRecorderPipeline. If ensureBrowserUtils hasn't run
      // yet, those classes are undefined → page.evaluate throws inside
      // the async callback, the error is silently absorbed by the
      // promise chain, and the bot runs to completion having captured
      // ZERO audio chunks (#regression: Pack U.2 ordering bug; classifier
      // then fires STOPPED_WITH_NO_AUDIO → meeting.status=failed).
      // The ensureBrowserUtils call MUST stay before pipeline.start().
      await ensureBrowserUtils(page, require('path').join(__dirname, '../../browser-utils.global.js'));

      // (Note: __vexaRecordingStarted is now exposed inside MediaRecorderCapture
      // and the publisher.resetSessionStart() wiring is owned by
      // UnifiedRecordingPipeline — same hook for all 3 platforms via the
      // AudioCaptureSource 'started' event. No per-platform handler needed.)

      const audioCapture = new MediaRecorderCapture({
        page,
        botConfig,
        sessionUid,
        platform: "gmeet",
        timesliceMs: 30000,
        startBrowserCapture: async (page, timesliceMs) => {
          await page.evaluate(async ({ timesliceMs, recordLanes, maxLanes }) => {
            const u = (window as any).VexaBrowserUtils;
            (window as any).logBot(`[Google Recording] Browser utils available: ${Object.keys(u || {}).join(', ')}`);

            const audioService = new u.BrowserAudioService({
              targetSampleRate: 16000,
              bufferSize: 4096,
              inputChannels: 1,
              outputChannels: 1,
            });
            (window as any).__vexaAudioService = audioService;

            // Wait for media elements to initialize after admission.
            (window as any).logBot("[Google Recording] Waiting 2s for media elements after admission...");
            await new Promise((resolve) => setTimeout(resolve, 2000));

            // 10 retries × 3s delay = up to 30s wait time.
            const mediaElements: HTMLMediaElement[] = await audioService.findMediaElements(10, 3000);
            if (mediaElements.length === 0) {
              (window as any).logBot(
                "[Google Meet BOT Warning] No active media elements found after retries; " +
                "continuing in degraded monitoring mode (session remains active)."
              );
              (window as any).__vexaDegradedNoMedia = true;
              return;
            }

            const combinedStream: MediaStream = await audioService.createCombinedAudioStream(mediaElements);

            // Spin up the unified browser-side MediaRecorder pipeline.
            const pipeline = new u.BrowserMediaRecorderPipeline({
              stream: combinedStream,
              timesliceMs,
              chunkCallback: (window as any).__vexaSaveRecordingChunk,
            });
            (window as any).__vexaMediaRecorderPipeline = pipeline;
            // Keep __vexaMediaRecorder pointing at the underlying MediaRecorder
            // for any legacy code that pokes at it directly (e.g. visibility
            // change handlers in the speaker-detection page.evaluate below).
            await pipeline.start();
            (window as any).__vexaMediaRecorder = pipeline.getMediaRecorder();
            // BUG-002: capture t=0 of the mixed master right after its
            // pipeline starts. Every lane's start offset (lane_start_offset_ms)
            // is computed relative to this value so meeting-api can re-align
            // lane-relative segment timestamps onto the mixed master's timeline.
            const recordingStartedAtMs = Date.now();
            // Signal Node.js that recording started — re-aligns segment timestamps
            (window as any).__vexaRecordingStarted?.();

            // Issue #25 — per-participant lane recording (opt-in). Runs in
            // parallel with the combined pipeline above and never touches
            // it: lanes upload under media_type "lane-{laneKey}", which the
            // server stores outside the mixed master's /audio/ prefix.
            //
            // BUG-001: any lane-path failure (missing browser util, manager
            // construction, or start()) must never abort the mixed-master
            // pipeline started above — the whole block is wrapped so a
            // rejection here only disables lanes, logged clearly.
            if (recordLanes) {
              try {
                const laneManager = new u.BrowserLaneRecorderManager({
                  timesliceMs,
                  maxLanes,
                  laneChunkCallback: (window as any).__vexaSaveLaneChunk,
                  recordingStartedAtMs,
                });
                (window as any).__vexaLaneRecorderManager = laneManager;
                await laneManager.start(mediaElements);
                (window as any).logBot(
                  `[Google Recording] Participant lane recording enabled ` +
                  `(lanes=${laneManager.laneCount()}, max=${maxLanes})`
                );
              } catch (laneErr: any) {
                (window as any).logBot(
                  `[Google Recording] Participant lane recording failed to start — ` +
                  `continuing WITHOUT lanes (mixed master recording is unaffected): ` +
                  `${laneErr?.message || laneErr}`
                );
              }
            }

            // Initialize the audio data processor for the
            // alone-cross-validation hook (Layer 2 of #285). The per-speaker
            // transcription pipeline runs on the Node side; this hook only
            // needs RMS energy to detect speech activity.
            const processor = await audioService.initializeAudioProcessor(combinedStream);
            if (processor) {
              await (window as any).__vexaStartMeetingSilence?.();
              (window as any).__vexaLastAudioActivityTs = 0;
              const AUDIO_ACTIVITY_THRESHOLD = 0.005; // RMS above silence baseline
              audioService.setupAudioDataProcessor((audioData: Float32Array) => {
                if (!audioData || audioData.length === 0) return;
                // Keep silence/noise frames: VAD must observe speech ending.
                (window as any).__vexaMeetingSpeechAudio?.(Array.from(audioData))?.catch(() => {});
                try {
                  let maxAbs = 0;
                  // Cheap scan: 1-of-32 sample stride is plenty to detect non-silence
                  for (let i = 0; i < audioData.length; i += 32) {
                    const v = Math.abs(audioData[i]);
                    if (v > maxAbs) maxAbs = v;
                    if (maxAbs > AUDIO_ACTIVITY_THRESHOLD) break;
                  }
                  if (maxAbs > AUDIO_ACTIVITY_THRESHOLD) {
                    (window as any).__vexaLastAudioActivityTs = Date.now();
                  }
                } catch {}
              });
            }
          }, { timesliceMs, recordLanes, maxLanes });
        },
        stopBrowserCapture: async (page) => {
          await page.evaluate(async () => {
            // Lanes first (issue #25): their final chunks must flush before
            // the bot's exit path starts tearing the page down. Lane stop
            // never gates the combined stop — failures are logged and the
            // mixed-master path proceeds regardless.
            const lm = (window as any).__vexaLaneRecorderManager;
            if (lm && typeof lm.stopAll === "function") {
              try {
                await lm.stopAll();
              } catch (err: any) {
                (window as any).logBot?.(
                  `[Google Recording] lane stopAll failed: ${err?.message || err}`
                );
              }
            }
            const p = (window as any).__vexaMediaRecorderPipeline;
            if (p && typeof p.stop === "function") {
              await p.stop();
            }
          });
        },
      });

      pipeline = new UnifiedRecordingPipeline({
        source: audioCapture,
        recordingService,
        uploadUrl: botConfig.recordingUploadUrl,
        token: botConfig.token,
        platform: "gmeet",
      });
      await pipeline.start();
      log("[Google Recording] Unified recording pipeline started (MediaRecorder → chunked upload)");
    }
  } else {
    log("[Google Recording] Audio capture disabled by config.");
    // Even with capture disabled, speaker detection still needs the
    // browser-utils bundle for DOM observation. Ensure it's loaded.
    await ensureBrowserUtils(page, require('path').join(__dirname, '../../browser-utils.global.js'));
  }

  // Speaker detection + meeting monitoring: this is the platform-specific DOM
  // logic that stays. It's structurally independent of audio capture (the
  // pipeline handles audio; this evaluator handles DOM observation +
  // alone-time monitoring).
  await Promise.race([page.evaluate(
    async (pageArgs: {
      botConfigData: BotConfig;
      selectors: {
        participantSelectors: string[];
        speakingClasses: string[];
        silenceClasses: string[];
        containerSelectors: string[];
        nameSelectors: string[];
        speakingIndicators: string[];
        peopleButtonSelectors: string[];
        peoplePanelRootSelectors: string[];
      };
    }) => {
      const { botConfigData, selectors } = pageArgs;
      (window as any).__vexaBotConfig = botConfigData;

      await new Promise<void>((resolve, reject) => {
        try {
          (window as any).logBot("Starting Google Meet speaker detection + monitoring.");

          const audioService = (window as any).__vexaAudioService;
          // No audioService means audio capture wasn't started (recordingEnabled=false
          // or upload URL missing); we still want speaker observation, but with no
          // session-start anchor for events we can't accumulate them.
          const degradedNoMedia = !!(window as any).__vexaDegradedNoMedia;

          // Initialize Google-specific speaker detection (Teams-style with Google selectors)
          if (!degradedNoMedia) {
            (window as any).logBot("Initializing Google Meet speaker detection...");
          }

          const initializeGoogleSpeakerDetection = (audioService: any, botConfigData: any) => {
            const selectorsTyped = selectors as any;

            // A recording never inherits the events of an earlier one.
            (window as any).__vexaSpeakerEvents = [];
            const speakingStates = new Map<string, string>();
            const priorParticipantRoster = (window as any).__vexaParticipantRoster;
            const participantRoster = Object.assign(
              Object.create(null),
              priorParticipantRoster && typeof priorParticipantRoster === 'object'
                ? priorParticipantRoster
                : {},
            ) as Record<string, {
              participant_id: string;
              participant_name: string;
              first_seen_at_ms: number;
              last_seen_at_ms: number;
              source: 'people_panel' | 'participant_tile';
            }>;
            (window as any).__vexaParticipantRoster = participantRoster;
            let participantRosterSize = Object.keys(participantRoster).length;
            let peopleButton: HTMLElement | null = null;
            let peoplePanelSnapshotInFlight = false;
            let lastPeoplePanelOpenAttemptAt = 0;
            const PEOPLE_PANEL_REACQUIRE_INTERVAL_MS = 15_000;

            const normalizeRosterName = (value: string): string =>
              (value || '').replace(/\s+/g, ' ').trim();

            const isUsableRosterName = (name: string): boolean => {
              if (!name || name.length > 120) return false;
              if (/^Google Participant \(/i.test(name) || /spaces\//i.test(name) || /devices\//i.test(name)) {
                return false;
              }
              const lower = name.toLowerCase();
              if (['let participants', 'send messages', 'turn on captions'].some((value) => lower.includes(value))) {
                return false;
              }
              const configuredBotName = normalizeRosterName(
                String(botConfigData?.botName || botConfigData?.name || ''),
              ).toLowerCase();
              const comparableName = lower
                .replace(/\s*\((?:you|あなた)\)\s*$/i, '')
                .replace(/\s*（あなた）\s*$/i, '')
                .trim();
              const withoutLocalizedSelfSuffix = comparableName
                .replace(/\s*[（(][^()（）]{1,32}[）)]\s*$/u, '')
                .trim();
              return !configuredBotName || (
                comparableName !== configuredBotName &&
                withoutLocalizedSelfSuffix !== configuredBotName
              );
            };

            const rosterParticipantId = (element: HTMLElement, name: string): string => {
              const nested = element.querySelector('[data-participant-id]') as HTMLElement | null;
              const id = element.getAttribute('data-participant-id') || nested?.getAttribute('data-participant-id');
              return (id || `name:${name.toLowerCase()}`).slice(0, 200);
            };

            const upsertRosterParticipant = (
              element: HTMLElement,
              source: 'people_panel' | 'participant_tile',
            ) => {
              const isSelfParticipant = !!(
                element.closest('[data-self-name]') ||
                element.querySelector('[data-self-name]')
              );
              if (isSelfParticipant) return;
              const name = normalizeRosterName(getGoogleParticipantName(element));
              if (!isUsableRosterName(name)) return;
              const now = Date.now();
              const key = `name:${name.toLowerCase()}`;
              const existing = Object.prototype.hasOwnProperty.call(participantRoster, key)
                ? participantRoster[key]
                : undefined;
              const participantId = rosterParticipantId(element, name);
              if (existing) {
                existing.last_seen_at_ms = now;
                if (source === 'people_panel' && existing.source !== 'people_panel') {
                  existing.source = source;
                }
                return;
              }
              if (participantRosterSize >= 250) return;
              participantRoster[key] = {
                participant_id: participantId,
                participant_name: name,
                first_seen_at_ms: now,
                last_seen_at_ms: now,
                source,
              };
              participantRosterSize++;
            };

            function getGoogleParticipantId(element: HTMLElement) {
              let id = element.getAttribute('data-participant-id');
              if (!id) {
                const stableChild = element.querySelector('[jsinstance]') as HTMLElement | null;
                if (stableChild) {
                  id = stableChild.getAttribute('jsinstance') || undefined as any;
                }
              }
              if (!id) {
                if (!(element as any).dataset.vexaGeneratedId) {
                  (element as any).dataset.vexaGeneratedId = 'gm-id-' + Math.random().toString(36).substr(2, 9);
                }
                id = (element as any).dataset.vexaGeneratedId;
              }
              return id as string;
            }

            function getGoogleParticipantName(participantElement: HTMLElement) {
              // Prefer explicit Meet name spans
              const notranslate = participantElement.querySelector('span.notranslate') as HTMLElement | null;
              if (notranslate && notranslate.textContent && notranslate.textContent.trim()) {
                const t = notranslate.textContent.trim();
                if (t.length > 1 && t.length < 50) return t;
              }

              // Try configured name selectors
              const nameSelectors: string[] = selectorsTyped.nameSelectors || [];
              for (const sel of nameSelectors) {
                const el = participantElement.querySelector(sel) as HTMLElement | null;
                if (el) {
                  let nameText = el.textContent || el.innerText || el.getAttribute('data-self-name') || el.getAttribute('aria-label') || '';
                  if (nameText) {
                    nameText = nameText.trim();
                    if (nameText && nameText.length > 1 && nameText.length < 50) return nameText;
                  }
                }
              }

              // Helper: reject junk names (fallback-generated IDs, not real names)
              const isJunkName = (name: string): boolean => {
                return /^Google Participant \(/.test(name) ||
                       /spaces\//.test(name) ||
                       /devices\//.test(name);
              };

              // 名前の span を持たないタイルでは、Meet の操作ボタンのラベルが
              // 名前として拾われる。「背景とエフェクト」は Bot 自身のタイルにだけ
              // 出るボタンなので Bot 名に読み替える。固定/固定解除のラベルは
              // 画面共有タイルのボタンなので名前として扱わない。
              const isSelfTileControlLabel = (label: string): boolean =>
                /^(背景とエフェクト|ビジュアル エフェクトを適用|backgrounds and effects|apply visual effects)$/i.test(label);
              const isPinControlLabel = (label: string): boolean =>
                /^(un)?pin .+ (from|to) your main screen$/i.test(label) ||
                /メイン画面に固定します$/.test(label) ||
                /固定を解除します$/.test(label);
              const configuredBotName = String(botConfigData?.botName || botConfigData?.name || '').trim();
              const resolveFallbackLabel = (raw: string | null | undefined): string | null => {
                const label = (raw || '').trim();
                if (label.length <= 1 || label.length >= 50 || isJunkName(label)) return null;
                if (isSelfTileControlLabel(label)) return configuredBotName || null;
                if (isPinControlLabel(label)) return null;
                return label;
              };

              // Fallbacks
              const selfName = participantElement.getAttribute('data-self-name');
              if (selfName && selfName.trim() && !isJunkName(selfName.trim())) return selfName.trim();

              // aria-label on the container or any descendant (catches Spaces/Chat device participants)
              const containerLabel = resolveFallbackLabel(participantElement.getAttribute('aria-label'));
              if (containerLabel) return containerLabel;
              const ariaChild = participantElement.querySelector('[aria-label]') as HTMLElement | null;
              if (ariaChild) {
                const childLabel = resolveFallbackLabel(ariaChild.getAttribute('aria-label'));
                if (childLabel) return childLabel;
              }

              // data-tooltip on any descendant
              const tooltipEl = participantElement.querySelector('[data-tooltip]') as HTMLElement | null;
              if (tooltipEl) {
                const tooltip = resolveFallbackLabel(tooltipEl.getAttribute('data-tooltip'));
                if (tooltip) return tooltip;
              }

              const idToDisplay = getGoogleParticipantId(participantElement);
              return `Google Participant (${idToDisplay})`;
            }

            function isVisible(el: HTMLElement): boolean {
              const cs = getComputedStyle(el);
              const rect = el.getBoundingClientRect();
              const ariaHidden = el.getAttribute('aria-hidden') === 'true';
              return (
                rect.width > 0 &&
                rect.height > 0 &&
                cs.display !== 'none' &&
                cs.visibility !== 'hidden' &&
                cs.opacity !== '0' &&
                !ariaHidden
              );
            }

            function hasSpeakingIndicator(container: HTMLElement): boolean {
              const indicators: string[] = selectorsTyped.speakingIndicators || [];
              for (const sel of indicators) {
                const ind = container.querySelector(sel) as HTMLElement | null;
                if (ind && isVisible(ind)) return true;
              }
              return false;
            }

            function inferSpeakingFromClasses(container: HTMLElement, mutatedClassList?: DOMTokenList): { speaking: boolean } {
              const speakingClasses: string[] = selectorsTyped.speakingClasses || [];
              const silenceClasses: string[] = selectorsTyped.silenceClasses || [];

              const classList = mutatedClassList || container.classList;
              const descendantSpeaking = speakingClasses.some(cls => container.querySelector('.' + cls));
              const hasSpeaking = speakingClasses.some(cls => classList.contains(cls)) || descendantSpeaking;
              const hasSilent = silenceClasses.some(cls => classList.contains(cls));
              if (hasSpeaking) return { speaking: true };
              if (hasSilent) return { speaking: false };
              return { speaking: false };
            }

            function sendGoogleSpeakerEvent(eventType: string, participantElement: HTMLElement) {
              const sessionStartTime = audioService?.getSessionAudioStartTime?.() ?? null;
              if (sessionStartTime === null) {
                return;
              }
              // Same clock as the session start; Date.now() can be stepped mid-meeting.
              const relativeTimestampMs = Math.round(performance.timeOrigin + performance.now()) - sessionStartTime;
              const participantId = getGoogleParticipantId(participantElement);
              const participantName = getGoogleParticipantName(participantElement);
              // Accumulate for persistence (direct bot accumulation)
              (window as any).__vexaSpeakerEvents = (window as any).__vexaSpeakerEvents || [];
              const speakerEvent = {
                event_type: eventType,
                participant_name: participantName,
                participant_id: participantId,
                relative_timestamp_ms: relativeTimestampMs,
              };
              (window as any).__vexaSpeakerEvents.push(speakerEvent);
              // This page is gone once the call ends before the bot leaves, so
              // the bot keeps its own copy. A failed hand-over must not disturb
              // speaker detection; the array above is still read on exit.
              const keepSpeakerEvent = (window as any).__vexaKeepSpeakerEvent;
              if (typeof keepSpeakerEvent === 'function') {
                try {
                  Promise.resolve(keepSpeakerEvent(speakerEvent)).catch(() => {});
                } catch {}
              }
            }

            // Debug: log all class mutations to discover current Google Meet speaking classes
            let classMutationCount = 0;
            function debugClassMutation(participantElement: HTMLElement, mutatedClassList?: DOMTokenList) {
              classMutationCount++;
              // Log first 20 mutations and then every 50th to avoid spam
              if (classMutationCount <= 20 || classMutationCount % 50 === 0) {
                const name = getGoogleParticipantName(participantElement);
                const classes = mutatedClassList ? Array.from(mutatedClassList).join(' ') : '(no classList)';
                (window as any).logBot(`[SpeakerDebug] #${classMutationCount} ${name}: classes=[${classes}]`);
              }
            }

            function logGoogleSpeakerEvent(participantElement: HTMLElement, mutatedClassList?: DOMTokenList) {
              // Meet can recycle/move a previously observed tile into the
              // People panel. Re-check on every mutation so a stale observer
              // cannot turn a panel-row class change into a speaker event.
              if (isInsidePeoplePanel(participantElement)) return;
              const participantId = getGoogleParticipantId(participantElement);
              const participantName = getGoogleParticipantName(participantElement);
              const previousLogicalState = speakingStates.get(participantId) || 'silent';

              // Debug: log class mutations
              debugClassMutation(participantElement, mutatedClassList);

              // Primary: indicators; Fallback: classes
              const indicatorSpeaking = hasSpeakingIndicator(participantElement);
              const classInference = inferSpeakingFromClasses(participantElement, mutatedClassList);
              const isCurrentlySpeaking = indicatorSpeaking || classInference.speaking;

              if (isCurrentlySpeaking) {
                if (previousLogicalState !== 'speaking') {
                  (window as any).logBot(`[SpeakerDebug] SPEAKING START: ${participantName} (indicator=${indicatorSpeaking}, classInference=${classInference.speaking})`);
                  sendGoogleSpeakerEvent('SPEAKER_START', participantElement);
                }
                speakingStates.set(participantId, 'speaking');
              } else {
                if (previousLogicalState === 'speaking') {
                  (window as any).logBot(`[SpeakerDebug] SPEAKING END: ${participantName}`);
                  sendGoogleSpeakerEvent('SPEAKER_END', participantElement);
                }
                speakingStates.set(participantId, 'silent');
              }
            }

            function observeGoogleParticipant(participantElement: HTMLElement) {
              const participantId = getGoogleParticipantId(participantElement);
              speakingStates.set(participantId, 'silent');

              // Initial scan
              logGoogleSpeakerEvent(participantElement);

              const callback = function(mutationsList: MutationRecord[]) {
                for (const mutation of mutationsList) {
                  if (mutation.type === 'attributes' && mutation.attributeName === 'class') {
                    const targetElement = mutation.target as HTMLElement;
                    if (participantElement.contains(targetElement) || participantElement === targetElement) {
                      logGoogleSpeakerEvent(participantElement, targetElement.classList);
                    }
                  }
                }
              };

              const observer = new MutationObserver(callback);
              observer.observe(participantElement, {
                attributes: true,
                attributeFilter: ['class'],
                subtree: true
              });

              if (!(participantElement as any).dataset.vexaObserverAttached) {
                (participantElement as any).dataset.vexaObserverAttached = 'true';
              }
            }

            function scanForAllGoogleParticipants(debugStructure = false) {
              const participantSelectors: string[] = selectorsTyped.participantSelectors || [];
              if (debugStructure) {
                // Debug: dump participant tile structure on first scan only.
                (window as any).logBot(`[SpeakerDebug] Scanning for participants with selectors: ${participantSelectors.join(', ')}`);
                let foundCount = 0;
                for (const sel of participantSelectors) {
                  document.querySelectorAll(sel).forEach((el) => {
                    foundCount++;
                    const elh = el as HTMLElement;
                    const outerClasses = elh.className;
                    const childClasses = Array.from(elh.querySelectorAll('*')).slice(0, 5).map(c => (c as HTMLElement).className).filter(Boolean);
                    (window as any).logBot(`[SpeakerDebug] Participant tile (${sel}): classes=[${outerClasses}], children=[${childClasses.join(' | ')}]`);
                  });
                }
                (window as any).logBot(`[SpeakerDebug] Found ${foundCount} participant tiles total`);
              }
              for (const sel of participantSelectors) {
                document.querySelectorAll(sel).forEach((el) => {
                  const elh = el as HTMLElement;
                  // People-panel rows reuse data-participant-id but are not
                  // speaker tiles. Observing them can emit a false SPEAKER_END
                  // immediately after the real tile emits SPEAKER_START.
                  if (isInsidePeoplePanel(elh)) return;
                  if (!(elh as any).dataset.vexaObserverAttached) {
                    observeGoogleParticipant(elh);
                  }
                  const hasParticipantMarker = !!(
                    elh.getAttribute('data-participant-id') ||
                    elh.getAttribute('data-self-name') ||
                    elh.querySelector('[data-participant-id]')
                  );
                  if (hasParticipantMarker) {
                    upsertRosterParticipant(elh, 'participant_tile');
                  }
                });
              }
            }

            const findVisibleButton = (buttonSelectors: string[]): HTMLElement | null => {
              for (const selector of buttonSelectors) {
                try {
                  const button = document.querySelector(selector) as HTMLElement | null;
                  if (button && isVisible(button)) return button;
                } catch {}
              }
              return null;
            };

            const refreshPeopleButton = (): HTMLElement | null => {
              if (!peopleButton?.isConnected || !isVisible(peopleButton)) {
                const peopleSelectors: string[] = selectorsTyped.peopleButtonSelectors || [];
                peopleButton = findVisibleButton(peopleSelectors);
              }
              return peopleButton;
            };

            const isInsidePeoplePanel = (element: HTMLElement): boolean => {
              const controlledId = refreshPeopleButton()?.getAttribute('aria-controls');
              if (controlledId) {
                const controlled = document.getElementById(controlledId);
                if (controlled && (controlled === element || controlled.contains(element))) {
                  return true;
                }
              }
              const panelSelectors: string[] = selectorsTyped.peoplePanelRootSelectors || [];
              for (const selector of panelSelectors) {
                try {
                  if (element.closest(selector)) return true;
                } catch {}
              }
              return false;
            };

            function scanPeoplePanelRoster(): number {
              const roots = new Set<HTMLElement>();
              const controlledId = peopleButton?.getAttribute('aria-controls');
              if (controlledId) {
                const controlled = document.getElementById(controlledId);
                if (controlled && isVisible(controlled)) roots.add(controlled);
              }
              const panelSelectors: string[] = selectorsTyped.peoplePanelRootSelectors || [];
              for (const selector of panelSelectors) {
                try {
                  document.querySelectorAll(selector).forEach((root) => {
                    const element = root as HTMLElement;
                    if (isVisible(element)) roots.add(element);
                  });
                } catch {}
              }

              roots.forEach((root) => {
                const candidates = root.querySelectorAll(
                  '[data-participant-id], [role="listitem"], [role="menuitem"]',
                );
                candidates.forEach((candidate) => {
                  const element = candidate as HTMLElement;
                  const hasIdentityMarker = !!(
                    element.getAttribute('data-participant-id') ||
                    element.querySelector('[data-participant-id]') ||
                    element.querySelector('span.notranslate') ||
                    element.querySelector('img, [role="img"]')
                  );
                  if (hasIdentityMarker) upsertRosterParticipant(element, 'people_panel');
                });
              });
              return roots.size;
            }

            const deliverParticipantRoster = () => {
              const observeRoster = (window as any).__vexaObserveParticipantRoster;
              if (typeof observeRoster !== 'function') return;
              Promise.resolve(observeRoster(Object.values(participantRoster))).catch((error: any) => {
                (window as any).logBot?.(`[Participant Roster] Snapshot delivery failed: ${error?.message || error}`);
              });
            };

            const ensurePeoplePanelSnapshot = (force = false) => {
              const browserState = window as any;
              // Refresh the controlling button before any early return. This
              // establishes aria-controls even while chat owns the side panel
              // or Meet has replaced the toolbar button node.
              refreshPeopleButton();
              if (
                peoplePanelSnapshotInFlight ||
                browserState.__vexaPeoplePanelSnapshotInFlight ||
                browserState.__vexaChatSendInFlight ||
                scanPeoplePanelRoster() > 0
              ) return;
              const now = Date.now();
              if (!force && now - lastPeoplePanelOpenAttemptAt < PEOPLE_PANEL_REACQUIRE_INTERVAL_MS) return;
              lastPeoplePanelOpenAttemptAt = now;

              if (!peopleButton) return;

              const chatButton = findVisibleButton([
                'button[aria-label*="Chat with everyone"]',
                'button[aria-label*="chat"]',
                'button[aria-label*="Chat"]',
                'button[data-tooltip*="Chat"]',
              ]);
              const restoreChatPanel = !!(
                chatButton?.getAttribute('aria-expanded') === 'true' ||
                document.querySelector('textarea[aria-label*="message" i], textarea[aria-label*="chat" i], [contenteditable="true"][aria-label*="message" i]')
              );

              peoplePanelSnapshotInFlight = true;
              browserState.__vexaPeoplePanelSnapshotInFlight = true;
              if (peopleButton.getAttribute('aria-expanded') !== 'true') peopleButton.click();
              setTimeout(() => {
                try {
                  scanPeoplePanelRoster();
                  deliverParticipantRoster();
                  if (
                    restoreChatPanel &&
                    chatButton?.isConnected &&
                    chatButton.getAttribute('aria-expanded') !== 'true'
                  ) {
                    chatButton.click();
                  }
                } finally {
                  peoplePanelSnapshotInFlight = false;
                  browserState.__vexaPeoplePanelSnapshotInFlight = false;
                }
              }, 400);
            }

            function scanGoogleParticipantRoster() {
              // Re-establish the People-panel root before touching selectors
              // that are shared by both participant tiles and list rows.
              ensurePeoplePanelSnapshot();
              scanForAllGoogleParticipants();
              const visiblePeoplePanels = scanPeoplePanelRoster();
              deliverParticipantRoster();
              if (visiblePeoplePanels === 0) ensurePeoplePanelSnapshot();
            }

            // Initialize
            // Resolve the People button/root first. Meet's People panel can be
            // a generic role="region" that is safe to identify only through
            // aria-controls; scanning speaker tiles before this would attach
            // observers to participant-list rows.
            ensurePeoplePanelSnapshot(true);
            scanForAllGoogleParticipants(true);
            deliverParticipantRoster();
            setInterval(scanGoogleParticipantRoster, 2000);

            // Expose participant name lookup to Node (used by speaker-identity.ts)
            // Returns a map of all known participant names from DOM tiles,
            // keyed by participant-id, plus a list of currently-speaking names.
            (window as any).__vexaGetAllParticipantNames = (): { names: Record<string, string>; speaking: string[] } => {
              const names: Record<string, string> = {};
              const speaking: string[] = [];
              const participantSelectors: string[] = selectorsTyped.participantSelectors || [];
              const seen = new Set<string>();
              participantSelectors.forEach(sel => {
                document.querySelectorAll(sel).forEach(el => {
                  const elh = el as HTMLElement;
                  if (isInsidePeoplePanel(elh)) return;
                  const id = getGoogleParticipantId(elh);
                  if (seen.has(id)) return;
                  seen.add(id);
                  const name = getGoogleParticipantName(elh);
                  names[id] = name;
                  if (speakingStates.get(id) === 'speaking') {
                    speaking.push(name);
                  }
                });
              });
              return { names, speaking };
            };

            // Polling fallback to catch speaking indicators not driven by class mutations
            const lastSpeakingById = new Map<string, boolean>();
            setInterval(() => {
              const participantSelectors: string[] = selectorsTyped.participantSelectors || [];
              const elements: HTMLElement[] = [];
              participantSelectors.forEach(sel => {
                document.querySelectorAll(sel).forEach(el => {
                  const element = el as HTMLElement;
                  if (!isInsidePeoplePanel(element)) elements.push(element);
                });
              });
              elements.forEach((container) => {
                const id = getGoogleParticipantId(container);
                const indicatorSpeaking = hasSpeakingIndicator(container) || inferSpeakingFromClasses(container).speaking;
                const prev = lastSpeakingById.get(id) || false;
                if (indicatorSpeaking && !prev) {
                  // Poll speaker start — debug level
                  sendGoogleSpeakerEvent('SPEAKER_START', container);
                  lastSpeakingById.set(id, true);
                  speakingStates.set(id, 'speaking');
                } else if (!indicatorSpeaking && prev) {
                  // Poll speaker end — debug level
                  sendGoogleSpeakerEvent('SPEAKER_END', container);
                  lastSpeakingById.set(id, false);
                  speakingStates.set(id, 'silent');
                } else if (!lastSpeakingById.has(id)) {
                  lastSpeakingById.set(id, indicatorSpeaking);
                }
              });
            }, 500);
          };

          // Participant roster collection is independent of audio capture. In
          // degraded/no-media mode speaker events remain empty, but silent
          // attendees should still be retained from the People panel.
          initializeGoogleSpeakerDetection(audioService, botConfigData);

          // Participant counting: uses data-participant-id tiles, but falls back to
          // "Leave call" button visibility to avoid false-positive "alone" during screen share.
          // Google Meet removes participant tiles from the DOM during presentation mode,
          // but the "Leave call" button remains visible as long as the bot is in the meeting.
          (window as any).logBot("Initializing participant counting (data-participant-id + leave-button fallback)...");

          let lastKnownParticipantCount = 0;
          let zeroTileFallbackStartedAt = 0;
          let zeroTileFallbackNoticeLogged = false;
          const ZERO_TILE_FALLBACK_GRACE_MS = 120000;

          const normalizeParticipantText = (value: string | null | undefined): string =>
            (value || "").replace(/\s+/g, " ").trim().toLowerCase();
          const botIdentityNeedles = Array.from(new Set([
            normalizeParticipantText((botConfigData as any)?.botName),
            normalizeParticipantText((botConfigData as any)?.name),
            "vexa bot",
            "vexabot",
            "カボス",
            "録画エージェント",
            "recording agent",
            "transcription bot",
          ].filter(Boolean)));

          const participantDisplayText = (el: Element): string => {
            const explicitName = el.querySelector?.("span.notranslate")?.textContent;
            const aria = el.getAttribute("aria-label");
            const tooltip = el.querySelector?.("[data-tooltip]")?.getAttribute("data-tooltip");
            const selfName = el.getAttribute("data-self-name");
            return normalizeParticipantText(explicitName || aria || tooltip || selfName || el.textContent || "");
          };

          const isBotParticipantTile = (el: Element): boolean => {
            const text = participantDisplayText(el);
            if (!text) return false;
            return botIdentityNeedles.some((needle) => needle && text.includes(needle));
          };

          // v0.10.5 #285 Layer 1 — multi-selector fallback for participant counting.
          // Single-selector `[data-participant-id]` is fragile to GMeet UI changes;
          // any rename/relocation of that attribute takes the count to 0 globally
          // and triggers false LEFT_ALONE_TIMEOUT. Add parallel selectors so a single
          // DOM-shape change doesn't take the count to 0:
          //   - `[role="region"][aria-label*="articipant"]` — tile region heuristic
          //     (matches "participant" / "Participant" / "participants")
          //   - `[data-self-name]` — bot's own self-tile (always present once admitted)
          type ParticipantCount = {
            count: number;
            rawTileCount: number;
            nonBotCount: number;
            botTileCount: number;
          };
          const countParticipantTiles = (): ParticipantCount => {
            const rawIds = new Set<string>();
            const nonBotIds = new Set<string>();
            const botIds = new Set<string>();
            const addParticipant = (key: string, el: Element) => {
              rawIds.add(key);
              if (isBotParticipantTile(el)) {
                botIds.add(key);
              } else {
                nonBotIds.add(key);
              }
            };
            // Primary: data-participant-id tiles
            document.querySelectorAll('[data-participant-id]').forEach((el: Element) => {
              const id = el.getAttribute('data-participant-id');
              if (id) addParticipant(id, el);
            });
            // Fallback 1: aria-labelled participant regions
            try {
              document.querySelectorAll('[role="region"][aria-label*="articipant"]').forEach((el: Element, idx: number) => {
                const label = el.getAttribute('aria-label') || `region-${idx}`;
                addParticipant(`region-fallback:${label}`, el);
              });
            } catch {}
            // Fallback 2: self-name marker — always present after admission
            try {
              document.querySelectorAll('[data-self-name]').forEach((el: Element) => {
                const name = el.getAttribute('data-self-name') || 'self';
                addParticipant(`self-fallback:${name}`, el);
              });
            } catch {}
            const rawTileCount = rawIds.size;
            const nonBotCount = nonBotIds.size;
            const botTileCount = botIds.size;
            if (rawTileCount === 0) {
              return { count: 0, rawTileCount, nonBotCount, botTileCount };
            }
            const inMeeting = document.querySelector('button[aria-label*="Leave call"]') !== null;
            const count = inMeeting
              ? Math.max(1, nonBotCount + 1)
              : rawTileCount;
            return { count, rawTileCount, nonBotCount, botTileCount };
          };

          const isBotStillInMeeting = (): boolean => {
            // "Leave call" button is the most reliable signal — it's always visible while in a meeting
            const leaveBtn = document.querySelector('button[aria-label*="Leave call"]');
            return leaveBtn !== null;
          };

          (window as any).getGoogleMeetActiveParticipants = () => {
            const participantSnapshot = countParticipantTiles();
            const tileCount = participantSnapshot.count;
            const rawTileCount = participantSnapshot.rawTileCount;
            const inMeeting = isBotStillInMeeting();
            // If tiles show 0 but we're still in the meeting (e.g. screen share mode),
            // briefly keep the last known count to avoid false "alone" triggers.
            // Do not keep it forever: after Google Meet ends it can leave the
            // button visible while removing participant tiles, which would block
            // automatic leave indefinitely.
            if (rawTileCount === 0 && inMeeting && lastKnownParticipantCount > 1) {
              const now = Date.now();
              if (!zeroTileFallbackStartedAt) {
                zeroTileFallbackStartedAt = now;
                zeroTileFallbackNoticeLogged = false;
                (window as any).logBot(`[Google Meet Participants] 0 tiles but Leave button present - temporarily keeping last count ${lastKnownParticipantCount}`);
              }
              const elapsedMs = now - zeroTileFallbackStartedAt;
              if (elapsedMs < ZERO_TILE_FALLBACK_GRACE_MS) {
                return new Array(lastKnownParticipantCount).fill('placeholder');
              }
              if (!zeroTileFallbackNoticeLogged) {
                (window as any).logBot(`[Google Meet Participants] 0 tiles persisted for ${Math.round(elapsedMs / 1000)}s - treating bot as alone`);
                zeroTileFallbackNoticeLogged = true;
              }
              return new Array(1).fill('placeholder');
            }
            if (rawTileCount > 0) {
              if (tileCount !== lastKnownParticipantCount) {
                (window as any).logBot(
                  `[Google Meet Participants] adjusted=${tileCount}, raw=${rawTileCount}, nonBot=${participantSnapshot.nonBotCount}, bot=${participantSnapshot.botTileCount}, inMeeting=${inMeeting}`
                );
              }
              lastKnownParticipantCount = tileCount;
              zeroTileFallbackStartedAt = 0;
              zeroTileFallbackNoticeLogged = false;
            }
            // Only log participant count changes, not every poll
            if (tileCount !== lastKnownParticipantCount) {
              (window as any).logBot(`🔍 [Google Meet Participants] ${tileCount} tiles, inMeeting=${inMeeting}`);
            }
            return new Array(tileCount).fill('placeholder');
          };
          (window as any).getGoogleMeetActiveParticipantsCount = () => {
            return (window as any).getGoogleMeetActiveParticipants().length;
          };

          // Setup Google Meet meeting monitoring (browser context)
          const setupGoogleMeetingMonitoring = (botConfigData: any, audioService: any, resolve: any) => {
            (window as any).logBot("Setting up Google Meet meeting monitoring...");

            const leaveCfg = (botConfigData && (botConfigData as any).automaticLeave) || {};
            // Config values are in milliseconds, convert to seconds
            const startupAloneTimeoutSeconds = leaveCfg.noOneJoinedTimeout
              ? Math.floor(Number(leaveCfg.noOneJoinedTimeout) / 1000)
              : Number(leaveCfg.startupAloneTimeoutSeconds ?? (20 * 60));
            const everyoneLeftTimeoutSeconds = leaveCfg.everyoneLeftTimeout
              ? Math.floor(Number(leaveCfg.everyoneLeftTimeout) / 1000)
              : Number(leaveCfg.everyoneLeftTimeoutSeconds ?? 60);

            let aloneTime = 0;
            let lastParticipantCount = 0;
            let speakersIdentified = false;
            let hasEverHadMultipleParticipants = false;
            let monitoringStopped = false;

            const stopMonitoring = (
              reason: string,
              finish: () => void
            ) => {
              if (monitoringStopped) return;
              monitoringStopped = true;
              clearInterval(checkInterval);
              try {
                if (audioService && typeof audioService.disconnect === "function") {
                  audioService.disconnect();
                }
              } catch (err: any) {
                (window as any).logBot?.(
                  `[Google Recording] audioService.disconnect error during shutdown (${reason}): ${err?.message || err}`
                );
              }
              finish();
            };

            const checkInterval = setInterval(() => {
              // Check participant count using the comprehensive helper
              const currentParticipantCount = (window as any).getGoogleMeetActiveParticipantsCount ? (window as any).getGoogleMeetActiveParticipantsCount() : 0;

              if (currentParticipantCount !== lastParticipantCount) {
                (window as any).logBot(`Participant check: Found ${currentParticipantCount} unique participants from central list.`);
                lastParticipantCount = currentParticipantCount;

                // Track if we've ever had multiple participants
                if (currentParticipantCount > 1) {
                  hasEverHadMultipleParticipants = true;
                  speakersIdentified = true; // Once we see multiple participants, we've identified speakers
                  (window as any).logBot("Speakers identified - switching to post-speaker monitoring mode");
                }
              }

              if (currentParticipantCount <= 1) {
                // Posting the recording notice swaps the People panel for the chat, and
                // the count drops until the panel is back. everyoneLeftTimeout can be as
                // short as 1 s, so that dip alone would end the recording.
                if (Date.now() < ((window as any).__vexaAloneCheckPausedUntil || 0)) return;
                // v0.10.5 #285 Layer 2 — audio cross-validate before incrementing
                // aloneTime. If audio activity within last 120s, the meeting has
                // speakers regardless of what the DOM count says (DOM heuristic
                // is single-selector fragile; audio is independent ground truth).
                // Two independent signals can't both fail in the same way without
                // something architecturally wrong.
                const lastAudioMs = (window as any).__vexaLastAudioActivityTs || 0;
                const audioRecentlyActive = lastAudioMs > 0 && (Date.now() - lastAudioMs) < 120000;
                if (audioRecentlyActive) {
                  if (aloneTime > 0) {
                    (window as any).logBot(
                      `🎤 [Google Meet Cross-Validate] DOM count=${currentParticipantCount} but audio activity ${Math.round((Date.now() - lastAudioMs)/1000)}s ago — refusing to count alone-time (false-LEFT_ALONE guard)`
                    );
                  }
                  aloneTime = 0;
                  return; // skip alone-time block entirely this tick
                }
                aloneTime++;

                // Determine timeout based on whether speakers have been identified
                const currentTimeout = speakersIdentified ? everyoneLeftTimeoutSeconds : startupAloneTimeoutSeconds;
                const timeoutDescription = speakersIdentified ? "post-speaker" : "startup";

                if (aloneTime >= currentTimeout) {
                  if (speakersIdentified) {
                    (window as any).logBot(`Google Meet meeting ended or bot has been alone for ${everyoneLeftTimeoutSeconds} seconds after speakers were identified. Stopping recorder...`);
                    stopMonitoring("left_alone_timeout", () =>
                      reject(new Error("GOOGLE_MEET_BOT_LEFT_ALONE_TIMEOUT"))
                    );
                  } else {
                    (window as any).logBot(`Google Meet bot has been alone for ${startupAloneTimeoutSeconds/60} minutes during startup with no other participants. Stopping recorder...`);
                    stopMonitoring("startup_alone_timeout", () =>
                      reject(new Error("GOOGLE_MEET_BOT_STARTUP_ALONE_TIMEOUT"))
                    );
                  }
                } else if (aloneTime > 0 && aloneTime % 10 === 0) { // Log every 10 seconds to avoid spam
                  if (speakersIdentified) {
                    (window as any).logBot(`Bot has been alone for ${aloneTime} seconds (${timeoutDescription} mode). Will leave in ${currentTimeout - aloneTime} more seconds.`);
                  } else {
                    const remainingMinutes = Math.floor((currentTimeout - aloneTime) / 60);
                    const remainingSeconds = (currentTimeout - aloneTime) % 60;
                    (window as any).logBot(`Bot has been alone for ${aloneTime} seconds during startup. Will leave in ${remainingMinutes}m ${remainingSeconds}s.`);
                  }
                }
              } else {
                aloneTime = 0; // Reset if others are present
                if (hasEverHadMultipleParticipants && !speakersIdentified) {
                  speakersIdentified = true;
                  (window as any).logBot("Speakers identified - switching to post-speaker monitoring mode");
                }
              }
            }, 1000);

            // Listen for page unload
            window.addEventListener("beforeunload", () => {
              (window as any).logBot("Page is unloading. Stopping recorder...");
              stopMonitoring("beforeunload", () => resolve());
            });

            document.addEventListener("visibilitychange", () => {
              if (document.visibilityState === "hidden") {
                (window as any).logBot("Document is hidden. Stopping recorder...");
                stopMonitoring("visibility_hidden", () => resolve());
              }
            });
          };

          setupGoogleMeetingMonitoring(botConfigData, audioService, resolve);
        } catch (error: any) {
          return reject(new Error("[Google Meet BOT Error] " + error.message));
        }
      });
    },
    {
      botConfigData: botConfig,
      selectors: {
        participantSelectors: googleParticipantSelectors,
        speakingClasses: googleSpeakingClassNames,
        silenceClasses: googleSilenceClassNames,
        containerSelectors: googleParticipantContainerSelectors,
        nameSelectors: googleNameSelectors,
        speakingIndicators: googleSpeakingIndicators,
        peopleButtonSelectors: googlePeopleButtonSelectors,
        peoplePanelRootSelectors: googlePeoplePanelRootSelectors
      } as any
    }
  ), silenceTimeout]);
}

/**
 * Stop the unified recording pipeline. Called from leaveGoogleMeet before the
 * UI leave + process shutdown, replacing the old __vexaFlushRecordingBlob
 * browser-side fn. Drains the upload queue (including the final isFinal=true
 * chunk) so meeting-api flips Recording.status to COMPLETED before the bot
 * exits.
 */
export async function stopGoogleRecording(): Promise<void> {
  silenceMonitor?.stop();
  silenceMonitor = null;
  if (silenceCheckInterval) clearInterval(silenceCheckInterval);
  silenceCheckInterval = null;
  if (!pipeline) {
    log("[Google Recording] stopGoogleRecording: no active pipeline");
    return;
  }
  log("[Google Recording] Stopping unified pipeline (drain final chunk)");
  try {
    await pipeline.stop();
  } catch (err: any) {
    log(`[Google Recording] pipeline.stop() error: ${err?.message || err}`);
  }
  pipeline = null;
  recordingService = null;
}

export function getGoogleRecordingService(): RecordingService | null {
  return recordingService;
}
