import assert from 'node:assert/strict';
import { test } from 'node:test';

import { progressFromJob } from '../../lib/pipeline.ts';

test('transcription reports its measured fraction', () => {
  const p = progressFromJob({ status: 'running', stage: 'transcribe', progress: 0.42, message: 'Transcribing speech' });
  assert.deepEqual(p, { step: 1, fraction: 0.42, label: 'Transcribing speech' });
});

test('stages without a measurable length never show a percentage', () => {
  for (const stage of ['rank', 'build', 'upload', 'signals', 'starting']) {
    assert.equal(progressFromJob({ status: 'running', stage, progress: 0.9, message: '' }).fraction, null, stage);
  }
});

test('stage order maps onto the visible steps', () => {
  const step = (stage: string) => progressFromJob({ status: 'running', stage, progress: null, message: '' }).step;
  assert.equal(step('transcribe'), 1);
  assert.equal(step('rank'), 2);
  assert.equal(step('build'), 3);
});

test('queued jobs say they are waiting, and fractions are clamped', () => {
  assert.equal(progressFromJob({ status: 'queued', stage: 'queued', progress: null, message: '' }).label,
    'Waiting for the server to start');
  assert.equal(progressFromJob({ status: 'running', stage: 'transcribe', progress: 1.7, message: '' }).fraction, 1);
});
