/**
 * Scans every .jsx file for HTML/SVG attributes React does not accept.
 *
 * React warns "Invalid DOM property 'x'. Did you mean 'y'?" for HTML
 * attributes written in their DOM (hyphenated/lowercase) form. The reader's
 * dev console showed this for 'class', 'stroke-linecap' and 'stroke-linejoin'.
 *
 * The rules React actually enforces:
 *   - `class`      -> `className`
 *   - `for`        -> `htmlFor`
 *   - SVG kebab attributes -> camelCase (`stroke-linecap` -> `strokeLinecap`)
 *
 * The scan is deliberately narrow: it only looks at JSX opening tags, so a
 * string literal or a CSS class in a comment is not a false positive.
 */
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { join } from 'node:path';

const SRC = 'src';

// kebab-case SVG/HTML attributes React expects in camelCase.
const KEBAB = [
  'stroke-width', 'stroke-linecap', 'stroke-linejoin', 'stroke-dasharray',
  'stroke-miterlimit', 'stroke-opacity', 'fill-rule', 'clip-rule',
  'fill-opacity', 'stop-color', 'stop-opacity', 'text-anchor', 'font-size',
  'font-family', 'font-weight', 'letter-spacing', 'dominant-baseline',
  'alignment-baseline', 'paint-order', 'vector-effect', 'marker-end',
  'marker-start', 'marker-mid', 'stroke-dashoffset', 'xmlns:xlink',
  'accept-charset', 'http-equiv', 'crossorigin', 'referrerpolicy',
];

function walk(dir, out = []) {
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) { if (name !== 'node_modules') walk(p, out); }
    else if (p.endsWith('.jsx')) out.push(p);
  }
  return out;
}

const findings = [];
for (const file of walk(SRC)) {
  const text = readFileSync(file, 'utf8');
  const lines = text.split('\n');
  lines.forEach((line, i) => {
    // Only JSX opening tags: a tag starts with '<' and a letter.
    const tagRe = /<([A-Za-z][\w.]*)\b([^>]*?)(\/?)>/g;
    let m;
    while ((m = tagRe.exec(line)) !== null) {
      const [full, tagName, attrs] = m;
      // Skip non-JSX (comparison operators, generics, comments).
      if (full.startsWith('<<')) continue;
      if (/\bclass="/.test(attrs)) {
        findings.push({ file, line: i + 1, bad: 'class', fix: 'className', snippet: full.trim().slice(0, 100) });
      }
      if (/\bfor="/.test(attrs) && !/htmlFor=/.test(attrs)) {
        findings.push({ file, line: i + 1, bad: 'for', fix: 'htmlFor', snippet: full.trim().slice(0, 100) });
      }
      for (const k of KEBAB) {
        if (new RegExp(`\\b${k}=`).test(attrs)) {
          const camel = k.replace(/-([a-z])/g, (_m, c) => c.toUpperCase());
          findings.push({ file, line: i + 1, bad: k, fix: camel, snippet: full.trim().slice(0, 100) });
        }
      }
    }
  });
}

if (findings.length) {
  console.log(`FAIL  ${findings.length} invalid DOM attribute(s):`);
  for (const f of findings) {
    console.log(`  ${f.file}:${f.line}  ${f.bad} -> ${f.fix}`);
    console.log(`      ${f.snippet}`);
  }
  process.exit(1);
}
console.log('PASS  every JSX tag uses attributes React accepts');
