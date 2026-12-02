'use strict';
/**
 * V5 Module 4 Part B Parser: Parse NODE_V8_COVERAGE JSON files in
 * `/tmp/aps_full_ast_audit/v8_cov_v5` and produce `/tmp/aps_full_ast_audit/v5_v8_cov.json`.
 *
 * V5 fixes over V4:
 * 1. Removes the 50-item truncation cap on unexecuted functions: outputs COMPLETE
 *    `executed_functions`, `unexecuted_functions`, `executed_named_functions`,
 *    and `unexecuted_named_functions` lists for every module!
 * 2. Classifies controlled `frontend/workbench/app/` modules (including own
 *    `shared/runtime/react.js`) as `frontend_app_module`, and excludes only
 *    `frontend/vendor/` / external vendor bundles as `vendor_bundle`.
 * 3. Fails loudly (non-zero exit) when `v8_run_meta_v5.json` is missing, `runs`
 *    is empty, any contract run failed, or no valid V8 JSON dump files exist.
 */
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const { fileURLToPath } = require('node:url');

function discoverRepoRoot() {
  if (process.env.APS_V5_REPO_ROOT) return path.resolve(process.env.APS_V5_REPO_ROOT);
  let cur = __dirname;
  for (let i = 0; i < 8; i += 1) {
    if (fs.existsSync(path.join(cur, 'pyproject.toml'))) return cur;
    const parent = path.dirname(cur);
    if (parent === cur) break;
    cur = parent;
  }
  return path.resolve(__dirname, '..', '..', '..', '..');
}

function resolveWithExistingAncestor(targetPath) {
  const abs = path.resolve(targetPath);
  let cur = abs;
  const tail = [];
  while (!fs.existsSync(cur)) {
    const parent = path.dirname(cur);
    if (parent === cur) return abs;
    tail.push(path.basename(cur));
    cur = parent;
  }
  return path.join(fs.realpathSync(cur), ...tail.reverse());
}

function ensureExternalOutDir(outDir, repoRoot) {
  const absOut = path.resolve(outDir);
  const realRepo = fs.realpathSync(repoRoot);
  const realOut = resolveWithExistingAncestor(absOut);
  if (realOut === realRepo || realOut.startsWith(realRepo + path.sep)) {
    throw new Error(`V5 audit path must be outside REPO_ROOT (${repoRoot}), got: ${absOut}`);
  }
  return absOut;
}

const REPO_ROOT = discoverRepoRoot();
const OUT_DIR = ensureExternalOutDir(process.env.APS_V5_AUDIT_OUT_DIR || '/tmp/aps_full_ast_audit', REPO_ROOT);

function parseCliArgs(argv) {
  let metaPath = path.join(OUT_DIR, 'v8_run_meta_v5.json');
  let outPath = path.join(OUT_DIR, 'v5_v8_cov.json');
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--meta' && i + 1 < argv.length) {
      metaPath = path.resolve(argv[++i]);
    } else if (arg === '--out' && i + 1 < argv.length) {
      outPath = path.resolve(argv[++i]);
    } else {
      throw new Error(`Unknown or incomplete CLI argument: ${arg}`);
    }
  }
  return {
    metaPath: ensureExternalOutDir(metaPath, REPO_ROOT),
    outPath: ensureExternalOutDir(outPath, REPO_ROOT),
  };
}

function walkJsonFiles(rootDir, prefix = '') {
  const out = [];
  for (const ent of fs.readdirSync(rootDir, { withFileTypes: true })) {
    const rel = prefix ? `${prefix}/${ent.name}` : ent.name;
    const full = path.join(rootDir, ent.name);
    if (ent.isDirectory()) {
      out.push(...walkJsonFiles(full, rel));
    } else if (ent.name.endsWith('.json')) {
      out.push(rel);
    }
  }
  return out.sort();
}

function normalizeUrl(rawUrl) {
  if (!rawUrl) return '<anonymous>';
  if (rawUrl.startsWith('file://')) {
    try {
      const p = fileURLToPath(rawUrl);
      if (p.startsWith(REPO_ROOT + '/')) return p.slice(REPO_ROOT.length + 1);
      return p;
    } catch (_) {
      return rawUrl;
    }
  }
  if (rawUrl.startsWith(REPO_ROOT + '/')) return rawUrl.slice(REPO_ROOT.length + 1);
  return rawUrl;
}

function isVendorUrl(normUrl) {
  const lower = normUrl.toLowerCase();
  return (
    lower.includes('/vendor/') ||
    lower.startsWith('vendor/') ||
    lower.startsWith('frontend/vendor/') ||
    lower.startsWith('static/workbench/vendor/')
  );
}

