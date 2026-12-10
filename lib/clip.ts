/**
 * Shared clip types: what the backend returns for each picked clip, and its caption timing.
 */

export type CaptionPresetName =
  | 'Hormozi Pop'
  | 'Minimalist Clean'
  | 'Clean Minimalist'
  | 'Cyber Neon'
  | 'Red Highlight';

export interface WordTiming {
  word: string;
  start_time: number;
  end_time: number;
}

export interface TranscriptLine {
  start_offset: number;
  end_offset: number;
  text: string;
  words?: WordTiming[];
}

export interface ViralClipSegment {
  clip_id: number;
  title: string;
  start_time: string;
  end_time: string;
  duration_seconds: number;
  virality_score: number;
  hook_transcript: string;
  reasoning: string;
  transcript_lines: TranscriptLine[];
  /** Model suggestions: where a real photo/video would illustrate the clip (offsets in s) */
  broll_ideas?: { at: number; show: string }[];
  /** The AI's original range, kept once the clip is trimmed: captions are timed against it */
  origin_start?: string;
  origin_end?: string;
  /** Made from the user's timestamps, not picked by the AI (so it has no score) */
  from_timestamps?: boolean;
  /** Parts to keep, in seconds from start_time, when the clip jumps over something */
  segments?: [number, number][] | null;
  /** Editorial rubric the model filled, 0-10 per criterion (hook, emotion, ...) */
  rubric?: Record<string, number>;
  /** Weighted rubric score computed by the backend, 0-100 (a heuristic, not a view forecast) */
  final_score?: number;
  confidence?: number;
  needs_review?: boolean;
  review_reasons?: string[];
  /** On-screen hook text (max 8 words, not a transcript copy) */
  hook_line?: string;
  description?: string;
  hashtags?: string[];
  explanation?: string;
  /** The model that picked this clip */
  model?: string;
  /** The model's slow opening sentences were cut so the clip starts on its hook */
  lead_in_cut?: boolean;
}

/** '00:01:02.500', '01:02.5' or '62.5' to seconds. */
export function timestampToSeconds(ts: string): number {
  const parts = ts.trim().split(':');
  if (parts.length === 3) {
    return (
      parseInt(parts[0], 10) * 3600 +
      parseInt(parts[1], 10) * 60 +
      parseFloat(parts[2])
    );
  }
  if (parts.length === 2) {
    return parseInt(parts[0], 10) * 60 + parseFloat(parts[1]);
  }
  return parseFloat(ts) || 0;
}
