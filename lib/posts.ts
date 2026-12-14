/**
 * Ready-to-paste post text per platform: the model's text for a clip plus the campaign's
 * required tags, kept inside each platform's limits.
 */

/** What POST /api/post-text returns. */
export type PostText = {
  youtube_title: string;
  youtube_description: string;
  instagram_short: string;
  instagram_long: string;
  instagram_offtopic: string;
  tiktok: string;
  x: string;
  hashtags: string[];
  model?: string;
};

export type InstagramStyle = 'short' | 'long' | 'offtopic';

export type CampaignTags = {
  hashtags: string;
  tagsYoutube: string;
  tagsInstagram: string;
  tagsTiktok: string;
};

/** `dropped`: campaign hashtags that didn't fit the platform's limit. */
export type Post = { title?: string; text: string; dropped: string[] };
export type Posts = Record<'youtube' | 'instagram' | 'tiktok' | 'facebook' | 'x', Post>;

// Instagram allows 5 hashtags in a caption (since December 2025). TikTok is reported to do the
// same. YouTube allows more but shows 3 by the title, and punishes unrelated ones.
const MAX_HASHTAGS = 5;
const X_HASHTAGS = 2;
const X_LENGTH = 280;

function splitTags(value: string): { hashtags: string[]; mentions: string[] } {
  const words = value.split(/[\s,]+/).filter(Boolean);
  return {
    hashtags: words.filter((w) => w.startsWith('#') && w.length > 1),
    mentions: words.filter((w) => !w.startsWith('#')),
  };
}

function unique(tags: string[]): string[] {
  const seen = new Set<string>();
  return tags.filter((t) => {
    const key = t.toLowerCase();
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

function shorten(text: string, limit: number): string {
  if (text.length <= limit) return text;
  const cut = text.slice(0, Math.max(0, limit - 1));
  return `${cut.slice(0, cut.lastIndexOf(' ') > 0 ? cut.lastIndexOf(' ') : cut.length).trimEnd()}…`;
}

/** Campaign hashtags first (they are required), then the clip's own until the limit. */
function compose(body: string, required: string, suggested: string[], limit: number, maxLength = 0): Post {
  const { hashtags, mentions } = splitTags(required);
  const wanted = unique(hashtags);
  const tags = unique([...wanted, ...suggested]).slice(0, limit);
  const tail = [unique(mentions).join(' '), tags.join(' ')].filter(Boolean).join('\n\n');
  const room = maxLength ? maxLength - (tail ? tail.length + 2 : 0) : 0;
  const text = [room > 0 ? shorten(body, room) : body, tail].filter(Boolean).join('\n\n').trim();
  return { text, dropped: wanted.slice(limit) };
}

/** `text` null = the model's posts aren't there: fall back to the clip's own description. */
export function buildPosts(
  clip: { title: string; description?: string; hashtags?: string[] },
  text: PostText | null,
  tags: CampaignTags,
  instagramStyle: InstagramStyle
): Posts {
  const basic = clip.description || clip.title;
  const suggested = text?.hashtags.length ? text.hashtags : (clip.hashtags ?? []);
  const short = text?.instagram_short ?? basic;
  const instagram = !text
    ? basic
    : instagramStyle === 'long'
      ? text.instagram_long
      : instagramStyle === 'offtopic'
        ? `${short}\n\n${text.instagram_offtopic}`
        : short;
  return {
    youtube: {
      title: text?.youtube_title ?? clip.title,
      ...compose(text?.youtube_description ?? basic, `${tags.hashtags} ${tags.tagsYoutube}`, suggested, MAX_HASHTAGS),
    },
    instagram: compose(instagram, `${tags.hashtags} ${tags.tagsInstagram}`, suggested, MAX_HASHTAGS),
    tiktok: compose(text?.tiktok ?? basic, `${tags.hashtags} ${tags.tagsTiktok}`, suggested, MAX_HASHTAGS),
    facebook: compose(short, tags.hashtags, suggested, 3),
    x: compose(text?.x ?? basic, tags.hashtags, suggested, X_HASHTAGS, X_LENGTH),
  };
}
