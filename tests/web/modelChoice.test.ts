import { test } from 'node:test';
import assert from 'node:assert/strict';

import { DEFAULT_MODEL_CHOICE, modelFormFields, parseModelChoice } from '../../lib/modelChoice.ts';

const KNOWN = ['', 'auto:free', 'nvidia/nemotron-3-ultra-550b-a55b:free'];
const ULTRA = 'nvidia/nemotron-3-ultra-550b-a55b:free';

test('a saved choice comes back', () => {
  const raw = JSON.stringify({ model: ULTRA, alwaysUse: true });
  assert.deepEqual(parseModelChoice(raw, KNOWN), { model: ULTRA, alwaysUse: true });
});

test('missing, broken or retired choices fall back to the default', () => {
  assert.deepEqual(parseModelChoice(null, KNOWN), DEFAULT_MODEL_CHOICE);
  assert.deepEqual(parseModelChoice('{not json', KNOWN), DEFAULT_MODEL_CHOICE);
  assert.deepEqual(parseModelChoice(JSON.stringify({ model: 'gone/model' }), KNOWN), DEFAULT_MODEL_CHOICE);
});

test('always-use turns the fallback off in the request', () => {
  assert.deepEqual(modelFormFields({ model: ULTRA, alwaysUse: true }), [
    ['llm_model', ULTRA],
    ['model_fallback', 'false'],
  ]);
  assert.deepEqual(modelFormFields({ model: ULTRA, alwaysUse: false }), [['llm_model', ULTRA]]);
});

test('always-use is ignored for the auto chain', () => {
  assert.deepEqual(parseModelChoice(JSON.stringify({ model: 'auto:free', alwaysUse: true }), KNOWN), {
    model: 'auto:free',
    alwaysUse: false,
  });
  assert.deepEqual(modelFormFields({ model: 'auto:free', alwaysUse: true }), [['llm_model', 'auto:free']]);
});
