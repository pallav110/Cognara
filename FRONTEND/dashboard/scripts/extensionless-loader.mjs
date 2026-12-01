/**
 * A Node ESM loader for the contract tests.
 *
 * Two jobs:
 *
 * 1. Resolve extensionless relative imports (`./tokenManager`), which
 *    Vite handles but Node's ESM loader does not.
 * 2. Stub `src/config/api.js`, which reads `import.meta.env` at import
 *    time. `import.meta` is read-only in ESM, so the value cannot be
 *    injected from the test; the module is replaced instead.
 */
import { existsSync, statSync } from 'node:fs';
import { fileURLToPath, pathToFileURL } from 'node:url';
import path from 'node:path';

const STUBBED = new Set([
  path.resolve(process.cwd(), 'src/config/api.js'),
]);

const STUB_SOURCE = `
export const API_BASE_URL = 'http://localhost:9999';
export const BACKEND_URL = 'http://localhost:9999';
export function getBackendUrl() { return 'http://localhost:9999'; }
export default { API_BASE_URL, BACKEND_URL, getBackendUrl };
`;

export async function resolve(specifier, context, nextResolve) {
  if (specifier.startsWith('.') || specifier.startsWith('/')) {
    const parentPath = context.parentURL
      ? path.dirname(fileURLToPath(context.parentURL))
      : process.cwd();
    const base = path.resolve(parentPath, specifier);
    const candidates = [
      base,
      `${base}.js`,
      `${base}.jsx`,
      path.join(base, 'index.js'),
      path.join(base, 'index.jsx'),
    ];
    for (const candidate of candidates) {
      if (!existsSync(candidate)) continue;
      try {
        if (!statSync(candidate).isFile()) continue;
      } catch {
        continue;
      }
      if (STUBBED.has(path.resolve(candidate))) {
        return {
          url: `data:text/javascript,${encodeURIComponent(STUB_SOURCE)}`,
          shortCircuit: true,
        };
      }
      return { url: pathToFileURL(candidate).href, shortCircuit: true };
    }
  }
  return nextResolve(specifier, context);
}
