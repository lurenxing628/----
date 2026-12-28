'use strict';

const fs = require('node:fs');
const path = require('node:path');

const ROOT_DIR = path.resolve(__dirname, '../..');
const APP_DIR = path.join(ROOT_DIR, 'frontend/workbench/app');
delete process.env.ESBUILD_BINARY_PATH;
const esbuild = require(path.join(ROOT_DIR, 'vendor/node_modules/esbuild'));
if (esbuild.version !== '0.25.12') {
  throw new Error('Expected fixed esbuild version 0.25.12, got ' + esbuild.version);
}

const dynamicImportEsmCache = new Map();
function assertNoDynamicImport(code, relPath = '') {
  const cacheKey = relPath + '\0' + code;
  if (dynamicImportEsmCache.has(cacheKey)) return dynamicImportEsmCache.get(cacheKey);
  const esm = esbuild.transformSync(code, { loader: 'jsx', format: 'esm', charset: 'utf8', logLevel: 'silent' }).code;
  if (code.includes('import')) {
    const lowered = esbuild.transformSync(code, {
      loader: 'jsx', format: 'esm', charset: 'utf8', supported: { 'dynamic-import': false }, logLevel: 'silent',
    }).code;
    if (esm !== lowered) throw new Error('Dynamic import() is forbidden in offline workbench build: ' + relPath);
  }
  dynamicImportEsmCache.set(cacheKey, esm);
  return esm;
}

function checkImportGraph(inputs) {
  const active = new Set(), done = new Set();
  function visit(source) {
    if (done.has(source)) return;
    if (active.has(source)) {
      const stack = [...active];
      throw new Error('Circular workbench import: ' + stack.slice(stack.indexOf(source)).concat(source).join(' -> '));
    }
    active.add(source);
    for (const imp of inputs[source].imports) {
      if (imp.external) throw new Error('Unsupported bare or remote import specifier in offline build: ' + imp.path);
      if (imp.kind === 'import-statement' || imp.kind === 'require-call') visit(imp.path);
    }
    active.delete(source);
    done.add(source);
  }
  for (const source of Object.keys(inputs)) visit(source);
}

function bundleSingleEntry(entryAbs, appDir, inputSet) {
  const realAppDir = fs.realpathSync(appDir);
  const result = esbuild.buildSync({
    entryPoints: [entryAbs], bundle: true, platform: 'browser', format: 'iife', packages: 'external',
    target: 'chrome109', charset: 'utf8', write: false, metafile: true, logLevel: 'silent',
  });
  checkImportGraph(result.metafile.inputs);
  for (const depRelPath of Object.keys(result.metafile.inputs)) {
    const depAbs = fs.realpathSync(path.resolve(depRelPath));
    const rel = path.relative(realAppDir, depAbs).split(path.sep).join('/');
    if (rel.startsWith('..') || path.isAbsolute(rel)) throw new Error('Missing module in frontend/workbench/app: ' + rel);
    assertNoDynamicImport(fs.readFileSync(depAbs, 'utf8'), rel);
    inputSet.add(rel);
  }
  return result.outputFiles[0].text;
}

function bundleProduction(options = {}) {
  const appDir = options.appDir ? path.resolve(options.appDir) : APP_DIR, inputSet = new Set();
  const themeCode = bundleSingleEntry(path.join(appDir, 'theme.js'), appDir, inputSet);
  const mainCode = bundleSingleEntry(path.join(appDir, 'shell/main.jsx'), appDir, inputSet);
  return { outputs: [{ path: 'app/theme.js', code: themeCode }, { path: 'app/main.js', code: mainCode }], inputs: Array.from(inputSet).sort() };
}

if (require.main === module) {
  try {
    let out;
    if (process.argv.includes('--bundle-production')) {
      out = bundleProduction();
    } else {
      const input = JSON.parse(fs.readFileSync(0, 'utf8'));
      if (!input || input.mode !== 'production') {
        throw new Error('Only production mode is supported by compile.cjs');
      }
      out = bundleProduction(input);
    }
    process.stdout.write(JSON.stringify(out));
  } catch (error) {
    process.stderr.write(String(error && error.message ? error.message : error) + '\n');
    process.exit(1);
  }
}

module.exports = { bundleProduction };
