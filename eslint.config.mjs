import { defineConfig, globalIgnores } from 'eslint/config';
import next from 'eslint-config-next';

export default defineConfig([
  globalIgnores(['.next/**', '.next-desktop/**', 'desktop/**', 'vidgrab/**', 'apps/**', 'node_modules/**']),
  { extends: [...next] },
]);
