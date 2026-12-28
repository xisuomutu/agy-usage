import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as esbuild from 'esbuild';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const uiRoot = path.resolve(__dirname, '..');
const pluginRoot = path.resolve(uiRoot, '..');

const templatePath = path.join(uiRoot, 'index.html');
const mcpEntryTsPath = path.join(uiRoot, 'src', 'main.ts');
const sidecarEntryTsPath = path.join(uiRoot, 'src', 'sidecarMain.ts');
const entryCssPath = path.join(uiRoot, 'src', 'styles', 'app.css');
const outDir = path.join(pluginRoot, 'dist');
const outMcpHtmlPath = path.join(outDir, 'app.html');
const outSidecarHtmlPath = path.join(outDir, 'sidecar.html');

const MAX_BYTES = 10 * 1024 * 1024; // 10 MiB hard limit
const TARGET_KB = 200;

function collectSourceFiles(dir) {
  const result = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      result.push(...collectSourceFiles(full));
    } else if (entry.isFile() && /\.(ts|css|html)$/.test(entry.name)) {
      result.push(full);
    }
  }
  return result;
}

async function bundleEntry(entryPath) {
  const res = await esbuild.build({
    entryPoints: [entryPath],
    bundle: true,
    format: 'iife',
    platform: 'browser',
    target: ['es2022'],
    minify: true,
    treeShaking: true,
    legalComments: 'none',
    write: false,
    define: {
      'process.env.NODE_ENV': '"production"',
    },
  });
  const text = res.outputFiles?.[0]?.text ?? '';
  if (!text) {
    throw new Error(`esbuild produced empty JS output for ${entryPath}`);
  }
  return text.replace(/<\/script>/gi, '<\\/script>');
}

