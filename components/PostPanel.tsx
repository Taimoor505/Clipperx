'use client';

import React, { useEffect, useState } from 'react';
import { motion } from 'motion/react';
import { Check, Copy, Loader2, RefreshCw, X } from 'lucide-react';
import { apiJson } from '@/lib/api';
import type { ViralClipSegment } from '@/lib/clip';
import { modelFormFields, type ModelChoice } from '@/lib/modelChoice';
import { buildPosts, type CampaignTags, type InstagramStyle, type PostText } from '@/lib/posts';

const INSTAGRAM_STYLES: { id: InstagramStyle; label: string; help: string }[] = [
  {
    id: 'short',
    label: 'Short (best)',
    help: 'One or two searchable lines and a question. Recommended: caption length barely changes reach, and the first line is what people see.',
  },
  {
    id: 'long',
    label: 'Long, on topic',
    help: 'A longer read about the clip. Good for teaching or story clips. It gives Instagram search more words to match.',
  },
  {
    id: 'offtopic',
    label: 'Long, unrelated',
    help: 'The style you see on meme pages: one line about the clip, then an unrelated read. Instagram’s head says long captions don’t move reach much. Check the campaign’s rules first, and fact-check the text.',
  },
];

// One request per clip, kept while the app is open so reopening the panel costs nothing
const cache = new Map<string, Promise<PostText>>();

function requestPosts(clip: ViralClipSegment, choice: ModelChoice, fresh: boolean): Promise<PostText> {
  const model = Object.fromEntries(modelFormFields(choice));
  const body = JSON.stringify({
    title: clip.title,
    transcript: (clip.transcript_lines ?? []).map((l) => l.text).join(' '),
    llm_model: model.llm_model,
    model_fallback: model.model_fallback !== 'false',
  });
  const saved = cache.get(body);
  if (saved && !fresh) return saved;
  const request = apiJson<PostText>('/api/post-text', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body,
    timeoutMs: 10 * 60_000,
  });
  cache.set(body, request);
  request.catch(() => {
    if (cache.get(body) === request) cache.delete(body);
  });
  return request;
}

function CopyBox({ label, initial, rows }: { label: string; initial: string; rows: number }) {
  const [text, setText] = useState(initial);
  const [status, setStatus] = useState<'idle' | 'copied' | 'failed'>('idle');
  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between">
        <span className="text-xs text-ink-muted">{label}</span>
        <button
          type="button"
          aria-label={`Copy ${label}`}
          onClick={async () => {
            try {
              await navigator.clipboard.writeText(text);
              setStatus('copied');
            } catch {
              setStatus('failed');
            }
            window.setTimeout(() => setStatus('idle'), 1500);
          }}
          className="h-7 px-2.5 rounded-md border border-line text-xs font-medium hover:bg-surface-2 cursor-pointer flex items-center gap-1.5"
        >
          {status === 'copied' ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />}
          {status === 'copied' ? 'Copied' : status === 'failed' ? 'Couldn’t copy' : 'Copy'}
        </button>
      </div>
      <textarea
        value={text}
        onChange={(e) => setText(e.target.value)}
        rows={rows}
        aria-label={label}
        className="w-full px-3 py-2 rounded-lg bg-canvas border border-line text-sm text-ink focus:outline-none focus:border-accent resize-y"
      />
    </div>
  );
}

