/**
 * Every call to the ClipperX backend goes through here.
 *
 * - API_BASE: NEXT_PUBLIC_BACKEND_URL, or '' for the same origin (the Vercel deploy routes
 *   /api/* to the backend service). There is no "offline demo" mode: without a backend the
 *   app shows the real error.
 * - Each browser gets a random client id (presets and jobs are scoped to it) and sends the
 *   optional access key the user typed in Settings. Nothing secret is baked into the build.
 * - Long work runs as a backend job; progress shown to the user comes from the job's real
 *   stage, never from a timer.
 */

export const API_BASE = (process.env.NEXT_PUBLIC_BACKEND_URL || '').replace(/\/$/, '');

const CLIENT_KEY = 'clipperx.clientId';
const ACCESS_KEY = 'clipperx.accessKey';

function storage(): Storage | null {
  try {
    return typeof window === 'undefined' ? null : window.localStorage;
  } catch {
    return null;
  }
}

export function clientId(): string {
  const store = storage();
  let id = store?.getItem(CLIENT_KEY) || '';
  if (!/^[A-Za-z0-9_-]{8,64}$/.test(id)) {
    id =
      typeof crypto !== 'undefined' && 'randomUUID' in crypto
        ? crypto.randomUUID()
        : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`;
    store?.setItem(CLIENT_KEY, id);
  }
  return id;
}

export function getAccessKey(): string {
  return storage()?.getItem(ACCESS_KEY) || '';
}

export function setAccessKey(key: string): void {
  const store = storage();
  if (!store) return;
  if (key.trim()) store.setItem(ACCESS_KEY, key.trim());
  else store.removeItem(ACCESS_KEY);
}

export function apiHeaders(extra?: HeadersInit): Headers {
  const headers = new Headers(extra);
  headers.set('X-ClipperX-Client', clientId());
  const key = getAccessKey();
  if (key) headers.set('Authorization', `Bearer ${key}`);
  return headers;
}

export class ApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
  }
}

export async function readErrorDetail(response: Response): Promise<string> {
  try {
    const data = await response.json();
    const detail = data.detail ?? data.error;
    if (typeof detail === 'string') return detail;
    if (detail) return JSON.stringify(detail);
  } catch {
    // not JSON
  }
  if (response.status === 401) return 'This ClipperX server needs an access key. Add it in Settings.';
  if (response.status === 429) return 'Too many requests. Wait a little and try again.';
  if (response.status === 413) return 'That file is too large for this server.';
  if (response.status >= 502 && response.status <= 504)
    return `The ClipperX server is unreachable or restarting (${response.status}).`;
  return `Request failed (${response.status})`;
}

function networkMessage(err: unknown): string {
  if (err instanceof DOMException && err.name === 'AbortError') return 'Cancelled.';
  if (err instanceof DOMException && err.name === 'TimeoutError') return 'The server took too long to answer.';
  return API_BASE
    ? `Can't reach the ClipperX server at ${API_BASE}. Is it running?`
    : "Can't reach the ClipperX server. Check your connection, or set NEXT_PUBLIC_BACKEND_URL.";
}

/** fetch() against the backend with auth headers, a timeout, and readable errors. */
export async function apiFetch(
  path: string,
  init: RequestInit & { timeoutMs?: number } = {}
): Promise<Response> {
  const { timeoutMs = 60_000, signal, headers, ...rest } = init;
  const signals = [AbortSignal.timeout(timeoutMs)];
  if (signal) signals.push(signal);
  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      ...rest,
      headers: apiHeaders(headers),
      signal: AbortSignal.any(signals),
    });
  } catch (err) {
    if (signal?.aborted) throw new DOMException('Cancelled.', 'AbortError');
    throw new ApiError(networkMessage(err), 0);
  }
  if (!response.ok) throw new ApiError(await readErrorDetail(response), response.status);
  return response;
}

export async function apiJson<T>(path: string, init?: RequestInit & { timeoutMs?: number }): Promise<T> {
  return (await apiFetch(path, init)).json() as Promise<T>;
}

function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    const timer = window.setTimeout(resolve, ms);
    signal?.addEventListener(
      'abort',
      () => {
        window.clearTimeout(timer);
        reject(new DOMException('Cancelled.', 'AbortError'));
      },
      { once: true }
    );
  });
}

export type UploadResult = { video_id: string; name: string; duration_seconds: number };

/** Uploads a video with real byte progress (fetch can't report upload progress; XHR can). */
export function uploadVideo(
  file: File,
  onProgress: (fraction: number) => void,
  signal?: AbortSignal
): Promise<UploadResult> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', `${API_BASE}/api/uploads`);
    apiHeaders().forEach((value, key) => xhr.setRequestHeader(key, value));
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) onProgress(e.loaded / e.total);
    };
    xhr.onload = () => {
      let data: { detail?: string } & Partial<UploadResult> = {};
      try {
        data = JSON.parse(xhr.responseText || '{}');
      } catch {
        // fall through to the status message
      }
      if (xhr.status >= 200 && xhr.status < 300 && data.video_id) {
        resolve(data as UploadResult);
      } else {
        reject(new ApiError(data.detail || `Upload failed (${xhr.status})`, xhr.status));
      }
    };
    xhr.onerror = () => reject(new ApiError(networkMessage(null), 0));
    xhr.onabort = () => reject(new DOMException('Cancelled.', 'AbortError'));
    signal?.addEventListener('abort', () => xhr.abort(), { once: true });
    const form = new FormData();
    form.append('video', file, file.name);
    xhr.send(form);
  });
}