function validateHtmlBundle(label, html, { allowPreloadScript, forbidFetch }) {
  const errors = [];
  const totalBytes = Buffer.byteLength(html, 'utf8');
  if (totalBytes >= MAX_BYTES) {
    errors.push(`${label} size ${(totalBytes / (1024 * 1024)).toFixed(2)} MiB exceeds 10 MiB limit`);
  }

  const externalResourcePatterns = [
    { name: 'external <link href="http...">', re: /<link\b[^>]*\bhref\s*=\s*["']?\s*https?:\/\//i },
    { name: 'external <img src="http...">', re: /<img\b[^>]*\bsrc\s*=\s*["']?\s*https?:\/\//i },
    { name: 'external <iframe src>', re: /<iframe\b[^>]*\bsrc\s*=/i },
    { name: 'CSS external url(http...)', re: /url\(\s*["']?\s*https?:\/\//i },
    { name: 'CSS @import http...', re: /@import\s+(?:url\()?["']?\s*https?:\/\//i },
  ];
  for (const check of externalResourcePatterns) {
    if (check.re.test(html)) {
      errors.push(`Forbidden ${check.name} detected in ${label}`);
    }
  }

  const scriptSrcMatches = [...html.matchAll(/<script\b[^>]*\bsrc\s*=\s*["']([^"']+)["'][^>]*>/gi)];
  for (const m of scriptSrcMatches) {
    const src = m[1];
    if (!allowPreloadScript || src !== '/preload.js') {
      errors.push(`Forbidden <script src="${src}"> detected in ${label}`);
    }
  }
  if (allowPreloadScript && !html.includes('<script src="/preload.js"></script>')) {
    errors.push(`${label} is missing required <script src="/preload.js"></script>`);
  }

  const forbiddenStoragePatterns = [
    { name: 'localStorage', re: /\blocalStorage\b/ },
    { name: 'sessionStorage', re: /\bsessionStorage\b/ },
    { name: 'indexedDB', re: /\bindexedDB\b/i },
    { name: 'document.cookie', re: /\bdocument\.cookie\b/ },
  ];
  for (const check of forbiddenStoragePatterns) {
    if (check.re.test(html)) {
      errors.push(`Forbidden browser storage reference "${check.name}" detected in ${label}`);
    }
  }

  if (forbidFetch && /\bfetch\s*\(/.test(html)) {
    errors.push(`Forbidden fetch() detected in ${label}`);
  }

  return { errors, totalBytes };
}

async function build() {
  const [mcpJs, sidecarJs, cssBuild] = await Promise.all([
    bundleEntry(mcpEntryTsPath),
    bundleEntry(sidecarEntryTsPath),
    esbuild.build({
      entryPoints: [entryCssPath],
      bundle: true,
      minify: true,
      write: false,
    }),
  ]);

  const cssOut = cssBuild.outputFiles?.[0]?.text ?? '';
  if (!cssOut) {
    throw new Error('esbuild produced empty CSS output');
  }
  const safeCss = cssOut.replace(/<\/style>/gi, '<\\/style>');

  const template = fs.readFileSync(templatePath, 'utf8');
  if (!template.includes('<!-- __INLINE_STYLE__ -->') || !template.includes('<!-- __INLINE_SCRIPT__ -->')) {
    throw new Error('index.html is missing required inline markers');
  }

  const mcpHtml = template
    .replace('<!-- __INLINE_STYLE__ -->', () => `<style>${safeCss}</style>`)
    .replace('<!-- __INLINE_SCRIPT__ -->', () => `<script>${mcpJs}</script>`);

  const sidecarHtml = template
    .replace('<!-- __INLINE_STYLE__ -->', () => `<script src="/preload.js"></script>\n  <style>${safeCss}</style>`)
    .replace('<!-- __INLINE_SCRIPT__ -->', () => `<script>${sidecarJs}</script>`);

  fs.mkdirSync(outDir, { recursive: true });
  fs.writeFileSync(outMcpHtmlPath, mcpHtml, 'utf8');
  fs.writeFileSync(outSidecarHtmlPath, sidecarHtml, 'utf8');

  const errors = [];
  const mcpCheck = validateHtmlBundle('dist/app.html', mcpHtml, {
    allowPreloadScript: false,
    forbidFetch: true,
  });
  const sidecarCheck = validateHtmlBundle('dist/sidecar.html', sidecarHtml, {
    allowPreloadScript: true,
    forbidFetch: false,
  });
  errors.push(...mcpCheck.errors, ...sidecarCheck.errors);

  // Source-level hygiene checks: no external http(s) URLs anywhere; fetch() ONLY permitted in sidecarBridge.ts
  const srcFiles = collectSourceFiles(path.join(uiRoot, 'src'));
  for (const file of srcFiles) {
    const rel = path.relative(uiRoot, file).replace(/\\/g, '/');
    if (path.basename(file) === 'contracts.ts') continue;
    const text = fs.readFileSync(file, 'utf8');
    if (rel !== 'src/api/sidecarBridge.ts' && /\bfetch\s*\(/.test(text)) {
      errors.push(`Forbidden fetch() call in ${rel}`);
    }
    if (/https?:\/\//i.test(text)) {
      errors.push(`Forbidden http(s):// literal in ${rel}`);
    }
  }

  if (errors.length > 0) {
    console.error('[build-singlefile] Validation FAILED:');
    for (const err of errors) {
      console.error(`  - ${err}`);
    }
    process.exit(1);
  }

  const cssKb = (Buffer.byteLength(safeCss, 'utf8') / 1024).toFixed(2);
  const reportBundle = (outPath, jsStr, totalBytes) => {
    const totalKb = (totalBytes / 1024).toFixed(2);
    const jsKb = (Buffer.byteLength(jsStr, 'utf8') / 1024).toFixed(2);
    const targetNote =
      totalBytes / 1024 <= TARGET_KB
        ? `<= ${TARGET_KB} KB target`
        : `over ${TARGET_KB} KB soft target (< 10 MiB hard limit OK)`;
    console.log(`[build-singlefile] Built ${path.relative(pluginRoot, outPath)}`);
    console.log(`  Total: ${totalKb} KB (${totalBytes} bytes) [${targetNote}]`);
    console.log(`  JS:    ${jsKb} KB | CSS: ${cssKb} KB`);
  };

  reportBundle(outMcpHtmlPath, mcpJs, mcpCheck.totalBytes);
  reportBundle(outSidecarHtmlPath, sidecarJs, sidecarCheck.totalBytes);
  console.log('  Checks: size < 10 MiB PASS | zero external http(s) tags PASS | zero browser storage PASS | MCP zero fetch() PASS');
}

build().catch((err) => {
  console.error('[build-singlefile] Fatal build error:', err);
  process.exit(1);
});