/** Captions and hashtags per platform, written from the clip, with the campaign's tags added. */
export default function PostPanel({
  clip,
  tags,
  modelChoice,
  onClose,
}: {
  clip: ViralClipSegment;
  tags: CampaignTags;
  modelChoice: ModelChoice;
  onClose: () => void;
}) {
  const [posts, setPosts] = useState<PostText | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [attempt, setAttempt] = useState(0);
  const [style, setStyle] = useState<InstagramStyle>('short');

  useEffect(() => {
    let current = true;
    requestPosts(clip, modelChoice, attempt > 0)
      .then((result) => {
        if (!current) return;
        setPosts(result);
        setError(null);
      })
      .catch((err: unknown) => {
        if (current) setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (current) setLoading(false);
      });
    return () => {
      current = false;
    };
  }, [clip, modelChoice, attempt]);

  const rewrite = () => {
    setLoading(true);
    setAttempt((n) => n + 1);
  };

  const built = buildPosts(clip, posts, tags, style);
  const platforms = [
    { id: 'instagram', name: 'Instagram Reels', post: built.instagram, rows: style === 'short' ? 6 : 14 },
    { id: 'tiktok', name: 'TikTok', post: built.tiktok, rows: 5 },
    { id: 'youtube', name: 'YouTube Shorts', post: built.youtube, rows: 5 },
    { id: 'facebook', name: 'Facebook Reels', post: built.facebook, rows: 5 },
    { id: 'x', name: 'X', post: built.x, rows: 5 },
  ];

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      exit={{ opacity: 0 }}
      onClick={onClose}
      className="fixed inset-0 z-50 flex justify-end bg-overlay"
    >
      <motion.div
        role="dialog"
        aria-label="Caption and hashtags"
        initial={{ x: 32, opacity: 0 }}
        animate={{ x: 0, opacity: 1 }}
        exit={{ x: 32, opacity: 0 }}
        transition={{ duration: 0.18, ease: 'easeOut' }}
        onClick={(e) => e.stopPropagation()}
        className="h-full w-full max-w-md border-l border-line bg-surface overflow-y-auto"
      >
        <div className="sticky top-0 z-10 flex items-center justify-between gap-3 border-b border-line bg-surface px-5 h-14">
          <div className="min-w-0">
            <h3 className="text-[15px] font-semibold">Caption and hashtags</h3>
            <p className="text-xs text-ink-muted truncate">{clip.title}</p>
          </div>
          <div className="flex items-center gap-1.5 shrink-0">
            <button
              type="button"
              onClick={rewrite}
              disabled={loading}
              className="h-8 px-2.5 rounded-lg border border-line text-xs font-medium hover:bg-surface-2 cursor-pointer flex items-center gap-1.5 disabled:opacity-60"
            >
              <RefreshCw className="w-3.5 h-3.5" />
              {error ? 'Try again' : 'Rewrite'}
            </button>
            <button
              type="button"
              onClick={onClose}
              aria-label="Close caption and hashtags"
              className="w-8 h-8 rounded-lg text-ink-muted hover:text-ink hover:bg-surface-2 flex items-center justify-center cursor-pointer"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
        </div>

        <div className="p-5 space-y-6">
          {loading ? (
            <p role="status" className="flex items-center gap-2 text-sm text-ink-muted">
              <Loader2 className="w-4 h-4 animate-spin" />
              Writing a post for each platform. Free models can take a minute.
            </p>
          ) : (
            <>
              {error && (
                <p role="alert" className="text-sm text-danger">
                  {posts ? 'Couldn’t rewrite these, so the last version is still here. ' : 'Couldn’t write the posts, so these use the clip’s basic description. '}
                  {error}
                </p>
              )}
              {platforms.map(({ id, name, post, rows }) => (
                <section key={id} aria-label={name} className="space-y-2.5">
                  <h4 className="text-sm font-semibold">{name}</h4>
                  {id === 'instagram' && posts && (
                    <div className="space-y-1.5">
                      <div role="group" aria-label="Instagram caption style" className="flex rounded-lg border border-line p-0.5">
                        {INSTAGRAM_STYLES.map((s) => (
                          <button
                            key={s.id}
                            type="button"
                            aria-pressed={style === s.id}
                            onClick={() => setStyle(s.id)}
                            className={`flex-1 h-8 rounded-md text-xs font-medium cursor-pointer ${
                              style === s.id ? 'bg-surface-2 text-ink' : 'text-ink-muted hover:text-ink'
                            }`}
                          >
                            {s.label}
                          </button>
                        ))}
                      </div>
                      <p className="text-[11px] text-ink-subtle">
                        {INSTAGRAM_STYLES.find((s) => s.id === style)?.help}
                      </p>
                    </div>
                  )}
                  {post.title && <CopyBox key={`t${post.title}`} label={`${name} title`} initial={post.title} rows={2} />}
                  <CopyBox key={post.text} label={`${name} caption`} initial={post.text} rows={rows} />
                  {post.dropped.length > 0 && (
                    <p className="text-xs text-danger">
                      Over this platform&rsquo;s hashtag limit, left out: {post.dropped.join(' ')}
                    </p>
                  )}
                </section>
              ))}
              <p className="text-[11px] text-ink-subtle">
                Hashtags come from what&rsquo;s said in the clip, not from live trend data. Your
                campaign&rsquo;s tags (Settings, under Post caption tags) always go first.
                {posts?.model && ` Written by ${posts.model}. Read it before you post.`}
              </p>
            </>
          )}
        </div>
      </motion.div>
    </motion.div>
  );
}
