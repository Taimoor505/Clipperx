'use client';

import React from 'react';
import { motion, AnimatePresence } from 'motion/react';
import { X } from 'lucide-react';
import { timestampToSeconds } from './VerticalShortPlayer';
import type { ViralClipSegment } from './VerticalShortPlayer';

export interface ViralityInsightsModalProps {
  clip?: ViralClipSegment | null;
  isOpen: boolean;
  onClose: () => void;
}

/** Labels for the backend rubric keys (apps/api/app/editorial.py RUBRIC_LABELS) */
const RUBRIC_LABELS: Record<string, string> = {
  hook: 'Hook strength',
  emotion: 'Emotional engagement',
  curiosity: 'Curiosity / retention',
  standalone: 'Standalone context',
  payoff: 'Story / payoff',
  shareability: 'Shareability',
  visual: 'Visual potential',
  ending: 'Ending quality',
};

function clock(total: number): string {
  const s = Math.max(0, Math.round(total));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = String(s % 60).padStart(2, '0');
  return h ? `${h}:${String(m).padStart(2, '0')}:${sec}` : `${m}:${sec}`;
}

function modelName(id: string): string {
  return id.split('/').pop()?.replace(':free', ' (free)') || id;
}

/**
 * Why a clip was picked: only what the model returned (rubric, confidence, reasoning) and
 * what the backend computed from it (weighted score, review flags), plus where the clip sits.
 */
export default function ViralityInsightsModal({ clip, isOpen, onClose }: ViralityInsightsModalProps) {
  const rubric = clip?.rubric ? Object.entries(clip.rubric) : [];
  const reasons = clip?.review_reasons ?? [];
  const explanation = clip?.explanation || clip?.reasoning;
  return (
    <AnimatePresence>
      {isOpen && clip && (
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          onClick={onClose}
          className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-overlay"
        >
          <motion.div
            role="dialog"
            aria-labelledby="why-title"
            initial={{ y: 8, opacity: 0 }}
            animate={{ y: 0, opacity: 1 }}
            exit={{ y: 8, opacity: 0 }}
            transition={{ duration: 0.15 }}
            onClick={(e) => e.stopPropagation()}
            className="w-full max-w-md max-h-[90vh] overflow-y-auto rounded-xl border border-line bg-surface p-6 shadow-lg"
          >
            <div className="flex items-start justify-between gap-4">
              <div>
                <h3 id="why-title" className="text-[15px] font-semibold">
                  Why this clip
                </h3>
                <p className="mt-0.5 text-sm text-ink-muted">{clip.title}</p>
              </div>
              <button
                type="button"
                onClick={onClose}
                aria-label="Close"
                className="w-8 h-8 -mr-2 -mt-1 rounded-lg text-ink-muted hover:text-ink hover:bg-surface-2 flex items-center justify-center cursor-pointer"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <dl className="mt-5 grid grid-cols-3 gap-3">
              <div className="rounded-lg bg-surface-2 px-3 py-2.5">
                <dt className="text-xs text-ink-muted">Score</dt>
                <dd className="text-xl font-semibold tabular-nums">{clip.virality_score}</dd>
              </div>
              <div className="rounded-lg bg-surface-2 px-3 py-2.5">
                <dt className="text-xs text-ink-muted">Length</dt>
                <dd className="text-xl font-semibold tabular-nums">{clock(clip.duration_seconds)}</dd>
              </div>
              <div className="rounded-lg bg-surface-2 px-3 py-2.5">
                <dt className="text-xs text-ink-muted">From</dt>
                <dd className="text-xl font-semibold tabular-nums">{clock(timestampToSeconds(clip.start_time))}</dd>
              </div>
            </dl>

            {reasons.length > 0 && (
              <div className="mt-5 rounded-lg border border-line bg-surface-2 px-3 py-2.5">
                <h4 className="text-xs font-medium text-ink">Worth checking before you post</h4>
                <ul className="mt-1 list-disc pl-4 text-sm text-ink-muted space-y-0.5">
                  {reasons.map((r) => (
                    <li key={r}>{r}</li>
                  ))}
                </ul>
              </div>
            )}

            {rubric.length > 0 && (
              <div className="mt-5">
                <h4 className="text-xs text-ink-muted">How the model rated it (0&ndash;10)</h4>
                <ul className="mt-2 space-y-1.5">
                  {rubric.map(([key, value]) => (
                    <li key={key} className="grid grid-cols-[1fr_auto] items-center gap-x-3 text-sm">
                      <span>{RUBRIC_LABELS[key] ?? key}</span>
                      <span className="tabular-nums text-ink-muted">{value}</span>
                      <span className="col-span-2 h-1.5 rounded-full bg-surface-2 overflow-hidden" aria-hidden>
                        <span
                          className="block h-full rounded-full bg-accent"
                          style={{ width: `${Math.max(0, Math.min(10, value)) * 10}%` }}
                        />
                      </span>
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {clip.hook_transcript && (
              <div className="mt-5">
                <h4 className="text-xs text-ink-muted">Opening line</h4>
                <p className="mt-1 text-[15px] leading-relaxed">&ldquo;{clip.hook_transcript}&rdquo;</p>
              </div>
            )}

            {clip.hook_line && (
              <div className="mt-4">
                <h4 className="text-xs text-ink-muted">On-screen hook</h4>
                <p className="mt-1 text-sm">{clip.hook_line}</p>
              </div>
            )}

            {explanation && (
              <div className="mt-4">
                <h4 className="text-xs text-ink-muted">What the model saw</h4>
                <p className="mt-1 text-sm leading-relaxed text-ink">{explanation}</p>
              </div>
            )}

            {clip.lead_in_cut && (
              <p className="mt-4 text-sm text-ink-muted">
                The clip starts on its strongest line, so some build-up before it was cut.
              </p>
            )}

            <p className="mt-5 text-xs text-ink-subtle">
              {rubric.length > 0
                ? 'The score is a weighted sum of the ratings above, computed by ClipperX. '
                : 'The score is the model’s own 0–100 estimate. '}
              It is a guide to editing quality, not a prediction of views.
              {typeof clip.confidence === 'number' &&
                ` Model confidence: ${Math.round(clip.confidence * 100)}%.`}
              {clip.model && ` Picked by ${modelName(clip.model)}.`}
            </p>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>
  );
}
