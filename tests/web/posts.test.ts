import assert from 'node:assert/strict';
import { test } from 'node:test';

import { buildPosts, type PostText } from '../../lib/posts.ts';

const TEXT: PostText = {
  youtube_title: 'YT title',
  youtube_description: 'YT description',
  instagram_short: 'Short one',
  instagram_long: 'Long one.\n\nMore.',
  instagram_offtopic: 'Why the sky is blue.',
  tiktok: 'TikTok text',
  x: 'X text',
  hashtags: ['#one', '#two', '#three', '#four', '#five'],
};
const CLIP = { title: 'Clip title', description: 'Clip description', hashtags: ['#clip'] };
const NONE = { hashtags: '', tagsYoutube: '', tagsInstagram: '', tagsTiktok: '' };
const count = (s: string) => (s.match(/#\w+/g) ?? []).length;

test('campaign tags come first and the total stays at five', () => {
  const p = buildPosts(CLIP, TEXT, { ...NONE, hashtags: '#bloom, #One', tagsInstagram: '@greg #ad' }, 'short');
  assert.equal(p.instagram.text, 'Short one\n\n@greg\n\n#bloom #One #ad #two #three');
  assert.equal(count(p.tiktok.text), 5);
  assert.deepEqual(p.instagram.dropped, []);
});

test('required tags over the limit are reported, not silently lost', () => {
  const p = buildPosts(CLIP, TEXT, { ...NONE, hashtags: '#a #b #c #d #e #f' }, 'short');
  assert.equal(count(p.instagram.text), 5);
  assert.deepEqual(p.instagram.dropped, ['#f']);
});

test('the Instagram style changes only Instagram', () => {
  const long = buildPosts(CLIP, TEXT, NONE, 'long');
  const off = buildPosts(CLIP, TEXT, NONE, 'offtopic');
  assert.ok(long.instagram.text.startsWith('Long one.\n\nMore.'));
  // The clip is still named before the unrelated text
  assert.ok(off.instagram.text.startsWith('Short one\n\n'));
  assert.ok(off.instagram.text.includes('Why the sky is blue.'));
  assert.equal(long.tiktok.text, off.tiktok.text);
  assert.ok(!off.youtube.text.includes('sky'));
});

test('X stays within 280 characters and two hashtags', () => {
  const p = buildPosts(CLIP, { ...TEXT, x: 'word '.repeat(80) }, NONE, 'short');
  assert.ok(p.x.text.length <= 280);
  assert.equal(count(p.x.text), 2);
});

test('without model text the clip’s own description is used', () => {
  const p = buildPosts(CLIP, null, NONE, 'long');
  assert.equal(p.youtube.title, 'Clip title');
  assert.equal(p.instagram.text, 'Clip description\n\n#clip');
});
