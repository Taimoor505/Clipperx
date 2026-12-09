/**
 * Pure helpers for the analysis flow (no React, no browser APIs), so they can be tested
 * with Node's own test runner.
 */
import type { JobStatus } from './api';

/** What the processing screen shows. `fraction` is null when the work's length is unknown. */
export type PipelineProgress = { step: number; fraction: number | null; label: string };

export type ContentType =
  | 'podcast' | 'interview' | 'tutorial' | 'product' | 'gaming' | 'reaction' | 'talking_head';

export const CONTENT_TYPES: { id: ContentType; label: string }[] = [
  { id: 'podcast', label: 'Podcast' },
  { id: 'interview', label: 'Interview' },
  { id: 'tutorial', label: 'Tutorial' },
  { id: 'product', label: 'Product demo / testimonial' },
  { id: 'talking_head', label: 'Talking head / motivational' },
  { id: 'reaction', label: 'Reaction' },
  { id: 'gaming', label: 'Gaming with commentary' },
];

/**
 * Maps a backend job's real stage to the step list shown while it works:
 * 0 get the video, 1 transcribe/measure/upload, 2 pick moments, 3 snap to sentences.
 * Only transcription reports a measured fraction; every other stage is shown as unknown.
 */
export function progressFromJob(job: Pick<JobStatus, 'status' | 'stage' | 'progress' | 'message'>): PipelineProgress {
  const step =
    job.stage === 'rank' ? 2
      : job.stage === 'build' || job.stage === 'done' ? 3
        : 1;
  const label = job.message || (job.status === 'queued' ? 'Waiting for the server to start' : 'Working');
  const fraction =
    job.stage === 'transcribe' && typeof job.progress === 'number'
      ? Math.max(0, Math.min(1, job.progress))
      : null;
  return { step, fraction, label };
}