const DOWNLOAD_STALL_MS = 5 * 60_000; // no new bytes for this long = stuck
const DOWNLOAD_MAX_MS = 3 * 60 * 60_000;

/**
 * Downloads a link on the backend (vidgrab) and returns the stored video_id. Polling stops
 * on cancel, when nothing moves for 5 minutes, or after 3 hours, and tolerates brief
 * network drops. `onProgress` gets a 0-1 fraction (null while the size is unknown).
 */
export async function downloadFromLink(
  url: string,
  onProgress: (fraction: number | null, label: string) => void,
  signal?: AbortSignal
): Promise<string> {
  const { id } = await apiJson<{ id: string }>('/api/downloads', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ url }),
    signal,
  });
  const cancelRemote = () =>
    apiFetch(`/api/downloads/${id}/cancel`, { method: 'POST', timeoutMs: 5000 }).catch(() => undefined);
  const started = Date.now();
  let lastBytes = -1;
  let lastMove = Date.now();
  let failures = 0;
  try {
    for (;;) {
      await sleep(1000, signal);
      if (Date.now() - started > DOWNLOAD_MAX_MS) throw new Error('The download took over 3 hours and was stopped.');
      let job: {
        status: string; phase?: string; error?: string; total?: number; downloaded?: number; speed?: number;
      };
      try {
        job = await apiJson(`/api/downloads/${id}`, { signal, timeoutMs: 15_000 });
        failures = 0;
      } catch (err) {
        if (signal?.aborted || (err instanceof ApiError && err.status >= 400 && err.status < 500)) throw err;
        if (++failures > 30) throw new Error('Lost the connection to the server during the download.');
        onProgress(null, 'Connection lost, retrying...');
        continue;
      }
      if (job.status === 'done') break;
      if (job.status === 'error' || job.status === 'canceled') throw new Error(job.error || 'The download failed.');
      const bytes = job.downloaded ?? 0;
      if (bytes !== lastBytes) {
        lastBytes = bytes;
        lastMove = Date.now();
      } else if (Date.now() - lastMove > DOWNLOAD_STALL_MS) {
        throw new Error('The download stopped making progress for 5 minutes.');
      }
      if (job.phase === 'merging') {
        onProgress(1, 'Merging video and audio');
      } else if (job.phase === 'downloading') {
        const fraction = job.total ? Math.min(1, bytes / job.total) : null;
        onProgress(fraction, job.total ? 'Downloading the video' : `Downloading the video (${Math.round(bytes / 1e6)} MB)`);
      } else {
        onProgress(null, 'Finding the video');
      }
    }
  } catch (err) {
    void cancelRemote();
    throw err;
  }
  const imported = await apiJson<{ video_id: string }>(`/api/downloads/${id}/import`, {
    method: 'POST',
    signal,
    timeoutMs: 10 * 60_000,
  });
  return imported.video_id;
}

export type JobStatus = {
  job_id: string;
  status: 'queued' | 'running' | 'done' | 'failed' | 'cancelled';
  stage: string;
  progress: number | null;
  message: string;
  error: string | null;
  result: unknown;
  elapsed_seconds: number;
};

const JOB_MAX_MS = 4 * 60 * 60_000;

/**
 * Starts an analysis job and polls it to the end. Cancelling the signal cancels the job on
 * the server too. Brief network drops are retried for ~2 minutes before giving up.
 */
export async function runAnalysisJob<T>(
  form: FormData,
  onUpdate: (status: JobStatus) => void,
  signal?: AbortSignal
): Promise<T> {
  let job = await apiJson<JobStatus>('/api/jobs/analyze', { method: 'POST', body: form, signal });
  const started = Date.now();
  let failures = 0;
  const cancelRemote = () =>
    apiFetch(`/api/jobs/${job.job_id}`, { method: 'DELETE', timeoutMs: 5000 }).catch(() => undefined);
  try {
    while (job.status === 'queued' || job.status === 'running') {
      onUpdate(job);
      await sleep(1500, signal);
      if (Date.now() - started > JOB_MAX_MS) throw new Error('Analysis ran for over 4 hours and was stopped.');
      try {
        job = await apiJson<JobStatus>(`/api/jobs/${job.job_id}`, { signal, timeoutMs: 15_000 });
        failures = 0;
      } catch (err) {
        if (signal?.aborted) throw err;
        if (err instanceof ApiError && err.status === 404) {
          throw new Error('The server lost this job (it may have restarted). Start the analysis again.');
        }
        if (++failures > 80) throw new Error('Lost the connection to the server while it was working.');
        onUpdate({ ...job, message: 'Connection lost, retrying...' });
      }
    }
  } catch (err) {
    if (signal?.aborted) void cancelRemote();
    throw err;
  }
  onUpdate(job);
  if (job.status === 'cancelled') throw new DOMException('Cancelled.', 'AbortError');
  if (job.status === 'failed') throw new ApiError(job.error || 'Analysis failed.', 500);
  return job.result as T;
}
