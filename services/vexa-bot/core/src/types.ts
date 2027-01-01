export type GoogleAuthFallback = {
  reason: "google_sign_in_required" | "anonymous_lobby";
  occurred_at: string;
};

export type BotConfig = {
  platform: "google_meet" | "zoom" | "teams",
  meetingUrl: string | null,
  botName: string,
  token: string,  // MeetingToken (HS256 JWT)
  obfToken?: string,
  connectionId: string,
  nativeMeetingId: string,
  language?: string | null,
  task?: string | null,
  allowedLanguages?: string[],
  transcribeEnabled?: boolean,
  transcriptionTier?: "realtime" | "deferred",
  redisUrl: string,
  container_name?: string,
  automaticLeave: {
    waitingRoomTimeout: number,
    noOneJoinedTimeout: number,
    everyoneLeftTimeout: number
  },
  reconnectionIntervalMs?: number,
  meeting_id: number,  // Required, not optional
  meetingApiCallbackUrl?: string;
  internalSecret?: string;
  recordingEnabled?: boolean;
  captureModes?: string[];  // e.g., ['audio'], ['audio', 'video'], ['audio', 'screenshots']
  recordingUploadUrl?: string;  // meeting-api internal upload endpoint
  recordParticipantLanes?: boolean;  // issue #25 — opt-in per-participant audio lanes (Google Meet)
  maxRecordingLanes?: number;  // issue #25 tribunal BUG-015/016 — server-provided lane cap (0 = disabled); preferred over MAX_RECORDING_LANES env

  // Per-speaker transcription
  transcriptionServiceUrl?: string;   // HTTP endpoint for transcription-service
  transcriptionServiceToken?: string; // Bearer token for transcription-service

  // Voice agent / meeting interaction interface
  voiceAgentEnabled?: boolean;  // Enable TTS, chat, screen share capabilities
  defaultAvatarUrl?: string;   // Custom default avatar image URL for virtual camera
  showAvatar?: boolean;        // If false, skip virtual camera / avatar entirely (default true)

  // Independent capability flags
  videoReceiveEnabled?: boolean;  // Receive+decode video from participants (default: false)
  cameraEnabled?: boolean;        // Outgoing virtual camera/avatar (default: false)
  joinChatNotice?: string;        // Posted once to the meeting chat after admission (Google Meet)
  joinChatNoticeNotBefore?: string; // ISO 8601; hold the notice until then (default: post right after admission)

  // UI interaction mode: "humanized" uses OS-level XTEST input (xdotool/xclip),
  // "synthetic" uses Playwright CDP events (isTrusted=false). Defaults to
  // "humanized" for google_meet, "synthetic" for all other platforms.
  uiInteractionMode?: "humanized" | "synthetic";

  // Authenticated meeting mode (uses persistent browser context with stored userdata)
  authenticated?: boolean;
  // Runtime-only history; never supplied by an incoming bot request.
  googleAuthFallback?: GoogleAuthFallback;
  userdataS3Path?: string;   // e.g. "users/123/browser-userdata"
  s3Endpoint?: string;
  s3Bucket?: string;
  s3AccessKey?: string;
  s3SecretKey?: string;
}

export type BrowserSessionConfig = {
  mode: "browser_session";
  meeting_id?: number;
  redisUrl: string;
  container_name?: string;
  meetingApiCallbackUrl?: string;
  s3Endpoint?: string;
  s3Bucket?: string;
  s3AccessKey?: string;
  s3SecretKey?: string;
  userdataS3Path?: string; // e.g. "users/123/browser-userdata"
  // Git-based workspace (optional — if set, workspace syncs via git instead of S3)
  workspaceGitRepo?: string;  // e.g. "https://github.com/user/bot-workspace.git"
  workspaceGitToken?: string; // PAT for private repos
  workspaceGitBranch?: string; // default: "main"
}