function main() {
  const { metaPath, outPath } = parseCliArgs(process.argv.slice(2));
  if (!fs.existsSync(metaPath)) {
    throw new Error(`Missing required V8 run metadata: ${metaPath} (run run_v5_v8_cov.py first)`);
  }
  const runMeta = JSON.parse(fs.readFileSync(metaPath, 'utf8'));
  if (!runMeta || typeof runMeta.v8_batch_id !== 'string' || !runMeta.v8_batch_id.trim()) {
    throw new Error(`Missing non-empty v8_batch_id in ${metaPath} (re-run run_v5_v8_cov.py)`);
  }
  const v8BatchId = runMeta.v8_batch_id.trim();
  const rawDumpDir = typeof runMeta.v8_dump_dir === 'string' ? runMeta.v8_dump_dir.trim() : '';
  const expectedDirName = `v8_cov_v5_${v8BatchId}`;
  if (
    !rawDumpDir ||
    rawDumpDir !== expectedDirName ||
    rawDumpDir.includes('/') ||
    rawDumpDir.includes('\\') ||
    rawDumpDir.includes('..')
  ) {
    throw new Error(`v8_dump_dir must be relative dir name ${expectedDirName}, got ${runMeta.v8_dump_dir}`);
  }
  const realOutDir = fs.existsSync(OUT_DIR) ? fs.realpathSync(OUT_DIR) : OUT_DIR;
  const v8Dir = path.join(OUT_DIR, rawDumpDir);
  if (!fs.existsSync(v8Dir) || !fs.statSync(v8Dir).isDirectory()) {
    throw new Error(`Missing V8 coverage directory: ${v8Dir}`);
  }
  const realV8Dir = fs.realpathSync(v8Dir);
  if (path.dirname(realV8Dir) !== realOutDir) {
    throw new Error(`v8_dump_dir must be a direct child of ${realOutDir}, got: ${realV8Dir}`);
  }
  if (!Array.isArray(runMeta.runs) || runMeta.runs.length === 0) {
    throw new Error(`Invalid or empty contract runs in ${metaPath}`);
  }
  const failedRuns = runMeta.runs.filter(r => r.returncode !== 0);
  if (failedRuns.length > 0) {
    const names = failedRuns.map(r => `${r.name}(rc=${r.returncode})`).join(', ');
    throw new Error(`Node UI contract runs failed (${failedRuns.length}/${runMeta.runs.length}): ${names}`);
  }

  // Walk all real frontend/workbench/app JS/JSX files on disk first (ground-truth denominator!)
  const appDir = path.join(REPO_ROOT, 'frontend/workbench/app');
  const allAppFiles = [];
  function walk(dir, prefix = '') {
    if (!fs.existsSync(dir)) return;
    for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
      const rel = prefix ? `${prefix}/${ent.name}` : ent.name;
      if (ent.isDirectory()) walk(path.join(dir, ent.name), rel);
      else if (ent.name.endsWith('.js') || ent.name.endsWith('.jsx')) allAppFiles.push(rel);
    }
  }
  walk(appDir);
  allAppFiles.sort();
  const appFileSet = new Set(allAppFiles);

  function resolveAppRel(normUrl) {
    const prefix = 'frontend/workbench/app/';
    if (normUrl.startsWith(prefix)) {
      const stripped = normUrl.slice(prefix.length);
      if (appFileSet.has(stripped)) return stripped;
    }
    if (appFileSet.has(normUrl)) return normUrl;
    return null;
  }

  function classifyScript(normUrl) {
    if (normUrl.startsWith('node:') || normUrl.startsWith('internal/')) return 'node_internal';
    if (normUrl.includes('/node_modules/') || normUrl.startsWith('node_modules/')) return 'node_modules';
    if (normUrl.startsWith('tests/')) return 'contract_test';
    if (normUrl.startsWith('scripts/')) return 'build_script';
    if (resolveAppRel(normUrl) !== null) return 'frontend_app_module';
    if (isVendorUrl(normUrl)) return 'vendor_bundle';
    if (normUrl.startsWith('frontend/')) return 'frontend_other';
    if (normUrl.endsWith('.js') || normUrl.endsWith('.jsx')) return 'vm_other_module';
    return 'other';
  }

  const jsonFiles = walkJsonFiles(v8Dir);
  if (jsonFiles.length === 0) {
    throw new Error(`No V8 coverage JSON files found in ${v8Dir}`);
  }
  const expectedFilesSet = new Set();
  for (const r of runMeta.runs) {
    if (!Array.isArray(r.v8_dump_files) || r.v8_dump_files.length === 0) {
      throw new Error(`Run entry "${r.name}" in ${metaPath} is missing non-empty v8_dump_files`);
    }
    if (
      typeof r.contract_dir !== 'string' ||
      !r.contract_dir.trim() ||
      r.contract_dir.includes('/') ||
      r.contract_dir.includes('\\') ||
      r.contract_dir.includes('..')
    ) {
      throw new Error(`Run entry "${r.name}" in ${metaPath} is missing valid non-empty contract_dir`);
    }
    const contractPrefix = `${r.contract_dir.trim()}/`;
    for (const f of r.v8_dump_files) {
      if (
        typeof f !== 'string' ||
        !f.endsWith('.json') ||
        f.startsWith('/') ||
        f.includes('..') ||
        f.includes('\\')
      ) {
        throw new Error(`Invalid v8_dump_files entry "${f}" for run "${r.name}" in ${metaPath}`);
      }
      if (!f.startsWith(contractPrefix)) {
        throw new Error(`v8_dump_files entry "${f}" for run "${r.name}" escapes contract_dir "${r.contract_dir}"`);
      }
      if (expectedFilesSet.has(f)) {
        throw new Error(`Duplicate v8_dump_files entry "${f}" across runs in ${metaPath}`);
      }
      expectedFilesSet.add(f);
    }
  }
  const expectedFiles = Array.from(expectedFilesSet).sort();
  const actualFilesSet = new Set(jsonFiles);
  const missingFiles = expectedFiles.filter(f => !actualFilesSet.has(f));
  const extraFiles = jsonFiles.filter(f => !expectedFilesSet.has(f));
  if (missingFiles.length > 0 || extraFiles.length > 0) {
    throw new Error(
      `V8 dump files mismatch between ${metaPath} and ${v8Dir}: ` +
      `missing=[${missingFiles.join(', ')}], unexpected=[${extraFiles.join(', ')}]`
    );
  }

  const scriptsMap = new Map();
  let validV8Files = 0;

  for (const jf of jsonFiles) {
    const full = path.join(v8Dir, jf);
    const data = JSON.parse(fs.readFileSync(full, 'utf8'));
    if (!data || !Array.isArray(data.result)) {
      throw new Error(`Invalid V8 coverage JSON (missing result array): ${full}`);
    }
    if (data.result.length > 0) {
      validV8Files += 1;
    }
    const resultList = data.result;
    for (const script of resultList) {
      const rawUrl = script.url || '';
      if (!rawUrl || rawUrl.startsWith('node:') || rawUrl.startsWith('internal/')) continue;
      const normUrl = normalizeUrl(rawUrl);
      const kind = classifyScript(normUrl);
      if (kind === 'node_internal' || kind === 'node_modules') continue;

      const appRel = kind === 'frontend_app_module' ? resolveAppRel(normUrl) : null;
      const canonicalKey = appRel !== null ? `frontend/workbench/app/${appRel}` : normUrl;

      let rec = scriptsMap.get(canonicalKey);
      if (!rec) {
        rec = {
          url: canonicalKey,
          app_rel: appRel,
          kind,
          seen_in_v8_dumps: 0,
          functions: new Map(),
        };
        scriptsMap.set(canonicalKey, rec);
      }
      rec.seen_in_v8_dumps += 1;

      for (const fn of script.functions || []) {
        const ranges = fn.ranges || [];
        if (ranges.length === 0) continue;
        const root = ranges[0];
        const fnKey = `${fn.functionName || '<anon>'}@${root.startOffset}-${root.endOffset}`;
        let f = rec.functions.get(fnKey);
        if (!f) {
          f = {
            name: fn.functionName || '<anonymous>',
            startOffset: root.startOffset,
            endOffset: root.endOffset,
            totalCount: 0,
            executed: false,
            subRanges: new Map(),
          };
          rec.functions.set(fnKey, f);
        }
        f.totalCount += root.count || 0;
        if ((root.count || 0) > 0) f.executed = true;
        for (const r of ranges) {
          const rk = `${r.startOffset}-${r.endOffset}`;
          f.subRanges.set(rk, (f.subRanges.get(rk) || 0) + (r.count || 0));
        }
      }
    }
  }

  if (validV8Files === 0) {
    throw new Error(`No valid non-empty V8 coverage result entries found in ${v8Dir}`);
  }

  fs.mkdirSync(path.dirname(outPath), { recursive: true });
  const appModules = [];
  const vendorModules = [];
  const otherFrontendModules = [];
  const contractTests = [];
  const buildScripts = [];

  for (const rec of scriptsMap.values()) {
    const fns = Array.from(rec.functions.values());
    const executedFns = fns.filter(f => f.executed);
    const unexecutedFns = fns.filter(f => !f.executed);

    let totalRanges = 0;
    let zeroRanges = 0;
    for (const f of fns) {
      for (const cnt of f.subRanges.values()) {
        totalRanges += 1;
        if (cnt === 0) zeroRanges += 1;
      }
    }

    const isNamed = f => f.name !== '<anonymous>' && f.name !== '';

    const summaryObj = {
      url: rec.url,
      app_rel: rec.app_rel,
      kind: rec.kind,
      seen_in_v8_dumps: rec.seen_in_v8_dumps,
      total_functions: fns.length,
      executed_functions_count: executedFns.length,
      unexecuted_functions_count: unexecutedFns.length,
      function_cov_pct: fns.length ? Number(((executedFns.length / fns.length) * 100).toFixed(2)) : 0,
      total_ranges: totalRanges,
      zero_hit_ranges: zeroRanges,
      range_cov_pct: totalRanges ? Number((((totalRanges - zeroRanges) / totalRanges) * 100).toFixed(2)) : 0,
      // COMPLETE untruncated lists for V5!
      executed_functions: executedFns.map(f => ({
        name: f.name,
        startOffset: f.startOffset,
        endOffset: f.endOffset,
        count: f.totalCount,
      })),
      unexecuted_functions: unexecutedFns.map(f => ({
        name: f.name,
        startOffset: f.startOffset,
        endOffset: f.endOffset,
      })),
      executed_named_functions: executedFns
        .filter(isNamed)
        .map(f => ({ name: f.name, startOffset: f.startOffset, endOffset: f.endOffset, count: f.totalCount })),
      unexecuted_named_functions: unexecutedFns
        .filter(isNamed)
        .map(f => ({ name: f.name, startOffset: f.startOffset, endOffset: f.endOffset })),
    };

    if (rec.kind === 'frontend_app_module') {
      appModules.push(summaryObj);
    } else if (rec.kind === 'vendor_bundle') {
      vendorModules.push({
        url: rec.url,
        kind: rec.kind,
        seen_in_v8_dumps: rec.seen_in_v8_dumps,
        total_functions: fns.length,
        executed_functions_count: executedFns.length,
      });
    } else if (rec.kind === 'contract_test') {
      contractTests.push({
        url: rec.url,
        total_functions: fns.length,
        executed_functions_count: executedFns.length,
        range_cov_pct: summaryObj.range_cov_pct,
      });
    } else if (rec.kind === 'build_script') {
      buildScripts.push({ url: rec.url, total_functions: fns.length });
    } else {
      otherFrontendModules.push(summaryObj);
    }
  }

  appModules.sort((a, b) => a.url.localeCompare(b.url));
  vendorModules.sort((a, b) => a.url.localeCompare(b.url));
  otherFrontendModules.sort((a, b) => a.url.localeCompare(b.url));
  contractTests.sort((a, b) => a.url.localeCompare(b.url));

  const coveredAppRelSet = new Set(appModules.map(m => m.app_rel));
  const untouchedAppModules = allAppFiles
    .filter(rel => !coveredAppRelSet.has(rel))
    .map(rel => `frontend/workbench/app/${rel}`);

  const totalAppFns = appModules.reduce((s, m) => s + m.total_functions, 0);
  const execAppFns = appModules.reduce((s, m) => s + m.executed_functions_count, 0);
  const unexecAppFns = appModules.reduce((s, m) => s + m.unexecuted_functions_count, 0);
  const totalAppRanges = appModules.reduce((s, m) => s + m.total_ranges, 0);
  const zeroAppRanges = appModules.reduce((s, m) => s + m.zero_hit_ranges, 0);

  const report = {
    meta: {
      v8_batch_id: v8BatchId,
      generated_at: new Date().toISOString(),
      node_version: process.version,
      v8_dump_dir: expectedDirName,
      v8_dump_files_count: jsonFiles.length,
      contracts_run: runMeta.runs.length,
      contracts_passed: runMeta.runs.filter(r => r.returncode === 0).length,
      contracts_failed: runMeta.runs.filter(r => r.returncode !== 0).length,
      truncation_cap_removed: true,
      vendor_excluded_from_app_denominator: true,
    },
    summary: {
      total_frontend_app_files_on_disk: allAppFiles.length,
      covered_app_modules: appModules.length,
      untouched_app_modules_count: untouchedAppModules.length,
      app_module_cov_pct: allAppFiles.length
        ? Number(((appModules.length / allAppFiles.length) * 100).toFixed(2))
        : 0,
      vendor_bundles_excluded_count: vendorModules.length,
      vendor_bundles_excluded: vendorModules.map(v => v.url),
      other_non_app_modules_count: otherFrontendModules.length,
      app_total_functions: totalAppFns,
      app_executed_functions: execAppFns,
      app_unexecuted_functions: unexecAppFns,
      app_function_cov_pct: totalAppFns ? Number(((execAppFns / totalAppFns) * 100).toFixed(2)) : 0,
      app_total_ranges: totalAppRanges,
      app_zero_hit_ranges: zeroAppRanges,
      app_range_cov_pct: totalAppRanges
        ? Number((((totalAppRanges - zeroAppRanges) / totalAppRanges) * 100).toFixed(2))
        : 0,
      contract_test_scripts_seen: contractTests.length,
    },
    contract_runs: runMeta.runs,
    app_modules: appModules,
    untouched_app_modules: untouchedAppModules,
    vendor_modules_excluded: vendorModules,
    other_non_app_modules: otherFrontendModules,
    contract_test_scripts: contractTests,
    build_scripts: buildScripts,
  };

  const tmpOutPath = `${outPath}.${process.pid}.tmp`;
  fs.writeFileSync(tmpOutPath, JSON.stringify(report, null, 2), 'utf8');
  const officialCovPath = path.join(OUT_DIR, 'v5_v8_cov.json');
  if (resolveWithExistingAncestor(outPath) === resolveWithExistingAncestor(officialCovPath)) {
    const pythonBin = (process.env.APS_V5_PYTHON_BIN || '').trim() || path.join(REPO_ROOT, '.venv', 'bin', 'python');
    const lockPath = path.join(OUT_DIR, '.v5_v8_publish.lock');
    const officialMetaPath = path.join(OUT_DIR, 'v8_run_meta_v5.json');
    const pyCas = [
      'import fcntl, json, os, sys',
      'lock_p, meta_p, expected_bid, dump_dir, tmp_p, out_p = sys.argv[1:7]',
      'with open(lock_p, "a+", encoding="utf-8") as lf:',
      '    fcntl.flock(lf.fileno(), fcntl.LOCK_EX)',
      '    try:',
      '        if not os.path.isfile(meta_p):',
      '            raise SystemExit(f"CAS publish aborted: missing {meta_p}")',
      '        with open(meta_p, encoding="utf-8") as mf:',
      '            cur_meta = json.load(mf)',
      '        cur_bid = cur_meta.get("v8_batch_id") if isinstance(cur_meta, dict) else None',
      '        if cur_bid != expected_bid:',
      '            raise SystemExit(f"CAS publish aborted: official v8_batch_id changed ({expected_bid!r} -> {cur_bid!r})")',
      '        if not os.path.isdir(dump_dir):',
      '            raise SystemExit(f"CAS publish aborted: v8_dump_dir missing ({dump_dir})")',
      '        os.replace(tmp_p, out_p)',
      '    finally:',
      '        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)',
    ].join('\n');
    const res = spawnSync(
      pythonBin,
      ['-B', '-c', pyCas, lockPath, officialMetaPath, v8BatchId, v8Dir, tmpOutPath, outPath],
      {
        encoding: 'utf8',
        env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' },
      }
    );
    if (res.error || res.status !== 0) {
      if (fs.existsSync(tmpOutPath)) fs.unlinkSync(tmpOutPath);
      const detail = res.error ? res.error.message : (res.stderr || res.stdout || `exit ${res.status}`).trim();
      throw new Error(`Failed locked CAS publish to ${outPath}: ${detail}`);
    }
  } else {
    fs.renameSync(tmpOutPath, outPath);
  }
  console.log(
    `Wrote ${outPath}: ${jsonFiles.length} V8 dumps | ` +
      `App modules: ${appModules.length}/${allAppFiles.length} (${report.summary.app_module_cov_pct}%), ` +
      `untouched=${untouchedAppModules.length}, excluded_vendor=${vendorModules.length} (${vendorModules.map(v => v.url).join(', ')}) | ` +
      `App fns: ${execAppFns}/${totalAppFns} (${report.summary.app_function_cov_pct}%), ` +
      `App ranges: ${totalAppRanges - zeroAppRanges}/${totalAppRanges} (${report.summary.app_range_cov_pct}%)`
  );
}

main();
