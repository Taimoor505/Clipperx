/**
 * The clip-picking model the user chose, remembered between launches, and whether ClipperX
 * must stick to it (no switch to a free fallback model when it fails or is busy).
 */

export type ModelChoice = { model: string; alwaysUse: boolean };

export const DEFAULT_MODEL_CHOICE: ModelChoice = { model: '', alwaysUse: false };

const STORAGE_KEY = 'clipperx.modelChoice';

/** "auto:free" is the fallback chain itself, so "always use" means nothing for it. */
export function canAlwaysUse(model: string): boolean {
  return model !== 'auto:free';
}

/** A saved choice, or the default when it's missing, broken or names a model no longer offered. */
export function parseModelChoice(raw: string | null, knownModels: string[]): ModelChoice {
  if (!raw) return DEFAULT_MODEL_CHOICE;
  try {
    const value = JSON.parse(raw) as Partial<ModelChoice>;
    if (typeof value.model !== 'string' || !knownModels.includes(value.model)) return DEFAULT_MODEL_CHOICE;
    return { model: value.model, alwaysUse: value.alwaysUse === true && canAlwaysUse(value.model) };
  } catch {
    return DEFAULT_MODEL_CHOICE;
  }
}

export function loadModelChoice(knownModels: string[]): ModelChoice {
  try {
    return parseModelChoice(window.localStorage.getItem(STORAGE_KEY), knownModels);
  } catch {
    return DEFAULT_MODEL_CHOICE;
  }
}

export function saveModelChoice(choice: ModelChoice): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(choice));
  } catch {
    // Private mode or full storage: the choice just isn't remembered
  }
}

/** Form fields for /api/jobs/analyze. */
export function modelFormFields(choice: ModelChoice): [string, string][] {
  const fields: [string, string][] = [['llm_model', choice.model]];
  if (choice.alwaysUse && canAlwaysUse(choice.model)) fields.push(['model_fallback', 'false']);
  return fields;
}
