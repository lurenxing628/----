#!/usr/bin/env node
'use strict';

/*
 * V5 Module 3 Part A: Noise-Free Frontend Symbol Graph + Frozen Dict Dead Keys
 * + Redundant DTO Revalidation + Endpoint Call & Field Access Map (for Part B).
 *
 * 100% read-only on repo; writes ONLY /tmp/aps_full_ast_audit/v5_frontend_v5.json.
 */

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');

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

function loadTypescript(repoRoot) {
  const candidates = [];
  if (process.env.APS_V5_TS_PATH) candidates.push(process.env.APS_V5_TS_PATH);
  const nodeReal = fs.realpathSync(process.execPath);
  const nodePrefix = path.dirname(path.dirname(nodeReal));
  candidates.push(
    path.join(nodePrefix, 'lib', 'node_modules', '@sourcegraph', 'scip-python', 'node_modules', 'typescript'),
    path.join(nodePrefix, 'lib', 'node_modules', 'typescript'),
    path.join(repoRoot, 'node_modules', 'typescript'),
    'typescript'
  );
  for (const cand of candidates) {
    try {
      return require(cand);
    } catch (_) {
      // try next candidate
    }
  }
  throw new Error('Cannot resolve typescript module; set APS_V5_TS_PATH');
}

function ensureExternalOutDir(outDir, repoRoot) {
  const absOut = path.resolve(outDir);
  const realRepo = fs.realpathSync(repoRoot);
  let probe = absOut;
  const tail = [];
  while (!fs.existsSync(probe)) {
    const parent = path.dirname(probe);
    if (parent === probe) break;
    tail.unshift(path.basename(probe));
    probe = parent;
  }
  const realBase = fs.existsSync(probe) ? fs.realpathSync(probe) : path.resolve(probe);
  const realOut = tail.length > 0 ? path.join(realBase, ...tail) : realBase;
  const normRepo = process.platform === 'win32' ? realRepo.toLowerCase() : realRepo;
  const normOut = process.platform === 'win32' ? realOut.toLowerCase() : realOut;
  if (normOut === normRepo || normOut.startsWith(normRepo + path.sep)) {
    throw new Error(`APS_V5_AUDIT_OUT_DIR must be outside REPO_ROOT (${repoRoot}), got: ${absOut}`);
  }
  return absOut;
}

const REPO_ROOT = discoverRepoRoot();
const OUT_DIR = ensureExternalOutDir(process.env.APS_V5_AUDIT_OUT_DIR || '/tmp/aps_full_ast_audit', REPO_ROOT);
fs.mkdirSync(OUT_DIR, { recursive: true });
const ts = loadTypescript(REPO_ROOT);
const PYTHON_BIN = process.env.APS_V5_PYTHON_BIN || path.join(REPO_ROOT, '.venv/bin/python');
const APP_DIR = path.join(REPO_ROOT, 'frontend/workbench/app');
const TESTS_DIR = path.join(REPO_ROOT, 'tests');
const OUT_FILE = path.join(OUT_DIR, 'v5_frontend_v5.json');
const CHANGED_FILE_V5 = path.join(OUT_DIR, 'w1_w4_changed_files_v5.txt');
const CHANGED_FILE_V4 = path.join(OUT_DIR, 'w1_w4_changed_files_v4.txt');
const CHANGED_FILE_V3 = path.join(OUT_DIR, 'w1_w4_changed_files.txt');

const { bundleProduction, normalizeRelPath } = require(path.join(REPO_ROOT, 'scripts/workbench/compile.cjs'));

const ENTRY_APP_RELS = new Set(['theme.js', 'shell/main.jsx']);

const changedPath = fs.existsSync(CHANGED_FILE_V5)
  ? CHANGED_FILE_V5
  : (fs.existsSync(CHANGED_FILE_V4) ? CHANGED_FILE_V4 : CHANGED_FILE_V3);
const changedSet = fs.existsSync(changedPath)
  ? new Set(
      fs.readFileSync(changedPath, 'utf8')
        .split(/\r?\n/)
        .map(s => s.trim().replace(/\\/g, '/'))
        .filter(Boolean)
    )
  : new Set();

function walkFiles(dir, exts) {
  const results = [];
  if (!fs.existsSync(dir)) return results;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (entry.name === '__pycache__' || entry.name === 'node_modules' || entry.name === '.git') continue;
      results.push(...walkFiles(full, exts));
    } else if (entry.isFile() && exts.some(e => entry.name.endsWith(e))) {
      results.push(full);
    }
  }
  return results.sort();
}

function getLine(sf, pos) {
  return sf.getLineAndCharacterOfPosition(pos).line + 1;
}

function toRepoRel(appRel) {
  return 'frontend/workbench/app/' + appRel;
}

function toAppRel(absPath) {
  return path.relative(APP_DIR, absPath).split(path.sep).join('/');
}

function bucketOf(repoRel) {
  return changedSet.has(repoRel) ? 'A' : 'B';
}

function tryNormalizeAppRel(raw, allAppRelSet) {
  if (typeof raw !== 'string') return null;
  let cleaned = raw.trim().replace(/\\/g, '/');
  if (!cleaned || !/\.jsx?$/.test(cleaned)) return null;
  try {
    const norm = normalizeRelPath(cleaned);
    if (allAppRelSet.has(norm)) return norm;
  } catch (_) {
    const idx = cleaned.indexOf('frontend/workbench/app/');
    if (idx >= 0) {
      const sub = cleaned.slice(idx + 'frontend/workbench/app/'.length);
      if (allAppRelSet.has(sub)) return sub;
    }
  }
  return null;
}

function resolveRelativeAppRel(fromAppRel, spec, allAppRelSet) {
  if (!spec || (!spec.startsWith('./') && !spec.startsWith('../'))) return null;
  const fromDir = path.posix.dirname(fromAppRel);
  const raw = path.posix.normalize(path.posix.join(fromDir, spec));
  const candidates = [raw, raw + '.js', raw + '.jsx', raw + '/index.js', raw + '/index.jsx'];
  for (const c of candidates) {
    if (allAppRelSet.has(c)) return c;
  }
  return null;
}

function hasModifier(node, kind) {
  return Boolean(node.modifiers && node.modifiers.some(m => m.kind === kind));
}

function unwrapParens(expr) {
  let e = expr;
  while (e && ts.isParenthesizedExpression(e)) e = e.expression;
  return e;
}

function isObjectFreezeCall(expr) {
  const e = unwrapParens(expr);
  return Boolean(
    e &&
    ts.isCallExpression(e) &&
    ts.isPropertyAccessExpression(e.expression) &&
    ts.isIdentifier(e.expression.expression) &&
    e.expression.expression.text === 'Object' &&
    e.expression.name.text === 'freeze' &&
    e.arguments.length >= 1
  );
}

function unwrapFreeze(expr) {
  let e = unwrapParens(expr);
  while (isObjectFreezeCall(e)) {
    e = unwrapParens(e.arguments[0]);
  }
  return e;
}

function getPropertyNameText(nameNode) {
  if (!nameNode) return null;
  if (ts.isIdentifier(nameNode)) return nameNode.text;
  if (ts.isStringLiteral(nameNode) || ts.isNumericLiteral(nameNode) || ts.isNoSubstitutionTemplateLiteral(nameNode)) {
    return nameNode.text;
  }
  return null;
}

function getStringLiteralValue(node) {
  if (!node) return null;
  const e = unwrapParens(node);
  if (ts.isStringLiteral(e) || ts.isNoSubstitutionTemplateLiteral(e)) return e.text;
  return null;
}

function isInsideNode(node, ancestor) {
  if (!ancestor) return false;
  let cur = node;
  while (cur) {
    if (cur === ancestor) return true;
    cur = cur.parent;
  }
  return false;
}

function getIdentifierSymbol(checker, node) {
  if (!node) return null;
  if (node.parent && ts.isShorthandPropertyAssignment(node.parent) && node.parent.name === node) {
    const valSym = checker.getShorthandAssignmentValueSymbol(node.parent);
    if (valSym) return valSym;
  }
  return checker.getSymbolAtLocation(node) || null;
}

function resolveAliasSymbol(checker, sym) {
  if (!sym) return null;
  try {
    if (sym.flags & ts.SymbolFlags.Alias) {
      return checker.getAliasedSymbol(sym);
    }
  } catch (_) {
    // ignore unresolved alias
  }
  return sym;
}

function isDeclarationNameNode(node) {
  const p = node.parent;
  if (!p) return false;
  if ((ts.isFunctionDeclaration(p) || ts.isFunctionExpression(p) || ts.isClassDeclaration(p) || ts.isClassExpression(p) || ts.isVariableDeclaration(p) || ts.isParameter(p) || ts.isBindingElement(p)) && p.name === node) {
    return true;
  }
  if (ts.isImportClause(p) && p.name === node) return true;
  if (ts.isImportSpecifier(p) && (p.name === node || p.propertyName === node)) return true;
  if (ts.isNamespaceImport(p) && p.name === node) return true;
  if (ts.isPropertyAssignment(p) && p.name === node) return true;
  if (ts.isMethodDeclaration(p) && p.name === node) return true;
  if (ts.isGetAccessorDeclaration(p) && p.name === node) return true;
  if (ts.isSetAccessorDeclaration(p) && p.name === node) return true;
  if (ts.isPropertyAccessExpression(p) && p.name === node) return true;
  if (ts.isJsxAttribute(p) && p.name === node) return true;
  if (ts.isLabeledStatement(p) && p.label === node) return true;
  if ((ts.isBreakStatement(p) || ts.isContinueStatement(p)) && p.label === node) return true;
  return false;
}

function isExportSyntaxNode(node) {
  const p = node.parent;
  if (!p) return false;
  if (ts.isExportSpecifier(p)) return true;
  if (ts.isExportAssignment(p) && p.expression === node) return true;
  return false;
}

// =============================================================================
// PART 1: Production Bundle Inputs + All App Files
// =============================================================================
function collectModuleInventory() {
  const allAbsFiles = walkFiles(APP_DIR, ['.js', '.jsx']);
  const allAppRels = allAbsFiles.map(toAppRel);
  const allAppRelSet = new Set(allAppRels);

  const prodBundle = bundleProduction();
  const prodAppRels = prodBundle.inputs.filter(r => allAppRelSet.has(r)).sort();
  const prodAppRelSet = new Set(prodAppRels);
  const unreachableAppRels = allAppRels.filter(r => !prodAppRelSet.has(r));

  return { allAppRels, allAppRelSet, prodAppRels, prodAppRelSet, unreachableAppRels };
}

// =============================================================================
// PART 2: Production TypeScript Program & Symbol-Level Export Graph
// =============================================================================
function analyzeProductionProgram(prodAppRels, allAppRelSet, appDir = APP_DIR) {
  const prodAbsFiles = prodAppRels.map(r => path.join(appDir, r));
  const program = ts.createProgram(prodAbsFiles, {
    allowJs: true,
    checkJs: false,
    jsx: ts.JsxEmit.Preserve,
    moduleResolution: ts.ModuleResolutionKind.Node10,
    target: ts.ScriptTarget.ES2022,
    module: ts.ModuleKind.ESNext,
    noEmit: true,
  });
  const checker = program.getTypeChecker();

  const modules = new Map();
  const localDeclBySym = new Map();

  function extractObjectMembers(sf, expr, seenSyms = new Set()) {
    const uRaw = unwrapParens(expr);
    const isFrozen = isObjectFreezeCall(uRaw);
    const u = unwrapFreeze(uRaw);
    if (!u) return { objNode: null, wrapperDeclNode: null, wrapperSym: null, isFrozen: false, members: new Map() };

    if (ts.isObjectLiteralExpression(u)) {
      const members = new Map();
      for (const prop of u.properties) {
        if (ts.isShorthandPropertyAssignment(prop)) {
          const name = prop.name.text;
          const valSym = checker.getShorthandAssignmentValueSymbol(prop) || null;
          members.set(name, {
            line: getLine(sf, prop.getStart(sf)),
            propNode: prop,
            initNode: prop.name,
            valueSym: valSym,
            valueLocalName: name,
          });
        } else if (ts.isPropertyAssignment(prop)) {
          const name = getPropertyNameText(prop.name);
          if (!name) continue;
          const init = unwrapParens(prop.initializer);
          const valSym = ts.isIdentifier(init) ? getIdentifierSymbol(checker, init) : null;
          members.set(name, {
            line: getLine(sf, prop.getStart(sf)),
            propNode: prop,
            initNode: init,
            valueSym: valSym,
            valueLocalName: ts.isIdentifier(init) ? init.text : null,
          });
        } else if (ts.isMethodDeclaration(prop)) {
          const name = getPropertyNameText(prop.name);
          if (!name) continue;
          members.set(name, {
            line: getLine(sf, prop.getStart(sf)),
            propNode: prop,
            initNode: prop,
            valueSym: null,
            valueLocalName: null,
          });
        }
      }
      return { objNode: u, wrapperDeclNode: null, wrapperSym: null, isFrozen, members };
    }

    if (
      ts.isCallExpression(u) &&
      ts.isPropertyAccessExpression(u.expression) &&
      ts.isIdentifier(u.expression.expression) &&
      u.expression.expression.text === 'Object' &&
      u.expression.name.text === 'assign' &&
      u.arguments.length >= 2
    ) {
      const merged = new Map();
      let firstObjNode = null;
      for (const arg of u.arguments) {
        const sub = extractObjectMembers(sf, arg, seenSyms);
        if (!firstObjNode && sub.objNode) firstObjNode = sub.objNode;
        for (const [k, v] of sub.members.entries()) merged.set(k, v);
      }
      return { objNode: firstObjNode || u, wrapperDeclNode: null, wrapperSym: null, isFrozen, members: merged };
    }

    if (ts.isIdentifier(u)) {
      const sym = getIdentifierSymbol(checker, u);
      if (sym && !seenSyms.has(sym)) {
        seenSyms.add(sym);
        const decl = sym.valueDeclaration || (sym.declarations && sym.declarations[0]);
        if (decl && decl.getSourceFile() === sf) {
          if (ts.isVariableDeclaration(decl) && decl.initializer) {
            const inner = extractObjectMembers(sf, decl.initializer, seenSyms);
            return {
              objNode: inner.objNode,
              wrapperDeclNode: decl,
              wrapperSym: sym,
              isFrozen: inner.isFrozen,
              members: inner.members,
            };
          }
          return { objNode: null, wrapperDeclNode: decl, wrapperSym: sym, isFrozen: false, members: new Map() };
        }
      }
    }

    return { objNode: null, wrapperDeclNode: null, wrapperSym: null, isFrozen: false, members: new Map() };
  }

  // Pass 1: Collect every production module's exports, default export object members, and local declarations
  for (const appRel of prodAppRels) {
    const absPath = path.join(appDir, appRel);
    const sf = program.getSourceFile(absPath);
    if (!sf) continue;

    const mod = {
      appRel,
      repoRel: toRepoRel(appRel),
      sf,
      namedExports: new Map(),
      starReexports: [],
      hasDefaultExport: false,
      defaultLine: null,
      defaultSym: null,
      defaultDeclNode: null,
      defaultObjectNode: null,
      defaultObjectWrapperDecl: null,
      defaultIsFrozenDict: false,
      defaultObjectMembers: new Map(),
      prodEvalConsumers: new Set(),
      importsFrom: new Set(), // repoRels this module imports from
      prodNamedConsumers: new Map(),
      prodDefaultDirectConsumers: [], // ALL default consumers (including default_member)
      prodGenuineDefaultImportConsumers: [], // ONLY consumers via `import X from ...` (NOT `import { X }`)
      prodDefaultMemberConsumers: new Map(), // propName -> [{ file, line, kind }]
      prodDefaultOpaqueEscape: false,
      prodDefaultOpaqueSites: [],
      prodNamespaceOpaqueEscape: false,
      prodNamespaceOpaqueSites: [],
      internalRefsBySym: new Map(),
      unusedImports: [],
    };
    modules.set(appRel, mod);

    function registerNamedExport(exportedName, info) {
      mod.namedExports.set(exportedName, {
        exportedName,
        line: info.line,
        localName: info.localName || null,
        localSym: info.localSym || null,
        declNode: info.declNode || null,
        reexport: info.reexport || null,
        isDefaultAlias: false,
        isDefaultAliasObject: false,
        isStarNamespace: Boolean(info.isStarNamespace),
      });
    }

    for (const stmt of sf.statements) {
      if (ts.isFunctionDeclaration(stmt) && hasModifier(stmt, ts.SyntaxKind.ExportKeyword)) {
        const isDef = hasModifier(stmt, ts.SyntaxKind.DefaultKeyword);
        const sym = stmt.name ? getIdentifierSymbol(checker, stmt.name) : null;
        const line = getLine(sf, stmt.getStart(sf));
        if (isDef) {
          mod.hasDefaultExport = true;
          mod.defaultLine = line;
          mod.defaultSym = sym;
          mod.defaultDeclNode = stmt;
        } else if (stmt.name) {
          registerNamedExport(stmt.name.text, { line, localName: stmt.name.text, localSym: sym, declNode: stmt });
        }
      } else if (ts.isClassDeclaration(stmt) && hasModifier(stmt, ts.SyntaxKind.ExportKeyword)) {
        const isDef = hasModifier(stmt, ts.SyntaxKind.DefaultKeyword);
        const sym = stmt.name ? getIdentifierSymbol(checker, stmt.name) : null;
        const line = getLine(sf, stmt.getStart(sf));
        if (isDef) {
          mod.hasDefaultExport = true;
          mod.defaultLine = line;
          mod.defaultSym = sym;
          mod.defaultDeclNode = stmt;
        } else if (stmt.name) {
          registerNamedExport(stmt.name.text, { line, localName: stmt.name.text, localSym: sym, declNode: stmt });
        }
      } else if (ts.isVariableStatement(stmt) && hasModifier(stmt, ts.SyntaxKind.ExportKeyword)) {
        for (const decl of stmt.declarationList.declarations) {
          const collectBinding = (nameNode) => {
            if (ts.isIdentifier(nameNode)) {
              const sym = getIdentifierSymbol(checker, nameNode);
              registerNamedExport(nameNode.text, {
                line: getLine(sf, nameNode.getStart(sf)),
                localName: nameNode.text,
                localSym: sym,
                declNode: decl,
              });
            } else if (ts.isObjectBindingPattern(nameNode) || ts.isArrayBindingPattern(nameNode)) {
              for (const el of nameNode.elements) {
                if (ts.isBindingElement(el)) collectBinding(el.name);
              }
            }
          };
          collectBinding(decl.name);
        }
      } else if (ts.isExportDeclaration(stmt)) {
        const tgtAppRel = stmt.moduleSpecifier && ts.isStringLiteral(stmt.moduleSpecifier)
          ? resolveRelativeAppRel(appRel, stmt.moduleSpecifier.text, allAppRelSet)
          : null;
        if (stmt.exportClause && ts.isNamedExports(stmt.exportClause)) {
          for (const el of stmt.exportClause.elements) {
            const exportedName = el.name.text;
            const origName = el.propertyName ? el.propertyName.text : el.name.text;
            const line = getLine(sf, el.getStart(sf));
            if (tgtAppRel) {
              if (exportedName === 'default') {
                mod.hasDefaultExport = true;
                mod.defaultLine = line;
              } else {
                registerNamedExport(exportedName, {
                  line,
                  localName: null,
                  localSym: null,
                  declNode: el,
                  reexport: { targetAppRel: tgtAppRel, origName },
                });
              }
            } else {
              let localSym = null;
              try {
                if (typeof checker.getExportSpecifierLocalTargetSymbol === 'function') {
                  localSym = checker.getExportSpecifierLocalTargetSymbol(el) || null;
                }
              } catch (_) {}
              if (!localSym) {
                localSym = getIdentifierSymbol(checker, el.propertyName || el.name);
              }
              const localDecl = localSym && (localSym.valueDeclaration || (localSym.declarations && localSym.declarations[0]));
              const declLine = localDecl && localDecl.getSourceFile() === sf
                ? getLine(sf, localDecl.getStart(sf))
                : line;
              if (exportedName === 'default') {
                mod.hasDefaultExport = true;
                mod.defaultLine = declLine;
                mod.defaultSym = localSym;
                mod.defaultDeclNode = localDecl || el;
              } else {
                registerNamedExport(exportedName, {
                  line: declLine,
                  localName: origName,
                  localSym,
                  declNode: localDecl || el,
                });
              }
            }
          }
        } else if (stmt.exportClause && ts.isNamespaceExport(stmt.exportClause) && tgtAppRel) {
          registerNamedExport(stmt.exportClause.name.text, {
            line: getLine(sf, stmt.exportClause.getStart(sf)),
            reexport: { targetAppRel: tgtAppRel, origName: '*' },
            isStarNamespace: true,
          });
        } else if (!stmt.exportClause && tgtAppRel) {
          mod.starReexports.push(tgtAppRel);
        }
      } else if (ts.isExportAssignment(stmt) && !stmt.isExportEquals) {
        mod.hasDefaultExport = true;
        mod.defaultLine = getLine(sf, stmt.getStart(sf));
        const info = extractObjectMembers(sf, stmt.expression);
        mod.defaultObjectNode = info.objNode;
        mod.defaultObjectWrapperDecl = info.wrapperDeclNode;
        mod.defaultSym = info.wrapperSym;
        mod.defaultDeclNode = info.wrapperDeclNode || stmt;
        mod.defaultIsFrozenDict = Boolean(info.isFrozen && info.members.size > 0);
        mod.defaultObjectMembers = info.members;
      }
    }

    if (mod.defaultSym) {
      for (const stmt of sf.statements) {
        if (
          ts.isExpressionStatement(stmt) &&
          ts.isBinaryExpression(stmt.expression) &&
          stmt.expression.operatorToken.kind === ts.SyntaxKind.EqualsToken &&
          ts.isPropertyAccessExpression(stmt.expression.left) &&
          ts.isIdentifier(stmt.expression.left.expression)
        ) {
          const lhsSym = getIdentifierSymbol(checker, stmt.expression.left.expression);
          if (lhsSym === mod.defaultSym) {
            const propName = stmt.expression.left.name.text;
            const rhs = unwrapParens(stmt.expression.right);
            const valSym = ts.isIdentifier(rhs) ? getIdentifierSymbol(checker, rhs) : null;
            if (!mod.defaultObjectMembers.has(propName)) {
              mod.defaultObjectMembers.set(propName, {
                line: getLine(sf, stmt.getStart(sf)),
                propNode: stmt,
                initNode: rhs,
                valueSym: valSym,
                valueLocalName: ts.isIdentifier(rhs) ? rhs.text : null,
              });
            }
          }
        }
      }
    }

    if (mod.defaultSym) {
      for (const expInfo of mod.namedExports.values()) {
        if (expInfo.localSym && expInfo.localSym === mod.defaultSym) {
          expInfo.isDefaultAlias = true;
          if (mod.defaultObjectMembers.size > 0) {
            expInfo.isDefaultAliasObject = true;
          }
        }
      }
    }

    for (const expInfo of mod.namedExports.values()) {
      if (expInfo.localSym && expInfo.declNode && !localDeclBySym.has(expInfo.localSym)) {
        localDeclBySym.set(expInfo.localSym, {
          appRel,
          localName: expInfo.localName,
          declNode: expInfo.declNode,
          declLine: expInfo.line,
        });
      }
    }
  }

  function moduleExportsName(appRel, exportName, visited) {
    if (visited.has(appRel)) return false;
    visited.add(appRel);
    const mod = modules.get(appRel);
    if (!mod) return false;
    if (mod.namedExports.has(exportName)) return true;
    for (const starTarget of mod.starReexports) {
      if (moduleExportsName(starTarget, exportName, visited)) return true;
    }
    return false;
  }

  function creditNamedExport(targetAppRel, exportName, site, visited = new Set()) {
    const key = targetAppRel + '::' + exportName;
    if (visited.has(key)) return;
    visited.add(key);

    const mod = modules.get(targetAppRel);
    if (!mod) return;

    if (exportName === 'default') {
      mod.prodDefaultDirectConsumers.push(site);
      mod.prodGenuineDefaultImportConsumers.push(site);
      return;
    }

    if (mod.namedExports.has(exportName)) {
      if (!mod.prodNamedConsumers.has(exportName)) mod.prodNamedConsumers.set(exportName, []);
      mod.prodNamedConsumers.get(exportName).push(site);
      const expInfo = mod.namedExports.get(exportName);
      if (expInfo.reexport) {
        if (expInfo.reexport.origName === '*') {
          const tgt = modules.get(expInfo.reexport.targetAppRel);
          if (tgt) {
            tgt.prodNamespaceOpaqueEscape = true;
            tgt.prodNamespaceOpaqueSites.push(site);
          }
        } else {
          creditNamedExport(expInfo.reexport.targetAppRel, expInfo.reexport.origName, site, visited);
        }
      }
      return;
    }

    for (const starTarget of mod.starReexports) {
      if (moduleExportsName(starTarget, exportName, new Set())) {
        creditNamedExport(starTarget, exportName, site, visited);
      }
    }
  }

  function creditDefaultMember(targetAppRel, propName, site, viaGenuineDefaultImport = true) {
    const mod = modules.get(targetAppRel);
    if (!mod) return;
    if (!mod.prodDefaultMemberConsumers.has(propName)) mod.prodDefaultMemberConsumers.set(propName, []);
    mod.prodDefaultMemberConsumers.get(propName).push(site);
    mod.prodDefaultDirectConsumers.push({ ...site, kind: 'default_member:' + propName });
    if (viaGenuineDefaultImport) {
      mod.prodGenuineDefaultImportConsumers.push({ ...site, kind: 'default_member:' + propName });
    }
  }

  // Pass 2: Analyze imports, member accesses, opaque escapes, internal usages
  for (const mod of modules.values()) {
    const { appRel, repoRel, sf } = mod;

    const importBindings = new Map();
    const aliasToBinding = new Map();

    for (const stmt of sf.statements) {
      if (ts.isImportDeclaration(stmt) && ts.isStringLiteral(stmt.moduleSpecifier)) {
        const tgtAppRel = resolveRelativeAppRel(appRel, stmt.moduleSpecifier.text, allAppRelSet);
        if (!tgtAppRel) continue;
        const tgtMod = modules.get(tgtAppRel);
        if (tgtMod) {
          tgtMod.prodEvalConsumers.add(repoRel);
          mod.importsFrom.add(tgtMod.repoRel);
        }

        const clause = stmt.importClause;
        if (!clause) continue;

        if (clause.name) {
          const sym = getIdentifierSymbol(checker, clause.name);
          if (sym) {
            importBindings.set(sym, {
              kind: 'default',
              targetAppRel: tgtAppRel,
              origName: 'default',
              localName: clause.name.text,
              importLine: getLine(sf, clause.name.getStart(sf)),
              refCount: 0,
            });
          }
        }
        if (clause.namedBindings) {
          if (ts.isNamespaceImport(clause.namedBindings)) {
            const sym = getIdentifierSymbol(checker, clause.namedBindings.name);
            if (sym) {
              importBindings.set(sym, {
                kind: 'namespace',
                targetAppRel: tgtAppRel,
                origName: '*',
                localName: clause.namedBindings.name.text,
                importLine: getLine(sf, clause.namedBindings.name.getStart(sf)),
                refCount: 0,
              });
            }
          } else if (ts.isNamedImports(clause.namedBindings)) {
            for (const el of clause.namedBindings.elements) {
              const origName = el.propertyName ? el.propertyName.text : el.name.text;
              const sym = getIdentifierSymbol(checker, el.name);
              if (sym) {
                importBindings.set(sym, {
                  kind: 'named',
                  targetAppRel: tgtAppRel,
                  origName,
                  localName: el.name.text,
                  importLine: getLine(sf, el.getStart(sf)),
                  refCount: 0,
                });
              }
            }
          }
        }
      } else if (ts.isExportDeclaration(stmt) && stmt.moduleSpecifier && ts.isStringLiteral(stmt.moduleSpecifier)) {
        const tgtAppRel = resolveRelativeAppRel(appRel, stmt.moduleSpecifier.text, allAppRelSet);
        if (tgtAppRel && modules.has(tgtAppRel)) {
          modules.get(tgtAppRel).prodEvalConsumers.add(repoRel);
          mod.importsFrom.add(modules.get(tgtAppRel).repoRel);
        }
      }
    }

    function collectAliases(node) {
      if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && node.initializer) {
        const init = unwrapParens(node.initializer);
        if (ts.isIdentifier(init)) {
          const initSym = getIdentifierSymbol(checker, init);
          const root = importBindings.get(initSym) || aliasToBinding.get(initSym);
          if (root && (root.kind === 'default' || root.kind === 'namespace')) {
            const aliasSym = getIdentifierSymbol(checker, node.name);
            if (aliasSym) aliasToBinding.set(aliasSym, root);
          }
        }
      }
      ts.forEachChild(node, collectAliases);
    }
    collectAliases(sf);

    const localExportedSyms = new Map();
    for (const expInfo of mod.namedExports.values()) {
      if (expInfo.localSym && !expInfo.reexport) {
        localExportedSyms.set(expInfo.localSym, expInfo.declNode);
      }
    }
    if (mod.defaultSym) {
      localExportedSyms.set(mod.defaultSym, mod.defaultDeclNode);
    }

    let sfHasJsx = false;
    function visitNode(node) {
      if (ts.isImportDeclaration(node)) return;
      if (ts.isJsxElement(node) || ts.isJsxSelfClosingElement(node) || ts.isJsxFragment(node)) {
        sfHasJsx = true;
      }

      if (ts.isIdentifier(node)) {
        if (!isDeclarationNameNode(node)) {
          const sym = getIdentifierSymbol(checker, node);
          const binding = sym ? (importBindings.get(sym) || aliasToBinding.get(sym)) : null;
          if (binding) {
            const isAliasInit = node.parent && ts.isVariableDeclaration(node.parent) && node.parent.initializer === node && aliasToBinding.has(getIdentifierSymbol(checker, node.parent.name));
            const line = getLine(sf, node.getStart(sf));
            const site = { file: repoRel, line };

            if (!isAliasInit) {
              binding.refCount += 1;
              const p = node.parent;

              if (binding.kind === 'named') {
                if (ts.isExportSpecifier(p)) {
                  const expName = p.name.text;
                  const myExp = mod.namedExports.get(expName);
                  if (myExp && !myExp.reexport) {
                    myExp.reexport = { targetAppRel: binding.targetAppRel, origName: binding.origName };
                  }
                } else {
                  creditNamedExport(binding.targetAppRel, binding.origName, { ...site, kind: 'named_import' });
                  const tgtMod = modules.get(binding.targetAppRel);
                  const tgtExp = tgtMod && tgtMod.namedExports.get(binding.origName);
                  if (tgtExp && tgtExp.isDefaultAliasObject) {
                    if (ts.isPropertyAccessExpression(p) && p.expression === node) {
                      creditDefaultMember(binding.targetAppRel, p.name.text, { ...site, kind: 'named_wrapper_member' }, false);
                    } else if (ts.isElementAccessExpression(p) && p.expression === node) {
                      const lit = getStringLiteralValue(p.argumentExpression);
                      if (lit !== null) {
                        creditDefaultMember(binding.targetAppRel, lit, { ...site, kind: 'named_wrapper_index_lit' }, false);
                      } else if (tgtMod) {
                        tgtMod.prodDefaultOpaqueEscape = true;
                        tgtMod.prodDefaultOpaqueSites.push(site);
                      }
                    } else if (ts.isVariableDeclaration(p) && p.initializer === node && ts.isObjectBindingPattern(p.name)) {
                      for (const el of p.name.elements) {
                        if (el.dotDotDotToken) {
                          tgtMod.prodDefaultOpaqueEscape = true;
                          tgtMod.prodDefaultOpaqueSites.push(site);
                        } else {
                          const prop = el.propertyName ? getPropertyNameText(el.propertyName) : (ts.isIdentifier(el.name) ? el.name.text : null);
                          if (prop) creditDefaultMember(binding.targetAppRel, prop, { ...site, kind: 'named_wrapper_destruct' }, false);
                        }
                      }
                    } else if (tgtMod) {
                      tgtMod.prodDefaultOpaqueEscape = true;
                      tgtMod.prodDefaultOpaqueSites.push(site);
                    }
                  }
                }
              } else if (binding.kind === 'default') {
                const tgtMod = modules.get(binding.targetAppRel);
                const isObjDefault = Boolean(tgtMod && tgtMod.defaultObjectMembers.size > 0);
                if (ts.isPropertyAccessExpression(p) && p.expression === node) {
                  creditDefaultMember(binding.targetAppRel, p.name.text, { ...site, kind: 'default_prop' }, true);
                } else if (ts.isElementAccessExpression(p) && p.expression === node) {
                  const lit = getStringLiteralValue(p.argumentExpression);
                  if (lit !== null) {
                    creditDefaultMember(binding.targetAppRel, lit, { ...site, kind: 'default_index_lit' }, true);
                  } else if (tgtMod) {
                    tgtMod.prodDefaultDirectConsumers.push({ ...site, kind: 'default_index_dyn' });
                    tgtMod.prodGenuineDefaultImportConsumers.push({ ...site, kind: 'default_index_dyn' });
                    if (isObjDefault) {
                      tgtMod.prodDefaultOpaqueEscape = true;
                      tgtMod.prodDefaultOpaqueSites.push(site);
                    }
                  }
                } else if (ts.isVariableDeclaration(p) && p.initializer === node && ts.isObjectBindingPattern(p.name)) {
                  let hasRest = false;
                  for (const el of p.name.elements) {
                    if (el.dotDotDotToken) {
                      hasRest = true;
                    } else {
                      const prop = el.propertyName ? getPropertyNameText(el.propertyName) : (ts.isIdentifier(el.name) ? el.name.text : null);
                      if (prop) creditDefaultMember(binding.targetAppRel, prop, { ...site, kind: 'default_destruct' }, true);
                    }
                  }
                  if (hasRest && tgtMod && isObjDefault) {
                    tgtMod.prodDefaultOpaqueEscape = true;
                    tgtMod.prodDefaultOpaqueSites.push(site);
                  }
                } else if (tgtMod) {
                  tgtMod.prodDefaultDirectConsumers.push({ ...site, kind: 'default_direct' });
                  tgtMod.prodGenuineDefaultImportConsumers.push({ ...site, kind: 'default_direct' });
                  if (isObjDefault && !(ts.isJsxOpeningElement(p) || ts.isJsxSelfClosingElement(p) || (ts.isCallExpression(p) && p.expression === node))) {
                    tgtMod.prodDefaultOpaqueEscape = true;
                    tgtMod.prodDefaultOpaqueSites.push(site);
                  }
                }
              } else if (binding.kind === 'namespace') {
                const tgtMod = modules.get(binding.targetAppRel);
                if (ts.isPropertyAccessExpression(p) && p.expression === node) {
                  creditNamedExport(binding.targetAppRel, p.name.text, { ...site, kind: 'namespace_prop' });
                } else if (ts.isElementAccessExpression(p) && p.expression === node) {
                  const lit = getStringLiteralValue(p.argumentExpression);
                  if (lit !== null) {
                    creditNamedExport(binding.targetAppRel, lit, { ...site, kind: 'namespace_index_lit' });
                  } else if (tgtMod) {
                    tgtMod.prodNamespaceOpaqueEscape = true;
                    tgtMod.prodNamespaceOpaqueSites.push(site);
                  }
                } else if (ts.isVariableDeclaration(p) && p.initializer === node && ts.isObjectBindingPattern(p.name)) {
                  for (const el of p.name.elements) {
                    if (el.dotDotDotToken && tgtMod) {
                      tgtMod.prodNamespaceOpaqueEscape = true;
                      tgtMod.prodNamespaceOpaqueSites.push(site);
                    } else {
                      const prop = el.propertyName ? getPropertyNameText(el.propertyName) : (ts.isIdentifier(el.name) ? el.name.text : null);
                      if (prop) creditNamedExport(binding.targetAppRel, prop, { ...site, kind: 'namespace_destruct' });
                    }
                  }
                } else if (tgtMod) {
                  tgtMod.prodNamespaceOpaqueEscape = true;
                  tgtMod.prodNamespaceOpaqueSites.push(site);
                }
              }
            }
          }
        }

        // Internal same-file runtime usage of locally declared exported symbols
        if (!isDeclarationNameNode(node) && !isExportSyntaxNode(node)) {
          const sym = getIdentifierSymbol(checker, node);
          if (sym && localExportedSyms.has(sym)) {
            const declNode = localExportedSyms.get(sym);
            const insideDefaultWrapperObj = mod.defaultObjectNode && isInsideNode(node, mod.defaultObjectNode);
            const insideOwnDecl = declNode && isInsideNode(node, declNode);
            if (!insideDefaultWrapperObj && !insideOwnDecl) {
              if (!mod.internalRefsBySym.has(sym)) mod.internalRefsBySym.set(sym, []);
              mod.internalRefsBySym.get(sym).push(getLine(sf, node.getStart(sf)));
            }
          }
        }
      }

      ts.forEachChild(node, visitNode);
    }
    visitNode(sf);

    if (sfHasJsx) {
      for (const b of importBindings.values()) {
        if (b.kind === 'default' && b.localName === 'React' && b.targetAppRel === 'shared/runtime/react.js') {
          b.refCount += 1;
          const tgtMod = modules.get(b.targetAppRel);
          if (tgtMod) {
            tgtMod.prodDefaultDirectConsumers.push({ file: repoRel, line: b.importLine, kind: 'jsx_implicit_react' });
            tgtMod.prodGenuineDefaultImportConsumers.push({ file: repoRel, line: b.importLine, kind: 'jsx_implicit_react' });
          }
        }
      }
    }

    for (const b of importBindings.values()) {
      if (b.refCount === 0) {
        mod.unusedImports.push({
          file: repoRel,
          line: b.importLine,
          localName: b.localName,
          origName: b.origName,
          from: toRepoRel(b.targetAppRel),
          kind: b.kind,
        });
      }
    }
  }

  return { program, checker, modules };
}

// =============================================================================
// PART 3: AST-Based Test Analyzer (.cjs files + embedded JS in .py test files!)
// =============================================================================
function collectCjsTestFiles() {
  return walkFiles(TESTS_DIR, ['.cjs']);
}

function extractEmbeddedJsFromPyTests() {
  // Uses Python's real `ast.parse` on tests/**/*.py to extract ONLY real JS code string literals
  // (never matching random comments or prose!).
  const pyScript = `
import ast, json, pathlib
root = pathlib.Path(${JSON.stringify(TESTS_DIR)})
repo = pathlib.Path(${JSON.stringify(REPO_ROOT)})
JS_MARKERS = (
    "getModule(", "__wbRuntime", "compile(", "frontend/workbench/app",
    "vm.runInContext", "vm.createContext", "vm.runInNewContext", "routeFetch(",
    "bundleProduction(", "scripts/workbench/compile.cjs",
    "h.module(", "h.mount(", "h.render(", "h.gantt("
)
out = []
py_files_with_js = set()
for p in sorted(root.rglob("*.py")):
    src = p.read_text(encoding="utf-8", errors="ignore")
    if not any(m in src for m in ("run_node", "run_current_js", "getModule", "__wbRuntime", "compile.cjs", "vm.runInContext", "vm.createContext", "frontend/workbench/app", "gantt_current_js")):
        continue
    try:
        tree = ast.parse(src)
    except SyntaxError:
        continue
    rel = p.relative_to(repo).as_posix()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) >= 30:
            v = node.value
            if any(m in v for m in JS_MARKERS):
                out.append({"pyRel": rel, "startLine": getattr(node, "lineno", 1), "code": v})
                py_files_with_js.add(rel)
print(json.dumps({"blocks": out, "pyFiles": sorted(py_files_with_js)}))
`;
  const raw = execFileSync(PYTHON_BIN, ['-c', pyScript], {
    env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' },
    maxBuffer: 32 * 1024 * 1024,
    encoding: 'utf8',
  });
  return JSON.parse(raw);
}

const NON_LOADER_CALLEES = new Set([
  'setStub', 'setStubs', 'source', 'read', 'before', 'readFileSync', 'join', 'resolve',
  'endsWith', 'startsWith', 'includes', 'push', 'indexOf', 'equal', 'strictEqual', 'deepEqual',
  'deepStrictEqual', 'notEqual', 'throws', 'rejects', 'ok', 'log', 'error', 'warn',
]);

function analyzeTestsAst(allAppRelSet, prodModules) {
  const cjsTestFiles = collectCjsTestFiles();
  const pyExtracted = extractEmbeddedJsFromPyTests();

  const testLoadedModules = new Set();
  const testSymbolRefs = new Map();       // appRel -> Map<propName, Array<{testFile, line, viaDefault, destructured, sourceKind}>>
  const testNestedSymbolRefs = new Map(); // appRel -> Map<'parent.child', Array<{testFile, line, sourceKind}>>
  const testDefaultDirectRefs = new Map();
  const testRouteStubs = [];              // { testFile, line, routeKey }

  function addTestSymbolRef(appRel, propName, info) {
    testLoadedModules.add(appRel);
    if (!testSymbolRefs.has(appRel)) testSymbolRefs.set(appRel, new Map());
    const m = testSymbolRefs.get(appRel);
    if (!m.has(propName)) m.set(propName, []);
    m.get(propName).push(info);
  }

  function addTestNestedRef(appRel, dottedKey, info) {
    testLoadedModules.add(appRel);
    if (!testNestedSymbolRefs.has(appRel)) testNestedSymbolRefs.set(appRel, new Map());
    const m = testNestedSymbolRefs.get(appRel);
    if (!m.has(dottedKey)) m.set(dottedKey, []);
    m.get(dottedKey).push(info);
  }

  function addTestDefaultDirect(appRel, info) {
    testLoadedModules.add(appRel);
    if (!testDefaultDirectRefs.has(appRel)) testDefaultDirectRefs.set(appRel, []);
    testDefaultDirectRefs.get(appRel).push(info);
  }

  function isDefaultAliasProp(appRel, propName) {
    const mod = prodModules.get(appRel);
    if (!mod) return false;
    const exp = mod.namedExports.get(propName);
    return Boolean(exp && exp.isDefaultAliasObject);
  }

  function isNegativeUndefinedAssert(propAccessNode) {
    const parent = propAccessNode.parent;
    if (!parent || !ts.isCallExpression(parent)) return false;
    const calleeTxt = parent.expression.getText();
    if (!/^assert\.(strictEqual|equal)$/.test(calleeTxt)) return false;
    if (parent.arguments.length < 2) return false;
    const [a0, a1] = parent.arguments;
    if (a0 === propAccessNode && ts.isIdentifier(a1) && a1.text === 'undefined') return true;
    if (a1 === propAccessNode && ts.isIdentifier(a0) && a0.text === 'undefined') return true;
    return false;
  }

  function isInsideStubObject(node) {
    let cur = node;
    while (cur) {
      if (ts.isPropertyAssignment(cur) && getPropertyNameText(cur.name) === '__wbStubs') return true;
      if (ts.isCallExpression(cur) && ts.isPropertyAccessExpression(cur.expression)) {
        const m = cur.expression.name.text;
        if (m === 'setStub' || m === 'setStubs') return true;
      }
      cur = cur.parent;
    }
    return false;
  }

  function processJsTestSource(sf, testRel, lineOffset, sourceKind) {
    const adjLine = pos => getLine(sf, pos) + lineOffset;
    const localLoaderFns = new Set(['load', 'mod', 'getMod', 'getModule', 'getBaseMod']);
    const curriedLoaderFactories = new Set(['runFiles']);
    const codeVarToAppRel = new Map();
    const arrayVarToAppRels = new Map(); // `const files = ['A.js', 'B.jsx']` -> ['A.js', 'B.jsx']

    function discoverHelpers(node) {
      if (isInsideStubObject(node)) return;

      if (ts.isFunctionDeclaration(node) && node.name && node.body) {
        const bodyTxt = node.body.getText(sf);
        if (bodyTxt.includes('getModule(') || bodyTxt.includes('__wbRuntime.getModule')) {
          if (/return\s+[A-Za-z_$][\w$]*\s*=>/.test(bodyTxt)) {
            curriedLoaderFactories.add(node.name.text);
          } else {
            localLoaderFns.add(node.name.text);
          }
        }
      }
      if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && node.initializer) {
        const init = unwrapParens(node.initializer);
        if (ts.isArrowFunction(init) || ts.isFunctionExpression(init)) {
          const txt = init.getText(sf);
          if (txt.includes('getModule(') || txt.includes('__wbRuntime.getModule')) {
            localLoaderFns.add(node.name.text);
          }
        } else if (ts.isCallExpression(init)) {
          const c = init.expression;
          if (ts.isIdentifier(c) && curriedLoaderFactories.has(c.text)) {
            localLoaderFns.add(node.name.text);
          }
        } else if (ts.isArrayLiteralExpression(init)) {
          const items = [];
          for (const el of init.elements) {
            const s = getStringLiteralValue(el);
            const norm = tryNormalizeAppRel(s, allAppRelSet);
            if (norm) items.push(norm);
          }
          if (items.length > 0) {
            arrayVarToAppRels.set(node.name.text, items);
          }
        }
        const initTxt = init.getText(sf);
        if (initTxt.includes('compile(') && initTxt.includes('.outputs[0].code')) {
          let foundRel = null;
          function findPathProp(n) {
            if (ts.isPropertyAssignment(n) && getPropertyNameText(n.name) === 'path') {
              const s = getStringLiteralValue(n.initializer);
              const norm = tryNormalizeAppRel(s, allAppRelSet);
              if (norm) foundRel = norm;
            }
            ts.forEachChild(n, findPathProp);
          }
          findPathProp(init);
          if (foundRel) codeVarToAppRel.set(node.name.text, foundRel);
        }
      }
      if (ts.isCallExpression(node)) {
        const calleeTxt = node.expression.getText(sf);
        if (calleeTxt === 'loadTransport' || calleeTxt.endsWith('.loadTransport')) {
          testLoadedModules.add('shared/network/transport.js');
        }
        if (calleeTxt === 'routeFetch' || calleeTxt.endsWith('.routeFetch')) {
          if (node.arguments.length >= 1) {
            const arg0 = unwrapParens(node.arguments[0]);
            if (ts.isObjectLiteralExpression(arg0)) {
              for (const prop of arg0.properties) {
                const k = (ts.isPropertyAssignment(prop) || ts.isMethodDeclaration(prop)) ? getPropertyNameText(prop.name) : null;
                if (k && k.includes('/api/')) {
                  testRouteStubs.push({ testFile: testRel, line: adjLine(prop.getStart(sf)), routeKey: k });
                }
              }
            }
          }
        }
        if (calleeTxt === 'compile' || calleeTxt.endsWith('.compile') || calleeTxt === 'runFiles' || calleeTxt === 'compileIntoRuntime') {
          function findLoadedStrings(n) {
            const s = getStringLiteralValue(n);
            if (s) {
              const norm = tryNormalizeAppRel(s, allAppRelSet);
              if (norm) testLoadedModules.add(norm);
            }
            if (ts.isIdentifier(n) && arrayVarToAppRels.has(n.text)) {
              for (const norm of arrayVarToAppRels.get(n.text)) testLoadedModules.add(norm);
            }
            ts.forEachChild(n, findLoadedStrings);
          }
          for (const arg of node.arguments) findLoadedStrings(arg);
        }
      }
      ts.forEachChild(node, discoverHelpers);
    }
    discoverHelpers(sf);

    const scopeStack = [{ vars: new Map(), objProps: new Map() }];
    const currentScope = () => scopeStack[scopeStack.length - 1];
    const lookupVar = name => {
      for (let i = scopeStack.length - 1; i >= 0; i--) {
        if (scopeStack[i].vars.has(name)) return scopeStack[i].vars.get(name);
      }
      return null;
    };
    const lookupObjProp = (objName, propName) => {
      for (let i = scopeStack.length - 1; i >= 0; i--) {
        const m = scopeStack[i].objProps.get(objName);
        if (m && m.has(propName)) return m.get(propName);
      }
      return null;
    };
    const setVar = (name, binding) => currentScope().vars.set(name, binding);
    const setObjProp = (objName, propName, binding) => {
      const sc = currentScope();
      if (!sc.objProps.has(objName)) sc.objProps.set(objName, new Map());
      sc.objProps.get(objName).set(propName, binding);
    };

    function resolveModuleExpr(expr) {
      const e = unwrapParens(expr);
      if (!e) return null;

      if (ts.isIdentifier(e)) return lookupVar(e.text);

      if (ts.isCallExpression(e)) {
        if (ts.isPropertyAccessExpression(e.expression)) {
          const method = e.expression.name.text;
          if (method === 'getModule' || method === 'module' || method === 'getMod') {
            for (const arg of e.arguments) {
              const norm = tryNormalizeAppRel(getStringLiteralValue(arg), allAppRelSet);
              if (norm) {
                testLoadedModules.add(norm);
                return { appRel: norm, kind: 'module' };
              }
            }
          }
          if (method === 'runInNewContext' || method === 'runInContext') {
            const firstArg = e.arguments[0] && unwrapParens(e.arguments[0]);
            if (firstArg) {
              if (ts.isIdentifier(firstArg) && codeVarToAppRel.has(firstArg.text)) {
                const appRel = codeVarToAppRel.get(firstArg.text);
                testLoadedModules.add(appRel);
                return { appRel, kind: 'module' };
              }
              if (ts.isCallExpression(firstArg) && ts.isPropertyAccessExpression(firstArg.expression) && firstArg.expression.name.text === 'get' && firstArg.arguments.length >= 1) {
                const norm = tryNormalizeAppRel(getStringLiteralValue(firstArg.arguments[0]), allAppRelSet);
                if (norm) {
                  testLoadedModules.add(norm);
                  return { appRel: norm, kind: 'module' };
                }
              }
            }
          }
        }
        if (ts.isIdentifier(e.expression)) {
          const fnName = e.expression.text;
          if (localLoaderFns.has(fnName) && !NON_LOADER_CALLEES.has(fnName)) {
            for (const arg of e.arguments) {
              const norm = tryNormalizeAppRel(getStringLiteralValue(arg), allAppRelSet);
              if (norm) {
                testLoadedModules.add(norm);
                return { appRel: norm, kind: 'module' };
              }
            }
          }
        }
        if (ts.isCallExpression(e.expression) && ts.isIdentifier(e.expression.expression) && curriedLoaderFactories.has(e.expression.expression.text)) {
          for (const arg of e.arguments) {
            const norm = tryNormalizeAppRel(getStringLiteralValue(arg), allAppRelSet);
            if (norm) {
              testLoadedModules.add(norm);
              return { appRel: norm, kind: 'module' };
            }
          }
        }
      }

      if (ts.isPropertyAccessExpression(e)) {
        const propName = e.name.text;
        if (ts.isIdentifier(e.expression)) {
          const objProp = lookupObjProp(e.expression.text, propName);
          if (objProp) return objProp;
        }
        const base = resolveModuleExpr(e.expression);
        if (base) {
          if (propName === 'default') {
            return { appRel: base.appRel, kind: 'default' };
          }
          if (base.kind === 'module' && isDefaultAliasProp(base.appRel, propName)) {
            return { appRel: base.appRel, kind: 'default', viaAliasProp: propName };
          }
          // Sub-object access on a module (e.g. `WorkbenchTerms.outcomes`)
          if (!base.subProp) {
            return { appRel: base.appRel, kind: 'subprop', subProp: propName, parentKind: base.kind };
          }
        }
      }

      return null;
    }

    const seenAccesses = new Set();

    function walkTestNode(node) {
      if (isInsideStubObject(node)) return;

      const createsScope = ts.isBlock(node) || ts.isFunctionLike(node) || ts.isForStatement(node) || ts.isForOfStatement(node) || ts.isForInStatement(node);
      if (createsScope) {
        scopeStack.push({ vars: new Map(), objProps: new Map() });
      }

      if (ts.isVariableDeclaration(node) && node.initializer) {
        const init = unwrapParens(node.initializer);
        if (ts.isIdentifier(node.name)) {
          const resolved = resolveModuleExpr(init);
          if (resolved) {
            setVar(node.name.text, resolved);
            if (resolved.viaAliasProp) {
              addTestSymbolRef(resolved.appRel, resolved.viaAliasProp, {
                testFile: testRel,
                line: adjLine(node.getStart(sf)),
                viaDefault: false,
                destructured: false,
                sourceKind,
              });
            }
          } else if (ts.isObjectLiteralExpression(init)) {
            for (const prop of init.properties) {
              if (ts.isPropertyAssignment(prop)) {
                const key = getPropertyNameText(prop.name);
                if (!key) continue;
                const valMod = resolveModuleExpr(prop.initializer);
                if (valMod && valMod.kind !== 'subprop') {
                  setObjProp(node.name.text, key, valMod);
                }
              }
            }
          }
        } else if (ts.isObjectBindingPattern(node.name)) {
          const resolved = resolveModuleExpr(init);
          if (resolved) {
            const line = adjLine(node.getStart(sf));
            for (const el of node.name.elements) {
              if (el.dotDotDotToken) continue;
              const origProp = el.propertyName ? getPropertyNameText(el.propertyName) : (ts.isIdentifier(el.name) ? el.name.text : null);
              if (!origProp) continue;
              if (resolved.kind === 'subprop') {
                addTestNestedRef(resolved.appRel, `${resolved.subProp}.${origProp}`, { testFile: testRel, line, sourceKind });
              } else if (origProp === 'default') {
                addTestDefaultDirect(resolved.appRel, { testFile: testRel, line, sourceKind });
                if (ts.isIdentifier(el.name)) setVar(el.name.text, { appRel: resolved.appRel, kind: 'default' });
              } else {
                addTestSymbolRef(resolved.appRel, origProp, {
                  testFile: testRel,
                  line,
                  viaDefault: resolved.kind === 'default',
                  destructured: true,
                  sourceKind,
                });
                if (ts.isIdentifier(el.name) && isDefaultAliasProp(resolved.appRel, origProp)) {
                  setVar(el.name.text, { appRel: resolved.appRel, kind: 'default' });
                }
              }
            }
          }
        }
      }

      if (ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.EqualsToken) {
        const resolved = resolveModuleExpr(node.right);
        if (resolved && resolved.kind !== 'subprop') {
          if (ts.isIdentifier(node.left)) {
            setVar(node.left.text, resolved);
          } else if (ts.isPropertyAccessExpression(node.left) && ts.isIdentifier(node.left.expression)) {
            setObjProp(node.left.expression.text, node.left.name.text, resolved);
          }
        }
      }

      if (ts.isPropertyAccessExpression(node) && !seenAccesses.has(node)) {
        const isContainerLookup = ts.isIdentifier(node.expression) && Boolean(lookupObjProp(node.expression.text, node.name.text));
        if (!isContainerLookup) {
          const base = resolveModuleExpr(node.expression);
          if (base) {
            seenAccesses.add(node);
            const propName = node.name.text;
            const line = adjLine(node.getStart(sf));
            if (base.kind === 'subprop') {
              if (!isNegativeUndefinedAssert(node)) {
                addTestNestedRef(base.appRel, `${base.subProp}.${propName}`, { testFile: testRel, line, sourceKind });
              }
            } else if (propName === 'default') {
              addTestDefaultDirect(base.appRel, { testFile: testRel, line, sourceKind });
            } else if (!isNegativeUndefinedAssert(node)) {
              addTestSymbolRef(base.appRel, propName, {
                testFile: testRel,
                line,
                viaDefault: base.kind === 'default',
                destructured: false,
                sourceKind,
              });
            }
          }
        }
      }

      if (ts.isElementAccessExpression(node)) {
        const lit = getStringLiteralValue(node.argumentExpression);
        if (lit !== null) {
          const base = resolveModuleExpr(node.expression);
          if (base) {
            const line = adjLine(node.getStart(sf));
            if (base.kind === 'subprop') {
              addTestNestedRef(base.appRel, `${base.subProp}.${lit}`, { testFile: testRel, line, sourceKind });
            } else if (lit === 'default') {
              addTestDefaultDirect(base.appRel, { testFile: testRel, line, sourceKind });
            } else {
              addTestSymbolRef(base.appRel, lit, {
                testFile: testRel,
                line,
                viaDefault: base.kind === 'default',
                destructured: false,
                sourceKind,
              });
            }
          }
        }
      }

      if (ts.isCallExpression(node)) {
        const calleeMod = resolveModuleExpr(node.expression);
        if (calleeMod && calleeMod.kind !== 'subprop') {
          addTestDefaultDirect(calleeMod.appRel, { testFile: testRel, line: adjLine(node.getStart(sf)), sourceKind });
        }
        if (node.arguments.length >= 1) {
          const calleeName = ts.isIdentifier(node.expression)
            ? node.expression.text
            : (ts.isPropertyAccessExpression(node.expression) ? node.expression.name.text : null);
          if (calleeName && (calleeName === 'h' || calleeName === 'render' || calleeName === 'mount' || calleeName === 'createElement')) {
            const arg0Mod = resolveModuleExpr(node.arguments[0]);
            if (arg0Mod && arg0Mod.kind !== 'subprop') {
              addTestDefaultDirect(arg0Mod.appRel, { testFile: testRel, line: adjLine(node.arguments[0].getStart(sf)), sourceKind });
            }
          }
        }
        // Snapshot comparison: `assert.deepEqual(JSON.parse(JSON.stringify(M)), { k1: ..., sub: { sk1: ... } })`
        if (
          ts.isPropertyAccessExpression(node.expression) &&
          (node.expression.name.text === 'deepEqual' || node.expression.name.text === 'deepStrictEqual') &&
          node.arguments.length >= 2
        ) {
          let unwrappedViaJsonStringify = false;
          const unwrapJsonClone = expr => {
            let e = unwrapParens(expr);
            for (let i = 0; i < 3 && e && ts.isCallExpression(e) && e.arguments.length >= 1; i++) {
              const txt = e.expression.getText(sf);
              if (txt === 'JSON.parse' || txt === 'JSON.stringify' || txt === 'clone' || txt === 'plain') {
                if (txt === 'JSON.stringify') unwrappedViaJsonStringify = true;
                e = unwrapParens(e.arguments[0]);
              } else break;
            }
            return e;
          };
          const a0 = unwrapJsonClone(node.arguments[0]);
          const a1 = unwrapParens(node.arguments[1]);
          const modRef = resolveModuleExpr(a0);
          if (modRef && unwrappedViaJsonStringify) {
            // Whole-object JSON.stringify deep-comparison locks ALL top-level and nested keys!
            const snapLine = adjLine(node.getStart(sf));
            if (modRef.kind === 'subprop') {
              addTestNestedRef(modRef.appRel, `${modRef.subProp}.*`, { testFile: testRel, line: snapLine, sourceKind });
            } else {
              addTestSymbolRef(modRef.appRel, '*', {
                testFile: testRel,
                line: snapLine,
                viaDefault: modRef.kind === 'default',
                destructured: false,
                sourceKind,
              });
            }
          }
          if (modRef && ts.isObjectLiteralExpression(a1)) {
            for (const prop of a1.properties) {
              const key = ts.isPropertyAssignment(prop) || ts.isShorthandPropertyAssignment(prop)
                ? getPropertyNameText(prop.name)
                : null;
              if (!key) continue;
              const line = adjLine(prop.getStart(sf));
              if (modRef.kind === 'subprop') {
                addTestNestedRef(modRef.appRel, `${modRef.subProp}.${key}`, { testFile: testRel, line, sourceKind });
              } else {
                addTestSymbolRef(modRef.appRel, key, {
                  testFile: testRel,
                  line,
                  viaDefault: modRef.kind === 'default',
                  destructured: false,
                  sourceKind,
                });
                // ALSO recurse into nested object literal values so nested keys (e.g. `actions.save`, `run_statuses.queued`)
                // are accurately recorded as `test_snapshot_only` rather than `totally_dead`!
                if (ts.isPropertyAssignment(prop)) {
                  const subObj = unwrapParens(prop.initializer);
                  if (ts.isObjectLiteralExpression(subObj)) {
                    for (const subProp of subObj.properties) {
                      const subKey = ts.isPropertyAssignment(subProp) || ts.isShorthandPropertyAssignment(subProp)
                        ? getPropertyNameText(subProp.name)
                        : null;
                      if (!subKey) continue;
                      addTestNestedRef(modRef.appRel, `${key}.${subKey}`, {
                        testFile: testRel,
                        line: adjLine(subProp.getStart(sf)),
                        sourceKind,
                      });
                    }
                  }
                }
              }
            }
          }
        }
        resolveModuleExpr(node);
      }

      ts.forEachChild(node, walkTestNode);

      if (createsScope) {
        scopeStack.pop();
      }
    }

    walkTestNode(sf);
  }

  for (const absPath of cjsTestFiles) {
    const testRel = path.relative(REPO_ROOT, absPath).split(path.sep).join('/');
    const code = fs.readFileSync(absPath, 'utf8');
    const sf = ts.createSourceFile(absPath, code, ts.ScriptTarget.Latest, true, ts.ScriptKind.JS);
    processJsTestSource(sf, testRel, 0, 'cjs');
  }

  for (const blk of pyExtracted.blocks) {
    const sf = ts.createSourceFile(`${blk.pyRel}#L${blk.startLine}.js`, blk.code, ts.ScriptTarget.Latest, true, ts.ScriptKind.JS);
    processJsTestSource(sf, blk.pyRel, blk.startLine - 1, 'py_embedded_js');
  }

  return {
    cjsTestFiles,
    pyTestFiles: pyExtracted.pyFiles,
    pyJsBlockCount: pyExtracted.blocks.length,
    testLoadedModules,
    testSymbolRefs,
    testNestedSymbolRefs,
    testDefaultDirectRefs,
    testRouteStubs,
  };
}

// =============================================================================
// PART 4: JSX Component Props Never-Nullish Analysis (v5_js_prop_never_nullish)
// =============================================================================
function analyzeJsxPropNeverNullish(program, checker, modules) {
  const componentsBySym = new Map();

  function isLikelyJsxComponent(name, fnNode) {
    if (!name || !/^[A-Z]/.test(name)) return false;
    if (!fnNode.parameters || fnNode.parameters.length !== 1) return false;
    if (!ts.isObjectBindingPattern(fnNode.parameters[0].name)) return false;
    let hasJsx = false;
    function scanJsx(n) {
      if (hasJsx) return;
      if (ts.isJsxElement(n) || ts.isJsxSelfClosingElement(n) || ts.isJsxFragment(n)) {
        hasJsx = true;
        return;
      }
      ts.forEachChild(n, scanJsx);
    }
    if (fnNode.body) scanJsx(fnNode.body);
    return hasJsx;
  }

  function registerComponent(mod, sym, name, fnNode, declLine) {
    if (!sym || componentsBySym.has(sym)) return;
    const p0 = fnNode.parameters[0].name;
    const props = new Map();

    for (const el of p0.elements) {
      if (el.dotDotDotToken) continue;
      if (!ts.isIdentifier(el.name)) continue;
      const propName = el.propertyName ? getPropertyNameText(el.propertyName) : el.name.text;
      if (!propName) continue;
      const localSym = getIdentifierSymbol(checker, el.name);
      if (!localSym) continue;
      const entry = {
        propName,
        localSym,
        hasDefaultInit: Boolean(el.initializer),
        defaultInitLine: el.initializer ? getLine(mod.sf, el.initializer.getStart(mod.sf)) : null,
        guards: [],
      };
      if (el.initializer) {
        entry.guards.push({
          operator: 'default_param',
          requires: 'nonNullish',
          line: entry.defaultInitLine,
          snippet: `${propName} = ${el.initializer.getText(mod.sf).slice(0, 40)}`,
        });
      }
      props.set(propName, entry);
    }
    if (props.size === 0) return;

    const localSymToProp = new Map();
    for (const entry of props.values()) localSymToProp.set(entry.localSym, entry);

    function scanBody(n) {
      if (
        ts.isBinaryExpression(n) &&
        (n.operatorToken.kind === ts.SyntaxKind.QuestionQuestionToken || n.operatorToken.kind === ts.SyntaxKind.BarBarToken) &&
        ts.isIdentifier(n.left)
      ) {
        const s = getIdentifierSymbol(checker, n.left);
        const propEntry = s && localSymToProp.get(s);
        if (propEntry) {
          const isNullishOp = n.operatorToken.kind === ts.SyntaxKind.QuestionQuestionToken;
          propEntry.guards.push({
            operator: isNullishOp ? '??' : '||',
            requires: isNullishOp ? 'nonNullish' : 'truthy',
            line: getLine(mod.sf, n.getStart(mod.sf)),
            snippet: n.getText(mod.sf).slice(0, 60),
          });
        }
      }
      if (
        ts.isBinaryExpression(n) &&
        (
          n.operatorToken.kind === ts.SyntaxKind.EqualsEqualsToken ||
          n.operatorToken.kind === ts.SyntaxKind.ExclamationEqualsToken ||
          n.operatorToken.kind === ts.SyntaxKind.EqualsEqualsEqualsToken ||
          n.operatorToken.kind === ts.SyntaxKind.ExclamationEqualsEqualsToken
        )
      ) {
        const isNullOrUndef = x =>
          x.kind === ts.SyntaxKind.NullKeyword || (ts.isIdentifier(x) && x.text === 'undefined');
        let propIdent = null;
        if (ts.isIdentifier(n.left) && isNullOrUndef(n.right)) propIdent = n.left;
        else if (ts.isIdentifier(n.right) && isNullOrUndef(n.left)) propIdent = n.right;
        if (propIdent) {
          const s = getIdentifierSymbol(checker, propIdent);
          const propEntry = s && localSymToProp.get(s);
          if (propEntry) {
            propEntry.guards.push({
              operator: 'nullish_check',
              requires: 'nonNullish',
              line: getLine(mod.sf, n.getStart(mod.sf)),
              snippet: n.getText(mod.sf).slice(0, 60),
            });
          }
        }
      }
      if (
        (ts.isPropertyAccessExpression(n) || ts.isCallExpression(n) || ts.isElementAccessExpression(n)) &&
        n.questionDotToken &&
        ts.isIdentifier(n.expression)
      ) {
        const s = getIdentifierSymbol(checker, n.expression);
        const propEntry = s && localSymToProp.get(s);
        if (propEntry) {
          propEntry.guards.push({
            operator: 'optional_chain',
            requires: 'nonNullish',
            line: getLine(mod.sf, n.getStart(mod.sf)),
            snippet: n.getText(mod.sf).slice(0, 60),
          });
        }
      }
      ts.forEachChild(n, scanBody);
    }
    if (fnNode.body) scanBody(fnNode.body);

    const hasAnyGuard = Array.from(props.values()).some(p => p.guards.length > 0);
    if (!hasAnyGuard) return;

    componentsBySym.set(sym, {
      sym,
      appRel: mod.appRel,
      repoRel: mod.repoRel,
      name,
      line: declLine,
      props,
      callers: [],
      hasSpreadCaller: false,
      hasOpaqueCaller: false,
    });
  }

  for (const mod of modules.values()) {
    if (!mod.appRel.endsWith('.jsx')) continue;
    function findComps(n) {
      if (ts.isFunctionDeclaration(n) && n.name && isLikelyJsxComponent(n.name.text, n)) {
        const sym = getIdentifierSymbol(checker, n.name);
        registerComponent(mod, sym, n.name.text, n, getLine(mod.sf, n.getStart(mod.sf)));
      } else if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name) && n.initializer) {
        const init = unwrapParens(n.initializer);
        if ((ts.isArrowFunction(init) || ts.isFunctionExpression(init)) && isLikelyJsxComponent(n.name.text, init)) {
          const sym = getIdentifierSymbol(checker, n.name);
          registerComponent(mod, sym, n.name.text, init, getLine(mod.sf, n.getStart(mod.sf)));
        }
      }
      ts.forEachChild(n, findComps);
    }
    findComps(mod.sf);
  }

  function resolveJsxTagToComponent(sf, tagName) {
    if (ts.isIdentifier(tagName)) {
      const sym = resolveAliasSymbol(checker, getIdentifierSymbol(checker, tagName));
      if (sym && componentsBySym.has(sym)) return componentsBySym.get(sym);
      return null;
    }
    if (ts.isPropertyAccessExpression(tagName) && ts.isIdentifier(tagName.expression)) {
      const leftSym = resolveAliasSymbol(checker, getIdentifierSymbol(checker, tagName.expression));
      const propName = tagName.name.text;
      const fullSym = resolveAliasSymbol(checker, getIdentifierSymbol(checker, tagName));
      if (fullSym && componentsBySym.has(fullSym)) return componentsBySym.get(fullSym);
      if (leftSym) {
        const decl = leftSym.valueDeclaration || (leftSym.declarations && leftSym.declarations[0]);
        if (decl) {
          const tgtAppRel = toAppRel(decl.getSourceFile().fileName);
          const tgtMod = modules.get(tgtAppRel);
          if (tgtMod) {
            const mem = tgtMod.defaultObjectMembers.get(propName);
            if (mem && mem.valueSym && componentsBySym.has(mem.valueSym)) {
              return componentsBySym.get(mem.valueSym);
            }
            const named = tgtMod.namedExports.get(propName);
            if (named && named.localSym && componentsBySym.has(named.localSym)) {
              return componentsBySym.get(named.localSym);
            }
          }
        }
      }
    }
    return null;
  }

  function classifyExpr(expr, depth = 0) {
    if (!expr || depth > 4) return { nonNullish: false, truthy: false };
    const e = unwrapParens(expr);

    if (e.kind === ts.SyntaxKind.TrueKeyword) return { nonNullish: true, truthy: true };
    if (e.kind === ts.SyntaxKind.FalseKeyword) return { nonNullish: true, truthy: false };
    if (e.kind === ts.SyntaxKind.NullKeyword) return { nonNullish: false, truthy: false };
    if (ts.isIdentifier(e) && e.text === 'undefined') return { nonNullish: false, truthy: false };

    if (ts.isStringLiteral(e) || ts.isNoSubstitutionTemplateLiteral(e)) {
      return { nonNullish: true, truthy: e.text.length > 0 };
    }
    if (ts.isTemplateExpression(e)) {
      const hasStaticNonEmpty = e.head.text.length > 0 || e.templateSpans.some(sp => sp.literal.text.length > 0);
      return { nonNullish: true, truthy: hasStaticNonEmpty };
    }
    if (ts.isNumericLiteral(e)) {
      return { nonNullish: true, truthy: Number(e.text) !== 0 };
    }
    if (
      ts.isArrayLiteralExpression(e) ||
      ts.isObjectLiteralExpression(e) ||
      ts.isArrowFunction(e) ||
      ts.isFunctionExpression(e) ||
      ts.isNewExpression(e) ||
      ts.isJsxElement(e) ||
      ts.isJsxSelfClosingElement(e) ||
      ts.isJsxFragment(e)
    ) {
      return { nonNullish: true, truthy: true };
    }
    if (ts.isPrefixUnaryExpression(e)) {
      if (e.operator === ts.SyntaxKind.ExclamationToken) return { nonNullish: true, truthy: false };
      if (e.operator === ts.SyntaxKind.MinusToken && ts.isNumericLiteral(e.operand)) {
        return { nonNullish: true, truthy: Number(e.operand.text) !== 0 };
      }
    }
    if (ts.isTypeOfExpression(e)) return { nonNullish: true, truthy: true };
    if (ts.isConditionalExpression(e)) {
      const a = classifyExpr(e.whenTrue, depth + 1);
      const b = classifyExpr(e.whenFalse, depth + 1);
      return { nonNullish: a.nonNullish && b.nonNullish, truthy: a.truthy && b.truthy };
    }
    if (ts.isBinaryExpression(e)) {
      const op = e.operatorToken.kind;
      if (op === ts.SyntaxKind.QuestionQuestionToken) {
        const rhs = classifyExpr(e.right, depth + 1);
        return { nonNullish: rhs.nonNullish, truthy: false };
      }
      if (op === ts.SyntaxKind.BarBarToken) {
        const rhs = classifyExpr(e.right, depth + 1);
        return { nonNullish: rhs.nonNullish, truthy: rhs.truthy };
      }
      if (
        op === ts.SyntaxKind.EqualsEqualsEqualsToken ||
        op === ts.SyntaxKind.ExclamationEqualsEqualsToken ||
        op === ts.SyntaxKind.EqualsEqualsToken ||
        op === ts.SyntaxKind.ExclamationEqualsToken ||
        op === ts.SyntaxKind.LessThanToken ||
        op === ts.SyntaxKind.LessThanEqualsToken ||
        op === ts.SyntaxKind.GreaterThanToken ||
        op === ts.SyntaxKind.GreaterThanEqualsToken
      ) {
        return { nonNullish: true, truthy: false };
      }
      if (op === ts.SyntaxKind.PlusToken) {
        const l = classifyExpr(e.left, depth + 1);
        const r = classifyExpr(e.right, depth + 1);
        const anyNonEmptyStr =
          (ts.isStringLiteral(e.left) && e.left.text.length > 0) ||
          (ts.isStringLiteral(e.right) && e.right.text.length > 0);
        if (anyNonEmptyStr) return { nonNullish: true, truthy: true };
        if (l.nonNullish && r.nonNullish) return { nonNullish: true, truthy: false };
      }
    }
    if (ts.isIdentifier(e)) {
      const sym = resolveAliasSymbol(checker, getIdentifierSymbol(checker, e));
      const decl = sym && (sym.valueDeclaration || (sym.declarations && sym.declarations[0]));
      if (decl) {
        if (ts.isFunctionDeclaration(decl) || ts.isClassDeclaration(decl)) {
          return { nonNullish: true, truthy: true };
        }
        if (ts.isVariableDeclaration(decl) && decl.initializer) {
          const isConst = decl.parent && ts.isVariableDeclarationList(decl.parent) && Boolean(decl.parent.flags & ts.NodeFlags.Const);
          if (isConst) {
            return classifyExpr(decl.initializer, depth + 1);
          }
        }
      }
    }
    return { nonNullish: false, truthy: false };
  }

  for (const mod of modules.values()) {
    const { sf, repoRel } = mod;
    function visit(n) {
      if (ts.isImportDeclaration(n)) return;
      if (ts.isJsxOpeningElement(n) || ts.isJsxSelfClosingElement(n)) {
        const comp = resolveJsxTagToComponent(sf, n.tagName);
        if (comp) {
          let hasSpread = false;
          const passed = new Map();
          for (const attr of n.attributes.properties) {
            if (ts.isJsxSpreadAttribute(attr)) {
              hasSpread = true;
            } else if (ts.isJsxAttribute(attr)) {
              const aname = attr.name.text;
              if (!attr.initializer) {
                passed.set(aname, { nonNullish: true, truthy: true });
              } else if (ts.isStringLiteral(attr.initializer)) {
                passed.set(aname, { nonNullish: true, truthy: attr.initializer.text.length > 0 });
              } else if (ts.isJsxExpression(attr.initializer)) {
                passed.set(aname, classifyExpr(attr.initializer.expression));
              }
            }
          }
          if (ts.isJsxOpeningElement(n) && ts.isJsxElement(n.parent) && n.parent.children.length > 0) {
            passed.set('children', { nonNullish: true, truthy: true });
          }
          if (hasSpread) comp.hasSpreadCaller = true;
          comp.callers.push({ file: repoRel, line: getLine(sf, n.getStart(sf)), passed, hasSpread });
        }
      }
      if (ts.isIdentifier(n) && !isDeclarationNameNode(n) && !isExportSyntaxNode(n)) {
        const sym = resolveAliasSymbol(checker, getIdentifierSymbol(checker, n));
        const comp = sym && componentsBySym.get(sym);
        if (comp) {
          const p = n.parent;
          const isJsxTag = (ts.isJsxOpeningElement(p) || ts.isJsxSelfClosingElement(p) || ts.isJsxClosingElement(p)) && p.tagName === n;
          const isOwnDefaultWrapper = mod.defaultObjectNode && isInsideNode(n, mod.defaultObjectNode);
          const isOwnDecl = isInsideNode(n, comp.sym.valueDeclaration);
          if (!isJsxTag && !isOwnDefaultWrapper && !isOwnDecl) {
            comp.hasOpaqueCaller = true;
          }
        }
      }
      if (ts.isPropertyAccessExpression(n) && ts.isIdentifier(n.expression)) {
        const p = n.parent;
        const isJsxTag = (ts.isJsxOpeningElement(p) || ts.isJsxSelfClosingElement(p) || ts.isJsxClosingElement(p)) && p.tagName === n;
        if (!isJsxTag) {
          const comp = resolveJsxTagToComponent(sf, n);
          if (comp) comp.hasOpaqueCaller = true;
        }
      }
      ts.forEachChild(n, visit);
    }
    visit(sf);
  }

  const hits = [];
  for (const comp of componentsBySym.values()) {
    if (comp.callers.length === 0 || comp.hasSpreadCaller || comp.hasOpaqueCaller) continue;
    const bucket = bucketOf(comp.repoRel);
    for (const propEntry of comp.props.values()) {
      if (propEntry.guards.length === 0) continue;
      const allPassNonNullish = comp.callers.every(c => {
        const st = c.passed.get(propEntry.propName);
        return Boolean(st && st.nonNullish);
      });
      if (!allPassNonNullish) continue;
      const allPassTruthy = comp.callers.every(c => {
        const st = c.passed.get(propEntry.propName);
        return Boolean(st && st.truthy);
      });

      const emittedLines = new Set();
      for (const g of propEntry.guards) {
        if (g.requires === 'truthy' && !allPassTruthy) continue;
        if (emittedLines.has(g.line)) continue;
        emittedLines.add(g.line);
        hits.push({
          rule: 'v5_js_prop_never_nullish',
          motif: 'A',
          path: comp.repoRel,
          line: g.line,
          symbol: `${comp.name}(${propEntry.propName})`,
          bucket,
          operator: g.operator,
          requires: g.requires,
          prod_caller_count: comp.callers.length,
          callers: comp.callers.slice(0, 5).map(c => `${c.file}:${c.line}`),
          snippet: g.snippet,
          detail:
            g.requires === 'truthy'
              ? `JSX 组件 \`${comp.name}\` 的 prop \`${propEntry.propName}\` 在全部 ${comp.callers.length} 处已解析生产调用点均必传非空且为真值，内部仍写 \`${g.operator}\` 兜底`
              : `JSX 组件 \`${comp.name}\` 的 prop \`${propEntry.propName}\` 在全部 ${comp.callers.length} 处已解析生产调用点均必传非空值（非 null/undefined），内部仍写 \`${g.operator}\` 判空兜底`,
        });
      }
    }
  }

  return hits;
}

// =============================================================================
// PART 5: Frozen Dict Dead Keys (v5_js_frozen_dict_dead_keys, NEW Motif A/D)
// =============================================================================
function analyzeFrozenDictDeadKeys(program, checker, modules, testAnalysis) {
  const hits = [];
  // Track default-exported frozen dict modules so Part 8 doesn't double-report their keys
  const frozenDefaultModules = new Set();

  // Helper: check if an AST expression `targetNode` is dynamically indexed or escapes opaquely
  function classifyObjectUse(exprNode) {
    const p = exprNode.parent;
    if (!p) return { kind: 'opaque' };
    if (ts.isPropertyAccessExpression(p) && p.expression === exprNode) {
      return { kind: 'static_key', key: p.name.text, propNode: p };
    }
    if (ts.isElementAccessExpression(p) && p.expression === exprNode) {
      const lit = getStringLiteralValue(p.argumentExpression);
      if (lit !== null) return { kind: 'static_key', key: lit, propNode: p };
      return { kind: 'dynamic_index' };
    }
    if (ts.isVariableDeclaration(p) && p.initializer === exprNode && ts.isObjectBindingPattern(p.name)) {
      const keys = [];
      let hasRest = false;
      for (const el of p.name.elements) {
        if (el.dotDotDotToken) hasRest = true;
        else {
          const k = el.propertyName ? getPropertyNameText(el.propertyName) : (ts.isIdentifier(el.name) ? el.name.text : null);
          if (k) keys.push(k);
        }
      }
      if (hasRest) return { kind: 'opaque' };
      return { kind: 'destruct', keys };
    }
    if (ts.isSpreadAssignment(p)) return { kind: 'opaque' };
    if (ts.isForInStatement(p) && p.expression === exprNode) return { kind: 'opaque' };
    if (ts.isBinaryExpression(p) && p.operatorToken.kind === ts.SyntaxKind.InKeyword && p.right === exprNode) {
      const lit = getStringLiteralValue(p.left);
      if (lit !== null) return { kind: 'static_key', key: lit, propNode: p };
      return { kind: 'dynamic_index' };
    }
    // Object.keys(x) / Object.values(x) / Object.entries(x) / Object.prototype.hasOwnProperty.call(x, k)
    if (ts.isCallExpression(p)) {
      const callee = p.expression.getText();
      if (/^Object\.(keys|values|entries|assign|getOwnPropertyNames|fromEntries)$/.test(callee)) {
        return { kind: 'opaque' };
      }
      if (/hasOwnProperty\.call$/.test(callee) && p.arguments[0] === exprNode) {
        const lit = p.arguments[1] ? getStringLiteralValue(p.arguments[1]) : null;
        if (lit !== null) return { kind: 'static_key', key: lit, propNode: p };
        return { kind: 'dynamic_index' };
      }
      if (callee === 'JSON.stringify') return { kind: 'opaque' };
    }
    return { kind: 'opaque' };
  }

  // 1. Default-exported Object.freeze({ ... }) modules (e.g. WorkbenchTerms.js)
  for (const mod of modules.values()) {
    if (!mod.defaultIsFrozenDict || !mod.defaultObjectNode) continue;
    frozenDefaultModules.add(mod.appRel);
    if (mod.prodDefaultOpaqueEscape || mod.prodNamespaceOpaqueEscape) continue;

    const bucket = bucketOf(mod.repoRel);
    const dictName = (mod.defaultSym && mod.defaultSym.getName()) || path.posix.basename(mod.appRel, path.posix.extname(mod.appRel));
    const testMap = testAnalysis.testSymbolRefs.get(mod.appRel) || new Map();
    const testNestedMap = testAnalysis.testNestedSymbolRefs.get(mod.appRel) || new Map();

    // Check internal same-file accesses on mod.defaultSym (e.g. `WorkbenchTerms.foo`)
    const internalStaticKeys = new Set();
    let internalOpaque = false;
    if (mod.defaultSym) {
      function scanInternal(n) {
        if (ts.isImportDeclaration(n)) return;
        if (ts.isIdentifier(n) && !isDeclarationNameNode(n) && !isExportSyntaxNode(n)) {
          const s = getIdentifierSymbol(checker, n);
          if (s === mod.defaultSym && !isInsideNode(n, mod.defaultDeclNode)) {
            const u = classifyObjectUse(n);
            if (u.kind === 'static_key') internalStaticKeys.add(u.key);
            else if (u.kind === 'destruct') u.keys.forEach(k => internalStaticKeys.add(k));
            else internalOpaque = true;
          }
        }
        ts.forEachChild(n, scanInternal);
      }
      scanInternal(mod.sf);
    }
    if (internalOpaque) continue;

    // Collect nested frozen dicts inside this default frozen dict (e.g., `WorkbenchTerms.actions`, `WorkbenchTerms.outcomes`)
    const nestedFrozenKeys = new Map(); // topKey -> Map<subKey, { line }>
    for (const [k, mem] of mod.defaultObjectMembers.entries()) {
      if (mem.initNode && isObjectFreezeCall(mem.initNode)) {
        const innerObj = unwrapFreeze(mem.initNode);
        if (innerObj && ts.isObjectLiteralExpression(innerObj)) {
          const subMap = new Map();
          for (const sp of innerObj.properties) {
            const sk = (ts.isPropertyAssignment(sp) || ts.isShorthandPropertyAssignment(sp) || ts.isMethodDeclaration(sp))
              ? getPropertyNameText(sp.name)
              : null;
            if (sk) subMap.set(sk, { line: getLine(mod.sf, sp.getStart(mod.sf)) });
          }
          if (subMap.size > 0) nestedFrozenKeys.set(k, subMap);
        }
      }
    }

    // Track accesses to nested frozen dicts across all prod modules (e.g. `WorkbenchTerms.actions.save`, `const { save } = WorkbenchTerms.actions`)
    const nestedReads = new Map(); // topKey -> Set<subKey>
    const nestedOpaque = new Set(); // topKey
    if (nestedFrozenKeys.size > 0) {
      for (const consumerMod of modules.values()) {
        const csf = consumerMod.sf;
        // Find all local identifiers imported from `mod.appRel` as default or defaultAliasObject
        const targetIdSyms = new Set();
        for (const stmt of csf.statements) {
          if (ts.isImportDeclaration(stmt) && ts.isStringLiteral(stmt.moduleSpecifier)) {
            const rel = resolveRelativeAppRel(consumerMod.appRel, stmt.moduleSpecifier.text, new Set(modules.keys()));
            if (rel !== mod.appRel || !stmt.importClause) continue;
            if (stmt.importClause.name) {
              const s = getIdentifierSymbol(checker, stmt.importClause.name);
              if (s) targetIdSyms.add(s);
            }
            if (stmt.importClause.namedBindings && ts.isNamedImports(stmt.importClause.namedBindings)) {
              for (const el of stmt.importClause.namedBindings.elements) {
                const orig = el.propertyName ? el.propertyName.text : el.name.text;
                const exp = mod.namedExports.get(orig);
                if (exp && exp.isDefaultAliasObject) {
                  const s = getIdentifierSymbol(checker, el.name);
                  if (s) targetIdSyms.add(s);
                }
              }
            }
          }
        }
        if (consumerMod.appRel === mod.appRel && mod.defaultSym) targetIdSyms.add(mod.defaultSym);
        if (targetIdSyms.size === 0) continue;

        // Also follow local const aliases like `const T = WorkbenchTerms;`
        function collectNestedAliases(n) {
          if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name) && n.initializer) {
            const init = unwrapParens(n.initializer);
            if (ts.isIdentifier(init)) {
              const isym = getIdentifierSymbol(checker, init);
              if (isym && targetIdSyms.has(isym)) {
                const asym = getIdentifierSymbol(checker, n.name);
                if (asym) targetIdSyms.add(asym);
              }
            }
          }
          ts.forEachChild(n, collectNestedAliases);
        }
        collectNestedAliases(csf);

        function scanNested(n) {
          if (ts.isImportDeclaration(n)) return;
          if (ts.isPropertyAccessExpression(n) && ts.isIdentifier(n.expression)) {
            const s = getIdentifierSymbol(checker, n.expression);
            if (s && targetIdSyms.has(s)) {
              const topKey = n.name.text;
              if (nestedFrozenKeys.has(topKey)) {
                const u = classifyObjectUse(n);
                if (u.kind === 'static_key') {
                  if (!nestedReads.has(topKey)) nestedReads.set(topKey, new Set());
                  nestedReads.get(topKey).add(u.key);
                } else if (u.kind === 'destruct') {
                  if (!nestedReads.has(topKey)) nestedReads.set(topKey, new Set());
                  u.keys.forEach(k => nestedReads.get(topKey).add(k));
                } else {
                  nestedOpaque.add(topKey);
                }
              }
            }
          }
          ts.forEachChild(n, scanNested);
        }
        scanNested(csf);
      }
    }

    // Evaluate top-level keys of the default frozen dict
    const wholeModSnapshotRefs = testMap.get('*') || [];
    for (const [k, mem] of mod.defaultObjectMembers.entries()) {
      const prodMemberSites = mod.prodDefaultMemberConsumers.get(k) || [];
      const prodNamedSites = mod.prodNamedConsumers.get(k) || [];
      const hasProdRead = prodMemberSites.length > 0 || prodNamedSites.length > 0 || internalStaticKeys.has(k);

      if (!hasProdRead) {
        const testRefs = [...(testMap.get(k) || []), ...wholeModSnapshotRefs];
        const status = testRefs.length > 0 ? 'test_snapshot_only' : 'totally_dead';
        hits.push({
          rule: 'v5_js_frozen_dict_dead_keys',
          motif: status === 'test_snapshot_only' ? 'D' : 'A',
          path: mod.repoRel,
          line: mem.line,
          symbol: `${dictName}.${k}`,
          dict_name: dictName,
          key: k,
          status,
          bucket,
          prod_reads: 0,
          test_refs: testRefs.length,
          test_sites: Array.from(new Set(testRefs.map(r => `${r.testFile}:${r.line}`))).slice(0, 6),
          detail: status === 'test_snapshot_only'
            ? `冻结词表 \`${dictName}.${k}\` 在全仓 254 个生产模块中 0 次读取，仅在测试快照/断言中被引用（${testRefs.length} 处）`
            : `冻结词表 \`${dictName}.${k}\` 在全仓生产模块与测试中均 0 次读取（彻底死键）`,
        });
        continue;
      }

      // Top-level key IS read in prod; if it is a nested frozen dict and NOT dynamically indexed/escaped, check its subkeys!
      if (nestedFrozenKeys.has(k) && !nestedOpaque.has(k)) {
        const readSubs = nestedReads.get(k) || new Set();
        const subWildcardRefs = testNestedMap.get(`${k}.*`) || [];
        for (const [sk, smem] of nestedFrozenKeys.get(k).entries()) {
          if (readSubs.has(sk)) continue;
          const dotted = `${k}.${sk}`;
          const tRefs = [...(testNestedMap.get(dotted) || []), ...subWildcardRefs, ...wholeModSnapshotRefs];
          const status = tRefs.length > 0 ? 'test_snapshot_only' : 'totally_dead';
          hits.push({
            rule: 'v5_js_frozen_dict_dead_keys',
            motif: status === 'test_snapshot_only' ? 'D' : 'A',
            path: mod.repoRel,
            line: smem.line,
            symbol: `${dictName}.${k}.${sk}`,
            dict_name: `${dictName}.${k}`,
            key: sk,
            status,
            bucket,
            prod_reads: 0,
            test_refs: tRefs.length,
            test_sites: Array.from(new Set(tRefs.map(r => `${r.testFile}:${r.line}`))).slice(0, 6),
            detail: status === 'test_snapshot_only'
              ? `嵌套冻结词表 \`${dictName}.${k}.${sk}\` 在全仓生产模块中 0 次读取，仅在测试中被引用（${tRefs.length} 处）`
              : `嵌套冻结词表 \`${dictName}.${k}.${sk}\` 在全仓生产模块与测试中均 0 次读取（彻底死键）`,
          });
        }
      }
    }
  }

  // 2. Named-exported OR module-level `const Foo = Object.freeze({ ... })` (non-default-exported dicts)
  const localFrozenDicts = new Map(); // ts.Symbol -> { mod, name, declNode, line, keys: Map<k, line>, exportedName }
  for (const mod of modules.values()) {
    for (const stmt of mod.sf.statements) {
      if (!ts.isVariableStatement(stmt)) continue;
      for (const decl of stmt.declarationList.declarations) {
        if (!ts.isIdentifier(decl.name) || !decl.initializer) continue;
        if (!isObjectFreezeCall(decl.initializer)) continue;
        const inner = unwrapFreeze(decl.initializer);
        if (!inner || !ts.isObjectLiteralExpression(inner)) continue;
        const sym = getIdentifierSymbol(checker, decl.name);
        if (!sym || sym === mod.defaultSym) continue;

        const keys = new Map();
        for (const prop of inner.properties) {
          if (ts.isSpreadAssignment(prop)) { keys.clear(); break; }
          const k = (ts.isPropertyAssignment(prop) || ts.isShorthandPropertyAssignment(prop) || ts.isMethodDeclaration(prop))
            ? getPropertyNameText(prop.name)
            : null;
          if (k) keys.set(k, getLine(mod.sf, prop.getStart(mod.sf)));
        }
        if (keys.size < 2) continue;

        let exportedName = null;
        for (const [en, exp] of mod.namedExports.entries()) {
          if (exp.localSym === sym) { exportedName = en; break; }
        }
        localFrozenDicts.set(sym, {
          mod,
          name: decl.name.text,
          declNode: decl,
          line: getLine(mod.sf, decl.getStart(mod.sf)),
          keys,
          exportedName,
          readKeys: new Set(),
          opaque: false,
        });
      }
    }
  }

  // Scan ALL 254 prod modules for usages of those frozen dicts (via TS checker symbol resolution!)
  if (localFrozenDicts.size > 0) {
    for (const scanMod of modules.values()) {
      function visitFrozenUse(n) {
        if (ts.isImportDeclaration(n)) return;
        if (ts.isIdentifier(n) && !isDeclarationNameNode(n) && !isExportSyntaxNode(n)) {
          const sym = resolveAliasSymbol(checker, getIdentifierSymbol(checker, n));
          const info = sym && localFrozenDicts.get(sym);
          if (info) {
            // Skip packaging into own declaration
            if (scanMod === info.mod && isInsideNode(n, info.declNode)) return;
            const u = classifyObjectUse(n);
            if (u.kind === 'static_key') info.readKeys.add(u.key);
            else if (u.kind === 'destruct') u.keys.forEach(k => info.readKeys.add(k));
            else info.opaque = true;
          }
        }
        ts.forEachChild(n, visitFrozenUse);
      }
      visitFrozenUse(scanMod.sf);
    }

    for (const info of localFrozenDicts.values()) {
      if (info.opaque) continue;
      const bucket = bucketOf(info.mod.repoRel);
      const testNestedMap = testAnalysis.testNestedSymbolRefs.get(info.mod.appRel) || new Map();
      for (const [k, kLine] of info.keys.entries()) {
        if (info.readKeys.has(k)) continue;
        const dotted = info.exportedName ? `${info.exportedName}.${k}` : `${info.name}.${k}`;
        const tRefs = testNestedMap.get(dotted) || [];
        const status = tRefs.length > 0 ? 'test_snapshot_only' : 'totally_dead';
        hits.push({
          rule: 'v5_js_frozen_dict_dead_keys',
          motif: status === 'test_snapshot_only' ? 'D' : 'A',
          path: info.mod.repoRel,
          line: kLine,
          symbol: `${info.name}.${k}`,
          dict_name: info.name,
          key: k,
          status,
          bucket,
          prod_reads: 0,
          test_refs: tRefs.length,
          test_sites: Array.from(new Set(tRefs.map(r => `${r.testFile}:${r.line}`))).slice(0, 6),
          detail: status === 'test_snapshot_only'
            ? `冻结字典 \`${info.name}.${k}\` 在全仓生产模块中 0 次读取，仅在测试中被引用`
            : `冻结字典 \`${info.name}.${k}\` 在全仓生产模块与测试中均 0 次读取（彻底死键）`,
        });
      }
    }
  }

  return { hits, frozenDefaultModules };
}

// =============================================================================
// PART 6: Redundant DTO Revalidation (v5_js_redundant_dto_revalidation, Motif F)
// =============================================================================
function analyzeRedundantDtoRevalidation(modules) {
  const hits = [];

  for (const mod of modules.values()) {
    const base = path.posix.basename(mod.appRel);
    const isContractOrApi = /(?:Contract|contract|API|api)\.js$/.test(base);
    if (!isContractOrApi) continue;

    const { sf, repoRel } = mod;
    const bucket = bucketOf(repoRel);

    function getOwnBodyText(fnNode) {
      // Slice fnNode.body text excluding nested function/method declarations (e.g. `create()` enclosing `listPage()`)
      if (!fnNode.body) return '';
      const bodyStart = fnNode.body.getStart(sf);
      const bodyEnd = fnNode.body.getEnd();
      const excludes = [];
      function findNested(n) {
        if (n !== fnNode) {
          if (ts.isFunctionDeclaration(n) || ts.isMethodDeclaration(n)) {
            excludes.push([n.getStart(sf), n.getEnd()]);
            return;
          }
          if (ts.isPropertyAssignment(n)) {
            const init = unwrapParens(n.initializer);
            if (ts.isArrowFunction(init) || ts.isFunctionExpression(init)) {
              excludes.push([n.getStart(sf), n.getEnd()]);
              return;
            }
          }
        }
        ts.forEachChild(n, findNested);
      }
      findNested(fnNode.body);
      if (excludes.length === 0) return fnNode.body.getText(sf);
      excludes.sort((a, b) => a[0] - b[0]);
      let out = '';
      let cursor = bodyStart;
      for (const [s, e] of excludes) {
        if (s > cursor) out += sf.text.slice(cursor, s);
        cursor = Math.max(cursor, e);
      }
      if (cursor < bodyEnd) out += sf.text.slice(cursor, bodyEnd);
      return out;
    }

    // Collect module-level local-state / session-storage bindings (e.g. `pendingStore(...)`,
    // `storageSlot(...)`, destructured `{ read, flush, save } = store`, localStorage/sessionStorage wrappers)
    // so we distinguish local session/storage ownership checks from backend HTTP response DTO checks by value origin!
    const LOCAL_STATE_FACTORY_RE = /^(?:pendingStore|storageSlot|sessionSlot|localStorage|sessionStorage)$/;
    const TRANSPORT_METHODS = new Set(['read', 'preview', 'command', 'lookup', 'envelope', 'get', 'post', 'put', 'delete', 'request', 'fetch']);
    const ECHO_IDENTITY_PROPS = new Set([
      'plan_ref', 'entity_ref', 'parent_ref', 'operator_ref', 'item_ref',
      'run_ref', 'template_operation_ref', 'selection', 'operation',
    ]);
    const ECHO_SCOPE_PROPS = new Set([
      'scope', 'time_scope', 'input', 'handling', 'source', 'risk', 'comparison_scope', 'target',
    ]);

    const moduleLocalStateVars = new Set();
    const moduleLocalStateFns = new Set();
    function collectModuleLocalState() {
      // Seed from imports of session/storage modules (e.g. `./shared/session/pending-store.js`)
      for (const st of sf.statements) {
        if (ts.isImportDeclaration(st) && ts.isStringLiteral(st.moduleSpecifier)) {
          if (/\/session\/|pending-store|storage/.test(st.moduleSpecifier.text)) {
            const clause = st.importClause;
            if (clause && clause.name) moduleLocalStateFns.add(clause.name.text);
            if (clause && clause.namedBindings && ts.isNamedImports(clause.namedBindings)) {
              for (const el of clause.namedBindings.elements) {
                moduleLocalStateFns.add(el.name.text);
              }
            }
          }
        }
      }
      // Fixpoint over top-level variable/function declarations
      let changedState = true;
      while (changedState) {
        changedState = false;
        for (const st of sf.statements) {
          if (!ts.isVariableStatement(st)) continue;
          for (const decl of st.declarationList.declarations) {
            if (!decl.initializer) continue;
            const init = unwrapParens(decl.initializer);
            let isLocalStateCall = false;
            if (ts.isCallExpression(init)) {
              const callee = unwrapParens(init.expression);
              if (ts.isIdentifier(callee) && (LOCAL_STATE_FACTORY_RE.test(callee.text) || moduleLocalStateFns.has(callee.text))) {
                isLocalStateCall = true;
              } else if (ts.isPropertyAccessExpression(callee) && ts.isIdentifier(callee.expression) && moduleLocalStateVars.has(callee.expression.text)) {
                isLocalStateCall = true;
              }
            } else if (ts.isIdentifier(init) && moduleLocalStateVars.has(init.text)) {
              isLocalStateCall = true;
            }
            if (isLocalStateCall) {
              if (ts.isIdentifier(decl.name)) {
                const nm = decl.name.text;
                if (!moduleLocalStateVars.has(nm)) { moduleLocalStateVars.add(nm); changedState = true; }
                if (!moduleLocalStateFns.has(nm)) { moduleLocalStateFns.add(nm); changedState = true; }
              } else if (ts.isObjectBindingPattern(decl.name)) {
                for (const el of decl.name.elements) {
                  if (ts.isIdentifier(el.name)) {
                    const nm = el.name.text;
                    if (!moduleLocalStateVars.has(nm)) { moduleLocalStateVars.add(nm); changedState = true; }
                    if (!moduleLocalStateFns.has(nm)) { moduleLocalStateFns.add(nm); changedState = true; }
                  }
                }
              }
            }
          }
        }
      }
    }
    collectModuleLocalState();

    function getRootIdentifierName(expr) {
      let cur = unwrapParens(expr);
      while (cur) {
        if (ts.isIdentifier(cur)) return cur.text;
        if (ts.isPropertyAccessExpression(cur)) { cur = unwrapParens(cur.expression); continue; }
        if (ts.isElementAccessExpression(cur)) { cur = unwrapParens(cur.expression); continue; }
        if (ts.isNonNullExpression(cur)) { cur = unwrapParens(cur.expression); continue; }
        return null;
      }
      return null;
    }

    function isTransportCallExpr(expr) {
      let cur = unwrapParens(expr);
      if (ts.isAwaitExpression(cur)) cur = unwrapParens(cur.expression);
      while (ts.isPropertyAccessExpression(cur)) {
        cur = unwrapParens(cur.expression);
        if (ts.isAwaitExpression(cur)) cur = unwrapParens(cur.expression);
      }
      if (!ts.isCallExpression(cur)) return false;
      const callee = unwrapParens(cur.expression);
      if (ts.isIdentifier(callee)) {
        return callee.text === 'fetch' || /Result$|Envelope$/.test(callee.text);
      }
      if (ts.isPropertyAccessExpression(callee)) {
        const method = callee.name.text;
        const recvRoot = getRootIdentifierName(callee.expression);
        if (TRANSPORT_METHODS.has(method) && (!recvRoot || !moduleLocalStateVars.has(recvRoot))) {
          return true;
        }
      }
      return false;
    }

    function isLocalStateInitExpr(expr, localStateVars) {
      const cur = unwrapParens(expr);
      if (ts.isCallExpression(cur)) {
        const callee = unwrapParens(cur.expression);
        if (ts.isIdentifier(callee) && (LOCAL_STATE_FACTORY_RE.test(callee.text) || moduleLocalStateFns.has(callee.text))) {
          return true;
        }
        if (ts.isPropertyAccessExpression(callee)) {
          const r = getRootIdentifierName(callee.expression);
          if (r && (localStateVars.has(r) || moduleLocalStateVars.has(r) || r === 'localStorage' || r === 'sessionStorage')) {
            return true;
          }
        }
      }
      if (ts.isObjectLiteralExpression(cur) && cur.properties.length > 0) {
        const spreads = cur.properties.filter(p => ts.isSpreadAssignment(p));
        if (spreads.length > 0 && spreads.every(p => {
          const r = getRootIdentifierName(p.expression);
          return r && (localStateVars.has(r) || moduleLocalStateVars.has(r));
        })) {
          return true;
        }
      }
      const root = getRootIdentifierName(cur);
      if (root && (localStateVars.has(root) || moduleLocalStateVars.has(root))) {
        return true;
      }
      return false;
    }

    function walkOwnAst(root, visitor) {
      function rec(n) {
        if (n !== root) {
          if (ts.isFunctionDeclaration(n) || ts.isMethodDeclaration(n) || ts.isFunctionExpression(n) || ts.isArrowFunction(n)) {
            return;
          }
        }
        visitor(n);
        ts.forEachChild(n, rec);
      }
      rec(root);
    }

    function inspectFunction(fnNode, fnName) {
      if (!fnNode.body) return;
      const startLine = getLine(sf, fnNode.getStart(sf));
      const endLine = getLine(sf, fnNode.getEnd());
      const bodyTxt = getOwnBodyText(fnNode);

      // Skip request-input-only builders (like `*Scope`, `requestBody`, `validIntent`, `commandPath`)
      const paramNames = fnNode.parameters.map(p => (ts.isIdentifier(p.name) ? p.name.text : p.getText(sf)));
      if (/Scope$|Intent$|Path$|Body$|Filters$/.test(fnName || '')) return;

      // Track value origin inside fnNode: local_state vs response_dto!
      const localStateVars = new Set();
      const responseDtoVars = new Set();
      let hasTransportCall = false;

      // Pass 1: find transport calls, local-state calls, and variables derived from each
      walkOwnAst(fnNode.body, (n) => {
        if (ts.isCallExpression(n) && isTransportCallExpr(n)) {
          hasTransportCall = true;
        }
        if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name) && n.initializer) {
          if (isTransportCallExpr(n.initializer)) {
            responseDtoVars.add(n.name.text);
          } else if (isLocalStateInitExpr(n.initializer, localStateVars)) {
            localStateVars.add(n.name.text);
          } else {
            const root = getRootIdentifierName(n.initializer);
            if (root && responseDtoVars.has(root)) responseDtoVars.add(n.name.text);
          }
        }
      });

      // Pass 2: if a parameter is persisted into a module local-state store (e.g. `save(next, intent)` /
      // `recentStore.write({ intent })`) or only compared against local-state vars in a function with NO
      // HTTP transport call, classify that parameter as `local_state` (NOT a backend response DTO)!
      if (!hasTransportCall) {
        const paramSet = new Set(paramNames);
        walkOwnAst(fnNode.body, (n) => {
          if (ts.isCallExpression(n)) {
            const callee = unwrapParens(n.expression);
            const isStoreWrite =
              (ts.isIdentifier(callee) && moduleLocalStateFns.has(callee.text)) ||
              (ts.isPropertyAccessExpression(callee) && (() => {
                const r = getRootIdentifierName(callee.expression);
                return r && moduleLocalStateVars.has(r);
              })());
            if (isStoreWrite) {
              for (const arg of n.arguments) {
                const r = getRootIdentifierName(arg);
                if (r && paramSet.has(r)) localStateVars.add(r);
                if (ts.isObjectLiteralExpression(arg)) {
                  for (const prop of arg.properties) {
                    if (ts.isSpreadAssignment(prop)) {
                      const sr = getRootIdentifierName(prop.expression);
                      if (sr && paramSet.has(sr)) localStateVars.add(sr);
                    } else if (ts.isShorthandPropertyAssignment(prop) && paramSet.has(prop.name.text)) {
                      localStateVars.add(prop.name.text);
                    }
                  }
                }
              }
            }
          }
        });
      }

      // Pass 3: propagate localStateVars through local spreads/aliases once more
      walkOwnAst(fnNode.body, (n) => {
        if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name) && n.initializer) {
          if (!responseDtoVars.has(n.name.text) && isLocalStateInitExpr(n.initializer, localStateVars)) {
            localStateVars.add(n.name.text);
          }
        }
      });

      function isLocalStateOriginExpr(expr) {
        const r = getRootIdentifierName(expr);
        return Boolean(r && (localStateVars.has(r) || moduleLocalStateVars.has(r)));
      }

      function isResponseDtoOriginExpr(expr) {
        if (isLocalStateOriginExpr(expr)) return false;
        const r = getRootIdentifierName(expr);
        if (!r) return false;
        if (responseDtoVars.has(r)) return true;
        // If function has NO transport call, a non-local-state parameter/local in a Contract/API validator
        // is a DTO parameter passed in for validation (e.g. `previewResult(v, inputRef)`).
        if (!hasTransportCall) return true;
        // In an async API function that performs an HTTP transport call (e.g. `get(runRef, signal)`),
        // only values derived from the transport response (or explicit response locals) are response DTOs!
        return false;
      }

      const signals = [];

      // Signal 1: Client-side pagination arithmetic / cursor protocol revalidation
      const hasMathCeilPage = /Math\.ceil\s*\(/.test(bodyTxt) && /(\.page\b|\.total\b|\.size\b|total_pages)/.test(bodyTxt);
      const hasPageEchoCompare =
        /(?:\bpage|\bp)\.number\s*(?:!==|===)\s*/.test(bodyTxt) ||
        /(?:\bpage|\bp)\.size\s*(?:!==|===)\s*/.test(bodyTxt) ||
        /(?:\bpage|\bp)\.total\s*(?:!==|===)\s*/.test(bodyTxt) ||
        /\btotal_pages\b/.test(bodyTxt) ||
        /(?:\bpage|\bp)\.has_more\b[\s\S]{0,160}next_cursor/.test(bodyTxt);

      if (hasMathCeilPage) signals.push('pagination_math_ceil_revalidation');
      if (hasPageEchoCompare) signals.push('pagination_echo_or_cursor_revalidation');

      // Signal 2: Origin-aware echo-field / same-process DTO structural revalidation (AST-based!)
      let hasEchoScopeCheck = false;
      let hasEchoRefCheck = false;
      let hasMetaSnapshotCompare = false;
      let hasMetaSourceCompare = false;
      const EXPECTED_RHS_RE = /^(?:planRef|ref|selected|runRef|data\.plan\.plan_ref|query\.|scope\.|input\.|original\.|kind\s*\+)/;

      walkOwnAst(fnNode.body, (n) => {
        if (ts.isCallExpression(n)) {
          const callee = unwrapParens(n.expression);
          if (ts.isIdentifier(callee) && (callee.text === 'same' || callee.text === 'equal')) {
            for (const arg of n.arguments) {
              const txt = arg.getText(sf);
              if (/\.(?:scope|time_scope|input|handling|source|risk|comparison_scope|target)\b/.test(txt)) {
                if (!isLocalStateOriginExpr(arg)) {
                  hasEchoScopeCheck = true;
                }
              }
            }
          }
        } else if (ts.isBinaryExpression(n) && (
          n.operatorToken.kind === ts.SyntaxKind.EqualsEqualsEqualsToken ||
          n.operatorToken.kind === ts.SyntaxKind.ExclamationEqualsEqualsToken
        )) {
          const sides = [[n.left, n.right], [n.right, n.left]];
          for (const [lhs, rhs] of sides) {
            const ul = unwrapParens(lhs);
            if (!ts.isPropertyAccessExpression(ul)) continue;
            const prop = ul.name.text;
            const ltxt = ul.getText(sf);
            const rtxt = unwrapParens(rhs).getText(sf);
            if (/\.meta\.snapshot_ref$/.test(ltxt) && isResponseDtoOriginExpr(ul)) {
              hasMetaSnapshotCompare = true;
            }
            if (/\.meta\.source$/.test(ltxt) && isResponseDtoOriginExpr(ul)) {
              hasMetaSourceCompare = true;
            }
            if (ECHO_IDENTITY_PROPS.has(prop) && EXPECTED_RHS_RE.test(rtxt)) {
              // Strictly distinguish backend response DTO field comparison vs local session/storage ownership check!
              if (isResponseDtoOriginExpr(ul)) {
                hasEchoRefCheck = true;
              }
            }
          }
        }
      });
      if (hasMetaSnapshotCompare && hasMetaSourceCompare) {
        hasEchoRefCheck = true;
      }

      const hasDeepArrayRowRevalidation =
        /\.every\s*\(\s*(?:ref48|token32|row\s*=>|conflictSegment)/.test(bodyTxt) &&
        /(?:task_refs|conflict_segments|resources|rows)/.test(bodyTxt);

      if (hasEchoScopeCheck) signals.push('echo_scope_or_input_revalidation');
      if (hasEchoRefCheck) signals.push('echo_identity_revalidation');
      if (hasDeepArrayRowRevalidation) signals.push('deep_dto_array_shape_revalidation');

      if (signals.length === 0) return;

      // Require that this helper either throws failure / calls check(...) OR is a boolean DTO predicate (`return object(...) && ...`)
      const isValidator =
        /\bthrow\s+failure\s*\(/.test(bodyTxt) ||
        /\bcheck(?:Result)?\s*\(/.test(bodyTxt) ||
        /return\s+object\s*\(/.test(bodyTxt) ||
        /return\s+[\s\S]{0,120}\b(?:same|equal)\s*\(/.test(bodyTxt);
      if (!isValidator) return;

      // Classify primary kind
      const subkind = (hasMathCeilPage || hasPageEchoCompare)
        ? 'pagination_revalidation'
        : (hasDeepArrayRowRevalidation ? 'dto_shape_and_echo_revalidation' : 'echo_field_revalidation');

      hits.push({
        rule: 'v5_js_redundant_dto_revalidation',
        motif: 'F',
        tier: 'evidence_packet',
        path: repoRel,
        line: startLine,
        end_line: endLine,
        symbol: fnName || `<anonymous>@L${startLine}`,
        subkind,
        signals,
        params: paramNames,
        bucket,
        detail: `前端契约/API 辅助函数 \`${fnName || 'anonymous'}\`（L${startLine}-L${endLine}）对同进程后端 DTO 执行客户端重算/回显核验（${signals.join(', ')}）`,
      });
    }

    function walk(n) {
      if (ts.isFunctionDeclaration(n) && n.name) {
        inspectFunction(n, n.name.text);
      } else if (ts.isMethodDeclaration(n)) {
        inspectFunction(n, getPropertyNameText(n.name));
      } else if (ts.isPropertyAssignment(n) && (ts.isArrowFunction(unwrapParens(n.initializer)) || ts.isFunctionExpression(unwrapParens(n.initializer)))) {
        inspectFunction(unwrapParens(n.initializer), getPropertyNameText(n.name));
      } else if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name) && n.initializer) {
        const init = unwrapParens(n.initializer);
        if (ts.isArrowFunction(init) || ts.isFunctionExpression(init)) {
          inspectFunction(init, n.name.text);
        }
      }
      ts.forEachChild(n, walk);
    }
    walk(sf);
  }

  return hits;
}

// =============================================================================
// PART 7: Frontend Endpoint Call & Field Access Map (for Part B!)
// =============================================================================
function normalizeUrlTemplate(raw) {
  if (!raw) return null;
  let u = raw.split('?')[0];
  u = u.replace(/\/+/g, '/');
  if (u.length > 1 && u.endsWith('/')) u = u.slice(0, -1);
  return u;
}

function extractFrontendEndpointsAndProps(program, checker, modules) {
  const frontendEndpoints = [];
  const frontendModuleImports = {};
  const frontendPerFilePropReads = {};
  const propReadCounts = new Map(); // propName -> { count, files: Set }
  const dynamicOpaqueParents = new Map(); // parentProp -> { files: Set, kinds: Set, samples: [] }

  function recordPropRead(propName, repoRel, filePropSet) {
    if (!propName || propName.length > 64) return;
    filePropSet.add(propName);
    if (!propReadCounts.has(propName)) propReadCounts.set(propName, { count: 0, files: new Set() });
    const entry = propReadCounts.get(propName);
    entry.count += 1;
    entry.files.add(repoRel);
  }

  function recordDynamicOpaque(parentName, repoRel, line, kind, fileOpaqueProps, fileOpaqueReasons) {
    if (!parentName) return;
    fileOpaqueProps.add(parentName);
    fileOpaqueReasons.push({ prop: parentName, line, kind });
    if (!dynamicOpaqueParents.has(parentName)) {
      dynamicOpaqueParents.set(parentName, { files: new Set(), kinds: new Set(), samples: [] });
    }
    const entry = dynamicOpaqueParents.get(parentName);
    entry.files.add(repoRel);
    entry.kinds.add(kind);
    if (entry.samples.length < 8) entry.samples.push(`${repoRel}:${line} (${kind})`);
  }

  function getChainLeafName(expr) {
    const e = unwrapParens(expr);
    if (!e) return null;
    if (ts.isPropertyAccessExpression(e)) return e.name.text;
    if (ts.isIdentifier(e)) return e.text;
    return null;
  }

  function cloneBodySpec(spec) {
    return {
      status: spec.status,
      keys: new Set(spec.keys),
      optionalKeys: new Set(spec.optionalKeys),
      exact: spec.exact,
    };
  }

  function mergeBodySpecsBranchUnion(a, b) {
    if (a.status !== 'known' || b.status !== 'known') {
      return { status: 'unknown', keys: new Set(), optionalKeys: new Set(), exact: false };
    }
    const keys = new Set();
    const optionalKeys = new Set();
    for (const k of a.keys) {
      if (b.keys.has(k)) keys.add(k);
      else optionalKeys.add(k);
    }
    for (const k of b.keys) {
      if (!keys.has(k)) optionalKeys.add(k);
    }
    for (const k of a.optionalKeys) if (!keys.has(k)) optionalKeys.add(k);
    for (const k of b.optionalKeys) if (!keys.has(k)) optionalKeys.add(k);
    return { status: 'known', keys, optionalKeys, exact: a.exact && b.exact };
  }

  // Helper: parse module imports -> local identifier -> { targetRepoRel, importedName }
  const moduleByRepoRel = new Map();
  for (const mod of modules.values()) moduleByRepoRel.set(mod.repoRel, mod);

  function resolveModuleImportTarget(fromAppRel, spec) {
    if (!spec || !spec.startsWith('.')) return null;
    const baseDir = path.posix.dirname(fromAppRel);
    const joined = path.posix.normalize(path.posix.join(baseDir, spec));
    const direct = toRepoRel(joined);
    if (moduleByRepoRel.has(direct)) return direct;
    for (const ext of ['.js', '.jsx']) {
      if (moduleByRepoRel.has(direct + ext)) return direct + ext;
    }
    return null;
  }

  function collectModuleImportsMap(mod) {
    const map = new Map(); // localName -> { targetRepoRel, importedName }
    for (const stmt of mod.sf.statements) {
      if (!ts.isImportDeclaration(stmt) || !stmt.importClause || !ts.isStringLiteral(stmt.moduleSpecifier)) continue;
      const targetRepoRel = resolveModuleImportTarget(mod.appRel, stmt.moduleSpecifier.text);
      if (!targetRepoRel) continue;
      if (stmt.importClause.name) {
        map.set(stmt.importClause.name.text, { targetRepoRel, importedName: 'default' });
      }
      if (stmt.importClause.namedBindings && ts.isNamedImports(stmt.importClause.namedBindings)) {
        for (const el of stmt.importClause.namedBindings.elements) {
          const importedName = el.propertyName ? el.propertyName.text : el.name.text;
          map.set(el.name.text, { targetRepoRel, importedName });
        }
      }
    }
    return map;
  }

  function collectConstStringArraysForFile(sf) {
    const arrs = new Map();
    function evalArr(expr) {
      const e = unwrapFreeze(expr);
      if (!e) return null;
      if (ts.isIdentifier(e) && arrs.has(e.text)) return arrs.get(e.text);
      if (ts.isArrayLiteralExpression(e)) {
        const out = [];
        for (const el of e.elements) {
          const s = getStringLiteralValue(el);
          if (s !== null) {
            out.push(s);
          } else if (ts.isSpreadElement(el)) {
            const sub = evalArr(el.expression);
            if (!sub) return null;
            out.push(...sub);
          } else {
            return null;
          }
        }
        return out;
      }
      if (
        ts.isCallExpression(e) &&
        ts.isPropertyAccessExpression(e.expression) &&
        e.expression.name.text === 'concat'
      ) {
        const base = evalArr(e.expression.expression);
        if (!base) return null;
        const out = [...base];
        for (const arg of e.arguments) {
          const s = getStringLiteralValue(arg);
          if (s !== null) out.push(s);
          else {
            const sub = evalArr(arg);
            if (!sub) return null;
            out.push(...sub);
          }
        }
        return out;
      }
      return null;
    }
    for (const stmt of sf.statements) {
      if (!ts.isVariableStatement(stmt)) continue;
      for (const decl of stmt.declarationList.declarations) {
        if (!ts.isIdentifier(decl.name) || !decl.initializer) continue;
        const arr = evalArr(decl.initializer);
        if (arr && arr.length > 0) arrs.set(decl.name.text, arr);
      }
    }
    return arrs;
  }

  // Pass 0: Collect exported validator/admitter functions that constrain top-level keys via `allowedKeys.includes(key)` (e.g. ActualGanttContract.scope)
  const exportedKeyGuardSpecs = new Map(); // `${repoRel}::${exportName}` -> BodySpec
  for (const mod of modules.values()) {
    const { sf, repoRel } = mod;
    const arrs = collectConstStringArraysForFile(sf);
    if (arrs.size === 0) continue;
    for (const stmt of sf.statements) {
      if (!ts.isFunctionDeclaration(stmt) || !stmt.name || !stmt.body) continue;
      const fnName = stmt.name.text;
      let guardedKeys = null;
      function scanGuard(n) {
        if (guardedKeys) return;
        if (
          ts.isCallExpression(n) &&
          ts.isPropertyAccessExpression(n.expression) &&
          n.expression.name.text === 'includes' &&
          ts.isIdentifier(n.expression.expression) &&
          arrs.has(n.expression.expression.text)
        ) {
          const arr = arrs.get(n.expression.expression.text);
          if (arr && arr.length > 0 && arr.every(k => /^[a-z][a-z0-9_]*$/.test(k))) {
            guardedKeys = arr;
          }
        }
        ts.forEachChild(n, scanGuard);
      }
      scanGuard(stmt.body);
      if (guardedKeys) {
        exportedKeyGuardSpecs.set(`${repoRel}::${fnName}`, {
          status: 'known',
          keys: new Set(),
          optionalKeys: new Set(guardedKeys),
          exact: true,
        });
      }
    }
  }

  // Pass 0.5: Collect observed object-property keys on destructured component props
  // (e.g. `FieldFilters({ scope })` reads/writes `scope.plan_ref`, `draft.query`, etc.)
  const JS_BUILTIN_PROPS = new Set([
    'length', 'map', 'filter', 'forEach', 'includes', 'slice', 'join', 'keys', 'values',
    'entries', 'hasOwnProperty', 'toString', 'valueOf', 'trim', 'split', 'replace',
    'startsWith', 'endsWith', 'push', 'pop', 'shift', 'unshift', 'find', 'some', 'every',
    'reduce', 'sort', 'concat', 'indexOf', 'flatMap', 'current',
  ]);
  const componentPropObservedKeys = new Map(); // `${repoRel}::${propName}` -> Set<string>
  for (const mod of modules.values()) {
    const { sf, repoRel } = mod;
    for (const stmt of sf.statements) {
      let fnNode = null;
      if (ts.isFunctionDeclaration(stmt) && stmt.name && stmt.body) fnNode = stmt;
      if (!fnNode || !fnNode.parameters || fnNode.parameters.length === 0) continue;
      const p0 = fnNode.parameters[0];
      if (!ts.isObjectBindingPattern(p0.name)) continue;
      const propVars = new Set();
      for (const el of p0.name.elements) {
        if (ts.isIdentifier(el.name)) propVars.add(el.name.text);
      }
      if (propVars.size === 0) continue;
      // Track `const [draft, setDraft] = React.useState(scope)` mirrors -> root prop name
      const aliasToProp = new Map();
      for (const pv of propVars) aliasToProp.set(pv, pv);
      function collectPropMirrors(n) {
        if (
          ts.isVariableDeclaration(n) &&
          ts.isArrayBindingPattern(n.name) &&
          n.initializer &&
          ts.isCallExpression(unwrapParens(n.initializer))
        ) {
          const call = unwrapParens(n.initializer);
          const isUseState =
            (ts.isIdentifier(call.expression) && call.expression.text === 'useState') ||
            (ts.isPropertyAccessExpression(call.expression) && call.expression.name.text === 'useState');
          if (isUseState && call.arguments.length >= 1) {
            let arg0 = unwrapParens(call.arguments[0]);
            if (ts.isArrowFunction(arg0) && arg0.body && !ts.isBlock(arg0.body)) {
              arg0 = unwrapParens(arg0.body);
            }
            if (ts.isIdentifier(arg0) && aliasToProp.has(arg0.text)) {
              const el0 = n.name.elements[0];
              if (el0 && ts.isBindingElement(el0) && ts.isIdentifier(el0.name)) {
                aliasToProp.set(el0.name.text, aliasToProp.get(arg0.text));
              }
            }
          }
        }
        ts.forEachChild(n, collectPropMirrors);
      }
      collectPropMirrors(fnNode.body);

      function collectObserved(n) {
        if (ts.isPropertyAccessExpression(n) && ts.isIdentifier(unwrapParens(n.expression))) {
          const recv = unwrapParens(n.expression).text;
          const rootProp = aliasToProp.get(recv);
          const propKey = n.name.text;
          if (rootProp && /^[a-z][a-z0-9_]*$/.test(propKey) && !JS_BUILTIN_PROPS.has(propKey)) {
            const k = `${repoRel}::${rootProp}`;
            if (!componentPropObservedKeys.has(k)) componentPropObservedKeys.set(k, new Set());
            componentPropObservedKeys.get(k).add(propKey);
          }
        }
        ts.forEachChild(n, collectObserved);
      }
      collectObserved(fnNode.body);
    }
  }

  // Pass 0.75: Collect JSX prop object-spec propagation across imported sibling components
  // (e.g. `FieldWorkspace` passes the same `effectiveScope` to `<FieldFilters scope={effectiveScope} />`
  // and `<FieldFiles scope={effectiveScope} />`, propagating the observed filter keys into `FieldFiles`!)
  const jsxPropBodySpecs = new Map(); // `${targetRepoRel}::${propName}` -> BodySpec
  for (const mod of modules.values()) {
    const { sf } = mod;
    const importMap = collectModuleImportsMap(mod);
    const varToJsxTargets = new Map(); // localVarName -> Array<{ targetRepoRel, propName }>
    function scanJsxAttrs(n) {
      if (ts.isJsxOpeningElement(n) || ts.isJsxSelfClosingElement(n)) {
        const tag = n.tagName;
        if (ts.isIdentifier(tag) && importMap.has(tag.text)) {
          const targetRepoRel = importMap.get(tag.text).targetRepoRel;
          for (const attr of n.attributes.properties) {
            if (
              ts.isJsxAttribute(attr) &&
              ts.isIdentifier(attr.name) &&
              attr.initializer &&
              ts.isJsxExpression(attr.initializer) &&
              attr.initializer.expression
            ) {
              const expr = unwrapParens(attr.initializer.expression);
              if (ts.isIdentifier(expr)) {
                const vname = expr.text;
                if (!varToJsxTargets.has(vname)) varToJsxTargets.set(vname, []);
                varToJsxTargets.get(vname).push({ targetRepoRel, propName: attr.name.text });
              }
            }
          }
        }
      }
      ts.forEachChild(n, scanJsxAttrs);
    }
    scanJsxAttrs(sf);

    for (const targets of varToJsxTargets.values()) {
      const observedUnion = new Set();
      for (const t of targets) {
        const obs = componentPropObservedKeys.get(`${t.targetRepoRel}::${t.propName}`);
        if (obs) obs.forEach(k => observedUnion.add(k));
      }
      if (observedUnion.size > 0) {
        const spec = { status: 'known', keys: new Set(), optionalKeys: new Set(observedUnion), exact: true };
        for (const t of targets) {
          const key = `${t.targetRepoRel}::${t.propName}`;
          if (!jsxPropBodySpecs.has(key)) jsxPropBodySpecs.set(key, cloneBodySpec(spec));
          else jsxPropBodySpecs.set(key, mergeBodySpecsBranchUnion(jsxPropBodySpecs.get(key), spec));
        }
      }
    }
  }

  // Pass 1: Inter-module caller argument propagation (object body keys & literal string values passed to API methods)
  // Keyed by `${targetRepoRel}::${methodName}` or `*::${methodName}` -> Map<paramIdx, BodySpec | Set<string>>
  const callerArgBodySpecs = new Map();
  const callerArgStrings = new Map();

  function recordCallerBodySpec(targetKey, paramIdx, spec) {
    if (!spec || spec.status !== 'known') return;
    if (!callerArgBodySpecs.has(targetKey)) callerArgBodySpecs.set(targetKey, new Map());
    const byIdx = callerArgBodySpecs.get(targetKey);
    if (!byIdx.has(paramIdx)) {
      byIdx.set(paramIdx, cloneBodySpec(spec));
    } else {
      byIdx.set(paramIdx, mergeBodySpecsBranchUnion(byIdx.get(paramIdx), spec));
    }
  }

  function recordCallerArgStrings(targetKey, paramIdx, values) {
    if (!values || values.length === 0) return;
    if (!callerArgStrings.has(targetKey)) callerArgStrings.set(targetKey, new Map());
    const byIdx = callerArgStrings.get(targetKey);
    if (!byIdx.has(paramIdx)) byIdx.set(paramIdx, new Set());
    const bucket = byIdx.get(paramIdx);
    values.forEach(v => bucket.add(v));
  }

  function collectEnhancedBindings(fnNode, sf) {
    const inits = new Map();
    const directProps = new Map();
    const nestedFns = new Map();
    const stateSetters = new Map(); // setterName -> stateVarName
    if (!fnNode || !fnNode.body) return { inits, directProps, nestedFns, stateSetters };

    function ensureDirect(name) {
      if (!directProps.has(name)) directProps.set(name, { required: new Set(), optional: new Set() });
      return directProps.get(name);
    }

    function walkScope(n, conditional) {
      if (n !== fnNode.body) {
        if (ts.isFunctionDeclaration(n) && n.name) {
          nestedFns.set(n.name.text, n);
          return;
        }
        if (ts.isFunctionExpression(n) || ts.isArrowFunction(n)) {
          return;
        }
      }
      if (ts.isVariableDeclaration(n) && n.initializer) {
        const init = unwrapParens(n.initializer);
        if (ts.isIdentifier(n.name)) {
          if (ts.isArrowFunction(init) || ts.isFunctionExpression(init)) {
            nestedFns.set(n.name.text, init);
          } else if (
            ts.isCallExpression(init) &&
            (
              (ts.isIdentifier(init.expression) && init.expression.text === 'useMemo') ||
              (ts.isPropertyAccessExpression(init.expression) && init.expression.name.text === 'useMemo')
            ) &&
            init.arguments.length >= 1
          ) {
            const cb = unwrapParens(init.arguments[0]);
            if (ts.isArrowFunction(cb) && cb.body && !ts.isBlock(cb.body)) {
              if (!inits.has(n.name.text)) inits.set(n.name.text, cb.body);
            }
          } else if (!inits.has(n.name.text)) {
            inits.set(n.name.text, n.initializer);
          }
        } else if (
          ts.isArrayBindingPattern(n.name) &&
          ts.isCallExpression(init) &&
          (
            (ts.isIdentifier(init.expression) && init.expression.text === 'useState') ||
            (ts.isPropertyAccessExpression(init.expression) && init.expression.name.text === 'useState')
          ) &&
          init.arguments.length >= 1
        ) {
          const el0 = n.name.elements[0];
          const el1 = n.name.elements[1];
          if (el0 && ts.isBindingElement(el0) && ts.isIdentifier(el0.name)) {
            let stateInit = unwrapParens(init.arguments[0]);
            if (ts.isArrowFunction(stateInit) && stateInit.body && !ts.isBlock(stateInit.body)) {
              stateInit = stateInit.body;
            }
            if (!inits.has(el0.name.text)) inits.set(el0.name.text, stateInit);
            if (el1 && ts.isBindingElement(el1) && ts.isIdentifier(el1.name)) {
              stateSetters.set(el1.name.text, el0.name.text);
            }
          }
        }
      }
      if (ts.isBinaryExpression(n) && n.operatorToken.kind === ts.SyntaxKind.EqualsToken && ts.isPropertyAccessExpression(n.left)) {
        const target = unwrapParens(n.left.expression);
        if (ts.isIdentifier(target)) {
          const bucket = conditional ? ensureDirect(target.text).optional : ensureDirect(target.text).required;
          bucket.add(n.left.name.text);
        }
      }
      // `for (const key of ['a', 'b']) { ... obj[key] = ... }`
      if (ts.isForOfStatement(n) && ts.isVariableDeclarationList(n.initializer)) {
        const decl = n.initializer.declarations[0];
        const iterVar = decl && ts.isIdentifier(decl.name) ? decl.name.text : null;
        const arrNode = unwrapFreeze(n.expression);
        if (iterVar && arrNode && ts.isArrayLiteralExpression(arrNode)) {
          const litKeys = arrNode.elements.map(getStringLiteralValue).filter(s => s !== null);
          if (litKeys.length > 0) {
            function scanLoopAssign(sub) {
              if (
                ts.isBinaryExpression(sub) &&
                sub.operatorToken.kind === ts.SyntaxKind.EqualsToken &&
                ts.isElementAccessExpression(sub.left)
              ) {
                const obj = unwrapParens(sub.left.expression);
                const idx = unwrapParens(sub.left.argumentExpression);
                if (ts.isIdentifier(obj) && ts.isIdentifier(idx) && idx.text === iterVar) {
                  const bucket = ensureDirect(obj.text).optional;
                  litKeys.forEach(k => bucket.add(k));
                }
              }
              ts.forEachChild(sub, scanLoopAssign);
            }
            scanLoopAssign(n.statement);
          }
        }
      }
      if (ts.isIfStatement(n)) {
        walkScope(n.thenStatement, true);
        if (n.elseStatement) walkScope(n.elseStatement, true);
        return;
      }
      ts.forEachChild(n, ch => walkScope(ch, conditional));
    }
    walkScope(fnNode.body, false);

    // Also scan setter calls (`setRequest({ ...request, snapshot_ref: ... })` or `setScope(C.scope(...))`) anywhere inside fnNode.body
    if (stateSetters.size > 0) {
      function scanSetters(n) {
        if (ts.isCallExpression(n) && ts.isIdentifier(n.expression) && stateSetters.has(n.expression.text) && n.arguments.length >= 1) {
          const stateName = stateSetters.get(n.expression.text);
          const arg0 = unwrapParens(n.arguments[0]);
          if (ts.isObjectLiteralExpression(arg0)) {
            const bucket = ensureDirect(stateName).optional;
            for (const prop of arg0.properties) {
              if (ts.isPropertyAssignment(prop) || ts.isShorthandPropertyAssignment(prop)) {
                const k = getPropertyNameText(prop.name);
                if (k) bucket.add(k);
              }
            }
          } else if (ts.isCallExpression(arg0) && ts.isPropertyAccessExpression(arg0.expression) && ts.isIdentifier(arg0.expression.expression)) {
            // Record `setScope(C.scope(...))` so caller-side extractor can pick up contract-allowed keys too
            const setterTarget = ensureDirect(stateName);
            if (!setterTarget.setterCalls) setterTarget.setterCalls = [];
            setterTarget.setterCalls.push(arg0);
          }
        }
        ts.forEachChild(n, scanSetters);
      }
      scanSetters(fnNode.body);
    }

    return { inits, directProps, nestedFns, stateSetters };
  }

  function extractObjectSpecGeneric(expr, localBindings, localFns, importMap, guards, paramBodySpecs, depth = 0, seenVars = new Set()) {
    const unknown = () => ({ status: 'unknown', keys: new Set(), optionalKeys: new Set(), exact: false });
    if (!expr || depth > 8) return unknown();
    const e = unwrapFreeze(expr);
    if (!e) return unknown();

    if (ts.isNewExpression(e) && ts.isIdentifier(e.expression) && e.expression.text === 'FormData') {
      return unknown();
    }

    if (ts.isConditionalExpression(e)) {
      if (guards && guards.length > 0) {
        const matched = guards.find(g => g.condNode && g.condText === e.condition.getText().replace(/\s+/g, ' ').trim());
        if (matched) {
          return extractObjectSpecGeneric(
            matched.truthy ? e.whenTrue : e.whenFalse,
            localBindings, localFns, importMap, guards, paramBodySpecs, depth + 1, seenVars
          );
        }
      }
      const t = extractObjectSpecGeneric(e.whenTrue, localBindings, localFns, importMap, guards, paramBodySpecs, depth + 1, seenVars);
      const f = extractObjectSpecGeneric(e.whenFalse, localBindings, localFns, importMap, guards, paramBodySpecs, depth + 1, seenVars);
      return mergeBodySpecsBranchUnion(t, f);
    }

    if (ts.isObjectLiteralExpression(e)) {
      const keys = new Set();
      const optionalKeys = new Set();
      let exact = true;
      for (const prop of e.properties) {
        if (ts.isPropertyAssignment(prop) || ts.isShorthandPropertyAssignment(prop) || ts.isMethodDeclaration(prop)) {
          const k = getPropertyNameText(prop.name);
          if (k) keys.add(k);
          else exact = false;
        } else if (ts.isSpreadAssignment(prop)) {
          const sub = extractObjectSpecGeneric(prop.expression, localBindings, localFns, importMap, guards, paramBodySpecs, depth + 1, seenVars);
          if (sub.status === 'known') {
            sub.keys.forEach(k => keys.add(k));
            sub.optionalKeys.forEach(k => { if (!keys.has(k)) optionalKeys.add(k); });
            if (!sub.exact) exact = false;
          } else {
            exact = false;
          }
        }
      }
      for (const k of keys) optionalKeys.delete(k);
      return { status: 'known', keys, optionalKeys, exact };
    }

    if (ts.isPropertyAccessExpression(e) && ts.isIdentifier(e.expression)) {
      const objName = e.expression.text;
      const propName = e.name.text;
      const keyTag = `prop:${objName}.${propName}`;
      if (!seenVars.has(keyTag) && localBindings && localBindings.inits.has(objName)) {
        const initExpr = unwrapParens(localBindings.inits.get(objName));
        if (ts.isCallExpression(initExpr) && ts.isIdentifier(initExpr.expression)) {
          const fnName = initExpr.expression.text;
          const callee = (localBindings.nestedFns && localBindings.nestedFns.get(fnName)) || (localFns && localFns.get(fnName));
          if (callee && callee.body) {
            const nextSeen = new Set(seenVars);
            nextSeen.add(keyTag);
            const subBindings = collectEnhancedBindings(callee);
            let retObj = null;
            if (!ts.isBlock(callee.body)) {
              retObj = unwrapParens(callee.body);
            } else {
              for (const st of callee.body.statements) {
                if (ts.isReturnStatement(st) && st.expression) retObj = unwrapParens(st.expression);
              }
            }
            if (retObj && ts.isObjectLiteralExpression(retObj)) {
              for (const prop of retObj.properties) {
                if (ts.isPropertyAssignment(prop) && getPropertyNameText(prop.name) === propName) {
                  return extractObjectSpecGeneric(prop.initializer, subBindings, localFns, importMap, [], null, depth + 1, new Set([keyTag]));
                }
                if (ts.isShorthandPropertyAssignment(prop) && prop.name.text === propName) {
                  return extractObjectSpecGeneric(prop.name, subBindings, localFns, importMap, [], null, depth + 1, new Set([keyTag]));
                }
              }
            }
          }
        }
      }
    }

    if (ts.isIdentifier(e)) {
      const name = e.text;
      if (seenVars.has(name)) return unknown();
      if (localBindings && localBindings.inits.has(name)) {
        const nextSeen = new Set(seenVars);
        nextSeen.add(name);
        let base = extractObjectSpecGeneric(localBindings.inits.get(name), localBindings, localFns, importMap, guards, paramBodySpecs, depth + 1, nextSeen);
        const extras = localBindings.directProps.get(name);
        if (base.status !== 'known') {
          if (extras && (extras.required.size > 0 || extras.optional.size > 0)) {
            base = { status: 'known', keys: new Set(), optionalKeys: new Set(), exact: false };
          } else {
            return base;
          }
        }
        if (extras) {
          extras.required.forEach(k => base.keys.add(k));
          extras.optional.forEach(k => { if (!base.keys.has(k)) base.optionalKeys.add(k); });
          if (extras.setterCalls) {
            for (const sc of extras.setterCalls) {
              const scSpec = extractObjectSpecGeneric(sc, localBindings, localFns, importMap, [], null, depth + 1, nextSeen);
              if (scSpec.status === 'known') {
                scSpec.keys.forEach(k => { if (!base.keys.has(k)) base.optionalKeys.add(k); });
                scSpec.optionalKeys.forEach(k => { if (!base.keys.has(k)) base.optionalKeys.add(k); });
              }
            }
          }
          for (const k of base.keys) base.optionalKeys.delete(k);
        }
        return base;
      }
      if (paramBodySpecs && paramBodySpecs.has(name)) {
        return cloneBodySpec(paramBodySpecs.get(name));
      }
      return unknown();
    }

    if (ts.isCallExpression(e)) {
      // Check imported key-guard helper like `C.scope(scope)` -> ActualGanttContract.scope
      if (ts.isPropertyAccessExpression(e.expression) && ts.isIdentifier(e.expression.expression) && importMap) {
        const imp = importMap.get(e.expression.expression.text);
        if (imp) {
          const guardKey = `${imp.targetRepoRel}::${e.expression.name.text}`;
          if (exportedKeyGuardSpecs.has(guardKey)) {
            return cloneBodySpec(exportedKeyGuardSpecs.get(guardKey));
          }
        }
      }
      if (ts.isIdentifier(e.expression)) {
        const fnName = e.expression.text;
        const callee = (localBindings && localBindings.nestedFns && localBindings.nestedFns.get(fnName)) || (localFns && localFns.get(fnName));
        if (callee && callee.body && !seenVars.has('fn:' + fnName)) {
          const nextSeen = new Set(seenVars);
          nextSeen.add('fn:' + fnName);
          const subBindings = collectEnhancedBindings(callee);
          if (!ts.isBlock(callee.body)) {
            return extractObjectSpecGeneric(callee.body, subBindings, localFns, importMap, [], null, depth + 1, nextSeen);
          }
          const returns = [];
          function findReturns(n) {
            if (n !== callee.body && (ts.isFunctionDeclaration(n) || ts.isFunctionExpression(n) || ts.isArrowFunction(n))) return;
            if (ts.isReturnStatement(n) && n.expression) returns.push(n.expression);
            ts.forEachChild(n, findReturns);
          }
          findReturns(callee.body);
          if (returns.length === 0) return unknown();
          let acc = extractObjectSpecGeneric(returns[0], subBindings, localFns, importMap, [], null, depth + 1, nextSeen);
          for (let i = 1; i < returns.length; i += 1) {
            acc = mergeBodySpecsBranchUnion(acc, extractObjectSpecGeneric(returns[i], subBindings, localFns, importMap, [], null, depth + 1, nextSeen));
          }
          return acc;
        }
      }
    }

    return unknown();
  }

  for (const mod of modules.values()) {
    const { sf } = mod;
    const importMap = collectModuleImportsMap(mod);
    const topFns = new Map();
    for (const stmt of sf.statements) {
      if (ts.isFunctionDeclaration(stmt) && stmt.name) topFns.set(stmt.name.text, stmt);
      else if (ts.isVariableStatement(stmt)) {
        for (const decl of stmt.declarationList.declarations) {
          if (ts.isIdentifier(decl.name) && decl.initializer) {
            const init = unwrapParens(decl.initializer);
            if (ts.isArrowFunction(init) || ts.isFunctionExpression(init)) topFns.set(decl.name.text, init);
          }
        }
      }
    }

    // Collect string literals passed to local/nested functions (e.g. `run('template')`, `run('export')`)
    const localCallArgStrings = new Map(); // fnName -> Map<paramIdx, Set<string>>
    function scanLocalCalls(n) {
      if (ts.isCallExpression(n) && ts.isIdentifier(n.expression)) {
        const fname = n.expression.text;
        n.arguments.forEach((arg, idx) => {
          const s = getStringLiteralValue(arg);
          if (s !== null) {
            if (!localCallArgStrings.has(fname)) localCallArgStrings.set(fname, new Map());
            const m = localCallArgStrings.get(fname);
            if (!m.has(idx)) m.set(idx, new Set());
            m.get(idx).add(s);
          }
        });
      }
      ts.forEachChild(n, scanLocalCalls);
    }
    scanLocalCalls(sf);

    // Scan calls inside each top-level function to propagate object body specs & string arg domains to imported API methods
    function scanCallerFn(fnNode, fnName, outerBindings, excludedByVar) {
      const bindings = collectEnhancedBindings(fnNode, sf);
      // Bind destructured JSX component props resolved in Pass 0.75 (e.g. `FieldFiles({ scope })`)
      const jsxParamBodySpecs = new Map();
      if (fnNode.parameters && fnNode.parameters.length > 0 && ts.isObjectBindingPattern(fnNode.parameters[0].name)) {
        for (const el of fnNode.parameters[0].name.elements) {
          if (ts.isIdentifier(el.name)) {
            const propName = el.propertyName ? getPropertyNameText(el.propertyName) : el.name.text;
            const spec = propName ? jsxPropBodySpecs.get(`${mod.repoRel}::${propName}`) : null;
            if (spec) jsxParamBodySpecs.set(el.name.text, spec);
          }
        }
      }
      // Merge outer bindings if nested function references outer component state (`originalScope`, `exportOptions`, etc.)
      if (outerBindings) {
        for (const [k, v] of outerBindings.inits.entries()) {
          if (!bindings.inits.has(k)) bindings.inits.set(k, v);
        }
        for (const [k, v] of outerBindings.directProps.entries()) {
          if (!bindings.directProps.has(k)) bindings.directProps.set(k, v);
        }
        for (const [k, v] of outerBindings.nestedFns.entries()) {
          if (!bindings.nestedFns.has(k)) bindings.nestedFns.set(k, v);
        }
        if (outerBindings.jsxParamBodySpecs) {
          for (const [k, v] of outerBindings.jsxParamBodySpecs.entries()) {
            if (!jsxParamBodySpecs.has(k)) jsxParamBodySpecs.set(k, v);
          }
        }
      }
      bindings.jsxParamBodySpecs = jsxParamBodySpecs;
      const fnParams = (fnNode.parameters || []).map(p => (ts.isIdentifier(p.name) ? p.name.text : null));

      function extractEqCheck(condExpr) {
        const c = unwrapParens(condExpr);
        if (
          ts.isBinaryExpression(c) &&
          (c.operatorToken.kind === ts.SyntaxKind.EqualsEqualsEqualsToken || c.operatorToken.kind === ts.SyntaxKind.EqualsEqualsToken)
        ) {
          const l = unwrapParens(c.left), r = unwrapParens(c.right);
          if (ts.isIdentifier(l)) {
            const s = getStringLiteralValue(r);
            if (s !== null) return { varName: l.text, val: s };
          }
          if (ts.isIdentifier(r)) {
            const s = getStringLiteralValue(l);
            if (s !== null) return { varName: r.text, val: s };
          }
        }
        return null;
      }

      function walkBody(n, excluded) {
        if (n !== fnNode.body) {
          if (ts.isFunctionDeclaration(n) && n.name) {
            scanCallerFn(n, n.name.text, bindings, excluded);
            return;
          }
          if (ts.isArrowFunction(n) || ts.isFunctionExpression(n)) {
            // Walk inside callback arrow functions (including expression-body callbacks like `snap => FieldAPI.download(...)`)
            if (n.body) {
              if (ts.isBlock(n.body)) ts.forEachChild(n.body, ch => walkBody(ch, excluded));
              else walkBody(n.body, excluded);
            }
            return;
          }
        }
        if (ts.isIfStatement(n)) {
          const eq = extractEqCheck(n.expression);
          walkBody(n.thenStatement, excluded);
          if (n.elseStatement) {
            const nextExcluded = new Map(excluded);
            if (eq) {
              const prev = nextExcluded.get(eq.varName) || new Set();
              const nextSet = new Set(prev);
              nextSet.add(eq.val);
              nextExcluded.set(eq.varName, nextSet);
            }
            walkBody(n.elseStatement, nextExcluded);
          }
          return;
        }
        if (ts.isCallExpression(n) && ts.isPropertyAccessExpression(n.expression)) {
          const methodName = n.expression.name.text;
          const recv = unwrapParens(n.expression.expression);
          const targetKeys = [];
          if (ts.isIdentifier(recv) && importMap.has(recv.text)) {
            const imp = importMap.get(recv.text);
            targetKeys.push(`${imp.targetRepoRel}::${methodName}`);
          } else if (methodName === 'facets' || methodName === 'facetSelection') {
            targetKeys.push(`*::${methodName}`);
          }
          if (targetKeys.length > 0) {
            n.arguments.forEach((arg, idx) => {
              // 1) Object body spec
              const spec = extractObjectSpecGeneric(arg, bindings, topFns, importMap, [], jsxParamBodySpecs, 0, new Set());
              if (spec.status === 'known' && (spec.keys.size > 0 || spec.optionalKeys.size > 0)) {
                for (const tk of targetKeys) recordCallerBodySpec(tk, idx, spec);
              }
              // 2) String literal / narrowed param values
              const lit = getStringLiteralValue(arg);
              if (lit !== null) {
                for (const tk of targetKeys) recordCallerArgStrings(tk, idx, [lit]);
              } else if (ts.isIdentifier(unwrapParens(arg))) {
                const argName = unwrapParens(arg).text;
                const pIdx = fnParams.indexOf(argName);
                if (pIdx >= 0 && fnName && localCallArgStrings.has(fnName)) {
                  const rawVals = localCallArgStrings.get(fnName).get(pIdx);
                  if (rawVals && rawVals.size > 0) {
                    const excl = excluded.get(argName) || new Set();
                    const filtered = Array.from(rawVals).filter(v => !excl.has(v)).sort();
                    if (filtered.length > 0) {
                      for (const tk of targetKeys) recordCallerArgStrings(tk, idx, filtered);
                    }
                  }
                }
              }
            });
          }
        }
        ts.forEachChild(n, ch => walkBody(ch, excluded));
      }
      if (fnNode.body) walkBody(fnNode.body, excludedByVar || new Map());
    }

    for (const [fname, fnode] of topFns.entries()) {
      scanCallerFn(fnode, fname, null, new Map());
    }
  }

  for (const mod of modules.values()) {
    const { sf, repoRel } = mod;
    frontendModuleImports[repoRel] = Array.from(mod.importsFrom).sort();

    // 1. Collect per-file string constants, relative-path API receivers, export aliases, and local scope-builder functions
    const constStrings = new Map(); // varName -> string
    const constStringArrays = new Map(); // varName -> string[]
    const constStringSets = new Map(); // varName -> string[] (e.g. `const kinds = new Set(['material', ...])`)
    const constObjectKeys = new Map(); // varName -> string[]
    const relativeApiReceivers = new Set(); // e.g. `const api = APSResourceAPI.forNamespace('execution')`
    const fnExportAliases = new Map(); // localFnName -> Set<exportedMethodName>
    const scopeFnInfo = new Map(); // fnName -> { keys: Set, deletedKeys: Set, callsHelpers: Set, enums: Map<param, Set<val>>, conditionalBranches: [] }

    function addExportAlias(localName, exportedName) {
      if (!localName || !exportedName) return;
      if (!fnExportAliases.has(localName)) fnExportAliases.set(localName, new Set());
      fnExportAliases.get(localName).add(exportedName);
    }

    for (const stmt of sf.statements) {
      if (ts.isExportDeclaration(stmt) && stmt.exportClause && ts.isNamedExports(stmt.exportClause)) {
        for (const el of stmt.exportClause.elements) {
          const localName = el.propertyName ? el.propertyName.text : el.name.text;
          addExportAlias(localName, el.name.text);
        }
      }
      if (ts.isVariableStatement(stmt)) {
        for (const decl of stmt.declarationList.declarations) {
          if (!ts.isIdentifier(decl.name) || !decl.initializer) continue;
          const init = unwrapFreeze(decl.initializer);
          if (
            ts.isCallExpression(init) &&
            (
              (ts.isPropertyAccessExpression(init.expression) && init.expression.name.text === 'forNamespace') ||
              (ts.isIdentifier(init.expression) && init.expression.text === 'forNamespace')
            )
          ) {
            relativeApiReceivers.add(decl.name.text);
          }
          if (ts.isObjectLiteralExpression(init)) {
            for (const prop of init.properties) {
              if (ts.isPropertyAssignment(prop) && ts.isIdentifier(unwrapParens(prop.initializer))) {
                const pubName = getPropertyNameText(prop.name);
                if (pubName) addExportAlias(unwrapParens(prop.initializer).text, pubName);
              } else if (ts.isShorthandPropertyAssignment(prop)) {
                addExportAlias(prop.name.text, prop.name.text);
              }
            }
          }
          const s = getStringLiteralValue(init);
          if (s !== null) {
            constStrings.set(decl.name.text, s);
          } else if (ts.isBinaryExpression(init) && init.operatorToken.kind === ts.SyntaxKind.PlusToken) {
            // Handle `const ROOT = '/api/workbench/v1', BASE = ROOT + '/trial';`
            const evalConstConcat = expr => {
              const e = unwrapParens(expr);
              const lit = getStringLiteralValue(e);
              if (lit !== null) return lit;
              if (ts.isIdentifier(e) && constStrings.has(e.text)) return constStrings.get(e.text);
              if (ts.isBinaryExpression(e) && e.operatorToken.kind === ts.SyntaxKind.PlusToken) {
                const l = evalConstConcat(e.left), r = evalConstConcat(e.right);
                if (l !== null && r !== null) return l + r;
              }
              return null;
            };
            const joined = evalConstConcat(init);
            if (joined !== null) constStrings.set(decl.name.text, joined);
          } else if (ts.isArrayLiteralExpression(init)) {
            const arr = [];
            let allStr = true;
            for (const el of init.elements) {
              const es = getStringLiteralValue(el);
              if (es === null) { allStr = false; break; }
              arr.push(es);
            }
            if (allStr && arr.length > 0) constStringArrays.set(decl.name.text, arr);
          } else if (
            ts.isNewExpression(init) &&
            ts.isIdentifier(init.expression) &&
            init.expression.text === 'Set' &&
            init.arguments &&
            init.arguments.length === 1 &&
            ts.isArrayLiteralExpression(unwrapFreeze(init.arguments[0]))
          ) {
            const arrNode = unwrapFreeze(init.arguments[0]);
            const arr = [];
            let allStr = true;
            for (const el of arrNode.elements) {
              const es = getStringLiteralValue(el);
              if (es === null) { allStr = false; break; }
              arr.push(es);
            }
            if (allStr && arr.length > 0) constStringSets.set(decl.name.text, arr);
          } else if (ts.isObjectLiteralExpression(init)) {
            const keys = [];
            for (const prop of init.properties) {
              const k = (ts.isPropertyAssignment(prop) || ts.isShorthandPropertyAssignment(prop)) ? getPropertyNameText(prop.name) : null;
              if (k) keys.push(k);
            }
            if (keys.length > 0) constObjectKeys.set(decl.name.text, keys);
          }
        }
      }
    }

    function normalizeCondText(expr) {
      return unwrapParens(expr).getText(sf).replace(/\s+/g, ' ').trim();
    }

    function mergeBranchGuards(leftGuards, rightGuards) {
      const merged = new Map();
      for (const g of leftGuards) merged.set(g.condText, g.truthy);
      for (const g of rightGuards) {
        if (merged.has(g.condText) && merged.get(g.condText) !== g.truthy) return null;
        merged.set(g.condText, g.truthy);
      }
      return Array.from(merged.entries()).map(([condText, truthy]) => ({ condText, truthy }));
    }

    function mergeParamDomains(a, b) {
      if (!a && !b) return null;
      return { ...(a || {}), ...(b || {}) };
    }

    function evalUrlBranches(expr, extraBindings = new Map(), depth = 0, localBindings = null, seenVars = new Set()) {
      if (!expr || depth > 8) return [{ url: '<PARAM>', guards: [], paramDomains: null }];
      const e = unwrapParens(expr);

      const lit = getStringLiteralValue(e);
      if (lit !== null) return [{ url: lit, guards: [], paramDomains: null }];

      if (ts.isIdentifier(e)) {
        if (extraBindings.has(e.text)) {
          return extraBindings.get(e.text).map(u => (typeof u === 'string' ? { url: u, guards: [], paramDomains: null } : u));
        }
        if (localBindings && localBindings.inits.has(e.text) && !seenVars.has(e.text)) {
          const nextSeen = new Set(seenVars);
          nextSeen.add(e.text);
          return evalUrlBranches(localBindings.inits.get(e.text), extraBindings, depth + 1, localBindings, nextSeen);
        }
        if (constStrings.has(e.text)) return [{ url: constStrings.get(e.text), guards: [], paramDomains: null }];
        return [{ url: '<PARAM>', guards: [], paramDomains: null }];
      }

      if (ts.isTemplateExpression(e)) {
        let acc = [{ url: e.head.text, guards: [], paramDomains: null }];
        for (const span of e.templateSpans) {
          const vals = evalUrlBranches(span.expression, extraBindings, depth + 1, localBindings, seenVars);
          const next = [];
          for (const a of acc) {
            for (const v of vals) {
              const guards = mergeBranchGuards(a.guards, v.guards);
              if (guards !== null) {
                next.push({ url: a.url + v.url + span.literal.text, guards, paramDomains: mergeParamDomains(a.paramDomains, v.paramDomains) });
              }
            }
          }
          acc = next.slice(0, 12);
        }
        return acc;
      }

      if (ts.isBinaryExpression(e) && e.operatorToken.kind === ts.SyntaxKind.PlusToken) {
        const lefts = evalUrlBranches(e.left, extraBindings, depth + 1, localBindings, seenVars);
        const rights = evalUrlBranches(e.right, extraBindings, depth + 1, localBindings, seenVars);
        const out = [];
        for (const l of lefts) {
          for (const r of rights) {
            const guards = mergeBranchGuards(l.guards, r.guards);
            if (guards !== null) out.push({ url: l.url + r.url, guards, paramDomains: mergeParamDomains(l.paramDomains, r.paramDomains) });
          }
        }
        return out.slice(0, 16);
      }

      if (ts.isConditionalExpression(e)) {
        const condText = normalizeCondText(e.condition);
        const t = evalUrlBranches(e.whenTrue, extraBindings, depth + 1, localBindings, seenVars)
          .map(b => ({ url: b.url, guards: mergeBranchGuards(b.guards, [{ condText, truthy: true }]), paramDomains: b.paramDomains || null }))
          .filter(b => b.guards !== null);
        const f = evalUrlBranches(e.whenFalse, extraBindings, depth + 1, localBindings, seenVars)
          .map(b => ({ url: b.url, guards: mergeBranchGuards(b.guards, [{ condText, truthy: false }]), paramDomains: b.paramDomains || null }))
          .filter(b => b.guards !== null);
        return [...t, ...f].slice(0, 16);
      }

      if (ts.isCallExpression(e)) {
        const callee = ts.isIdentifier(e.expression) ? e.expression.text : null;
        if (callee === 'absolute' && e.arguments.length >= 1) {
          const inner = evalUrlBranches(e.arguments[0], extraBindings, depth + 1, localBindings, seenVars);
          const prefix = constStrings.get('prefix') || '/api/workbench/v1/';
          return inner.map(b => ({ url: b.url.startsWith('/') ? b.url : prefix + b.url, guards: b.guards, paramDomains: b.paramDomains || null }));
        }
        if (callee === 'resource' && e.arguments.length >= 1) {
          const kindVals = evalUrlBranches(e.arguments[0], extraBindings, depth + 1, localBindings, seenVars);
          const hasRef = e.arguments.length >= 2;
          const prefix = constStrings.get('prefix') || '/api/workbench/v1/';
          const kindsDomain = constStringSets.has('kinds') ? constStringSets.get('kinds').slice().sort() : null;
          return kindVals.map(b => {
            const url = prefix + 'entities/' + b.url + (hasRef ? '/<PARAM>' : '');
            const dom = (b.url === '<PARAM>' && kindsDomain) ? { '4': kindsDomain } : (b.paramDomains || null);
            return { url, guards: b.guards, paramDomains: dom };
          });
        }
        if (callee && localFns.has(callee)) {
          const fnNode = localFns.get(callee);
          let retExpr = null;
          if (fnNode && fnNode.body) {
            if (!ts.isBlock(fnNode.body)) {
              retExpr = fnNode.body;
            } else if (fnNode.body.statements.length === 1 && ts.isReturnStatement(fnNode.body.statements[0])) {
              retExpr = fnNode.body.statements[0].expression;
            }
          }
          if (retExpr) {
            const subBindings = new Map(extraBindings);
            fnNode.parameters.forEach((p, idx) => {
              if (ts.isIdentifier(p.name)) {
                subBindings.set(
                  p.name.text,
                  e.arguments[idx] ? evalUrlBranches(e.arguments[idx], extraBindings, depth + 1, localBindings, seenVars) : [{ url: '<PARAM>', guards: [] }]
                );
              }
            });
            return evalUrlBranches(retExpr, subBindings, depth + 1, null, new Set());
          }
        }
      }

      return [{ url: '<PARAM>', guards: [] }];
    }

    function findDownloadBodyArg(args) {
      for (const idx of [2, 3]) {
        if (!args[idx]) continue;
        const opt = unwrapParens(args[idx]);
        if (!ts.isObjectLiteralExpression(opt)) continue;
        for (const prop of opt.properties) {
          if (ts.isPropertyAssignment(prop) && getPropertyNameText(prop.name) === 'body') {
            return prop.initializer;
          }
          if (ts.isShorthandPropertyAssignment(prop) && prop.name.text === 'body') {
            return prop.name;
          }
        }
      }
      return null;
    }

    function collectLocalVarBindings(fnNode) {
      const inits = new Map(); // varName -> initializer expr
      const directProps = new Map(); // varName -> { required: Set<string>, optional: Set<string> }
      if (!fnNode || !fnNode.body) return { inits, directProps };
      function walkScope(n, conditional) {
        if (n !== fnNode.body && (ts.isFunctionDeclaration(n) || ts.isFunctionExpression(n) || ts.isArrowFunction(n))) {
          return;
        }
        if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name) && n.initializer && !inits.has(n.name.text)) {
          inits.set(n.name.text, n.initializer);
        }
        if (ts.isBinaryExpression(n) && n.operatorToken.kind === ts.SyntaxKind.EqualsToken && ts.isPropertyAccessExpression(n.left)) {
          const target = unwrapParens(n.left.expression);
          if (ts.isIdentifier(target)) {
            const name = target.text;
            if (!directProps.has(name)) directProps.set(name, { required: new Set(), optional: new Set() });
            const bucket = conditional ? directProps.get(name).optional : directProps.get(name).required;
            bucket.add(n.left.name.text);
          }
        }
        if (ts.isIfStatement(n)) {
          walkScope(n.thenStatement, true);
          if (n.elseStatement) walkScope(n.elseStatement, true);
          return;
        }
        ts.forEachChild(n, ch => walkScope(ch, conditional));
      }
      walkScope(fnNode.body, false);
      return { inits, directProps };
    }

    function lookupGuard(guards, condExpr) {
      if (!guards || guards.length === 0) return null;
      const condText = normalizeCondText(condExpr);
      for (const g of guards) {
        if (g.condText === condText) return g.truthy;
      }
      return null;
    }

    function resolveCallerParamBindings(curFn) {
      const paramBodySpecs = new Map();
      const paramUrlStrings = new Map();
      if (!curFn || !curFn.node || !curFn.node.parameters) return { paramBodySpecs, paramUrlStrings };
      const namesToCheck = new Set([curFn.name]);
      const aliases = fnExportAliases.get(curFn.name);
      if (aliases) aliases.forEach(a => namesToCheck.add(a));
      const candidateKeys = [];
      for (const nm of namesToCheck) {
        candidateKeys.push(`${repoRel}::${nm}`);
      }
      for (const nm of namesToCheck) {
        candidateKeys.push(`*::${nm}`);
      }
      const params = curFn.node.parameters.map(p => (ts.isIdentifier(p.name) ? p.name.text : null));
      for (const tk of candidateKeys) {
        const bodyByIdx = callerArgBodySpecs.get(tk);
        if (bodyByIdx) {
          for (const [idx, spec] of bodyByIdx.entries()) {
            const pName = params[idx];
            if (pName && !paramBodySpecs.has(pName)) {
              paramBodySpecs.set(pName, spec);
            }
          }
        }
        const strByIdx = callerArgStrings.get(tk);
        if (strByIdx) {
          for (const [idx, vals] of strByIdx.entries()) {
            const pName = params[idx];
            if (pName && !paramUrlStrings.has(pName)) {
              paramUrlStrings.set(pName, Array.from(vals).sort());
            }
          }
        }
      }
      return { paramBodySpecs, paramUrlStrings };
    }

    function extractTopLevelBodySpec(expr, localBindings, guards, depth = 0, seenVars = new Set(), paramBodySpecs = null) {
      const unknown = () => ({ status: 'unknown', keys: new Set(), optionalKeys: new Set(), exact: false });
      if (!expr || depth > 8) return unknown();
      const e = unwrapFreeze(expr);
      if (!e) return unknown();

      if (ts.isNewExpression(e) && ts.isIdentifier(e.expression) && e.expression.text === 'FormData') {
        return unknown();
      }

      if (ts.isConditionalExpression(e)) {
        const matchedTruth = lookupGuard(guards, e.condition);
        if (matchedTruth === true) {
          return extractTopLevelBodySpec(e.whenTrue, localBindings, guards, depth + 1, seenVars, paramBodySpecs);
        }
        if (matchedTruth === false) {
          return extractTopLevelBodySpec(e.whenFalse, localBindings, guards, depth + 1, seenVars, paramBodySpecs);
        }
        const t = extractTopLevelBodySpec(e.whenTrue, localBindings, guards, depth + 1, seenVars, paramBodySpecs);
        const f = extractTopLevelBodySpec(e.whenFalse, localBindings, guards, depth + 1, seenVars, paramBodySpecs);
        return mergeBodySpecsBranchUnion(t, f);
      }

      if (ts.isObjectLiteralExpression(e)) {
        const keys = new Set();
        const optionalKeys = new Set();
        let exact = true;
        for (const prop of e.properties) {
          if (ts.isPropertyAssignment(prop) || ts.isShorthandPropertyAssignment(prop) || ts.isMethodDeclaration(prop)) {
            const k = getPropertyNameText(prop.name);
            if (k) keys.add(k);
            else exact = false;
          } else if (ts.isSpreadAssignment(prop)) {
            const sub = extractTopLevelBodySpec(prop.expression, localBindings, guards, depth + 1, seenVars, paramBodySpecs);
            if (sub.status === 'known') {
              sub.keys.forEach(k => keys.add(k));
              sub.optionalKeys.forEach(k => { if (!keys.has(k)) optionalKeys.add(k); });
              if (!sub.exact) exact = false;
            } else {
              exact = false;
            }
          }
        }
        for (const k of keys) optionalKeys.delete(k);
        return { status: 'known', keys, optionalKeys, exact };
      }

      if (ts.isIdentifier(e)) {
        const name = e.text;
        if (seenVars.has(name)) return unknown();
        if (localBindings && localBindings.inits.has(name)) {
          const nextSeen = new Set(seenVars);
          nextSeen.add(name);
          const base = extractTopLevelBodySpec(localBindings.inits.get(name), localBindings, guards, depth + 1, nextSeen, paramBodySpecs);
          if (base.status !== 'known') return base;
          const extras = localBindings.directProps.get(name);
          if (extras) {
            extras.required.forEach(k => base.keys.add(k));
            extras.optional.forEach(k => { if (!base.keys.has(k)) base.optionalKeys.add(k); });
            for (const k of base.keys) base.optionalKeys.delete(k);
          }
          return base;
        }
        if (paramBodySpecs && paramBodySpecs.has(name)) {
          return cloneBodySpec(paramBodySpecs.get(name));
        }
        return unknown();
      }

      if (ts.isCallExpression(e) && ts.isIdentifier(e.expression) && localFns.has(e.expression.text)) {
        const fnName = e.expression.text;
        if (seenVars.has('fn:' + fnName)) return unknown();
        const callee = localFns.get(fnName);
        if (!callee || !callee.body) return unknown();
        const nextSeen = new Set(seenVars);
        nextSeen.add('fn:' + fnName);
        const subBindings = collectLocalVarBindings(callee);
        if (!ts.isBlock(callee.body)) {
          return extractTopLevelBodySpec(callee.body, subBindings, [], depth + 1, nextSeen, null);
        }
        const returns = [];
        function findReturns(n) {
          if (n !== callee.body && (ts.isFunctionDeclaration(n) || ts.isFunctionExpression(n) || ts.isArrowFunction(n))) return;
          if (ts.isReturnStatement(n) && n.expression) returns.push(n.expression);
          ts.forEachChild(n, findReturns);
        }
        findReturns(callee.body);
        if (returns.length === 0) return unknown();
        let acc = extractTopLevelBodySpec(returns[0], subBindings, [], depth + 1, nextSeen, null);
        for (let i = 1; i < returns.length; i += 1) {
          acc = mergeBodySpecsBranchUnion(acc, extractTopLevelBodySpec(returns[i], subBindings, [], depth + 1, nextSeen, null));
        }
        return acc;
      }

      return unknown();
    }

    // Helper: analyze a function body to extract query/body parameter keys & enum constraints
    function extractParamsFromFn(fnNode) {
      const keys = new Set();
      const deletedKeys = new Set();
      const callsHelpers = new Set();
      const enums = new Map(); // paramName -> Set<string>

      function collectArrayLiterals(node) {
        const e = unwrapFreeze(node);
        if (!e) return [];
        if (ts.isIdentifier(e) && constStringArrays.has(e.text)) return constStringArrays.get(e.text);
        if (ts.isArrayLiteralExpression(e)) {
          const out = [];
          for (const el of e.elements) {
            const s = getStringLiteralValue(el);
            if (s !== null) out.push(s);
            else if (ts.isSpreadElement(el)) {
              const sub = unwrapParens(el.expression);
              if (ts.isConditionalExpression(sub)) {
                out.push(...collectArrayLiterals(sub.whenTrue), ...collectArrayLiterals(sub.whenFalse));
              } else if (ts.isCallExpression(sub) && sub.expression.getText(sf) === 'Object.keys' && sub.arguments.length === 1) {
                const arg0 = unwrapParens(sub.arguments[0]);
                if (ts.isIdentifier(arg0) && constObjectKeys.has(arg0.text)) out.push(...constObjectKeys.get(arg0.text));
              } else {
                out.push(...collectArrayLiterals(sub));
              }
            }
          }
          return out;
        }
        if (ts.isConditionalExpression(e)) {
          return [...collectArrayLiterals(e.whenTrue), ...collectArrayLiterals(e.whenFalse)];
        }
        return [];
      }

      function walkFn(n) {
        // Object literal assigned to `value`, `q`, `query`, `args`, `body`, or returned directly
        if (ts.isObjectLiteralExpression(n)) {
          for (const prop of n.properties) {
            if (ts.isPropertyAssignment(prop) || ts.isShorthandPropertyAssignment(prop)) {
              const k = getPropertyNameText(prop.name);
              if (k && /^[a-z][a-z0-9_]*$/.test(k)) keys.add(k);
            } else if (ts.isSpreadAssignment(prop)) {
              const se = unwrapParens(prop.expression);
              if (ts.isCallExpression(se) && ts.isIdentifier(se.expression)) {
                callsHelpers.add(se.expression.text);
              } else if (ts.isConditionalExpression(se)) {
                // `...(cond ? { k: v } : {})` handled when visiting child object literals
              }
            }
          }
        }
        // `parameters(scope, ['k1', 'k2'])`
        if (ts.isCallExpression(n) && ts.isIdentifier(n.expression) && n.expression.text === 'parameters' && n.arguments.length >= 2) {
          for (const k of collectArrayLiterals(n.arguments[1])) keys.add(k);
        }
        // `['k1', 'k2'].forEach(...)` or `queryKeys.forEach(...)` or `keys.push(...)`
        if (ts.isCallExpression(n) && ts.isPropertyAccessExpression(n.expression)) {
          const m = n.expression.name.text;
          if (m === 'forEach') {
            for (const k of collectArrayLiterals(n.expression.expression)) {
              if (/^[a-z][a-z0-9_]*$/.test(k)) keys.add(k);
            }
          } else if (m === 'push' && ts.isIdentifier(n.expression.expression) && n.expression.expression.text === 'keys') {
            for (const arg of n.arguments) {
              const s = getStringLiteralValue(arg);
              if (s && /^[a-z][a-z0-9_]*$/.test(s)) keys.add(s);
            }
          } else if (m === 'includes' && n.arguments.length === 1) {
            const arr = collectArrayLiterals(n.expression.expression);
            const arg0 = unwrapParens(n.arguments[0]);
            if (arr.length > 0 && ts.isPropertyAccessExpression(arg0) && /^[a-z][a-z0-9_]*$/.test(arg0.name.text)) {
              const pName = arg0.name.text;
              if (!enums.has(pName)) enums.set(pName, new Set());
              arr.forEach(v => enums.get(pName).add(v));
            }
            // Also `['k1', 'k2'].includes(k)` inside `Object.keys(q).every(k => ['...'].includes(k))`
            if (arr.length > 0 && ts.isIdentifier(arg0) && (arg0.text === 'k' || arg0.text === 'key')) {
              arr.forEach(k => { if (/^[a-z][a-z0-9_]*$/.test(k)) keys.add(k); });
            }
          } else if (m === 'call' && n.expression.expression.getText(sf).endsWith('hasOwnProperty') && n.arguments.length >= 2) {
            const objArg = unwrapParens(n.arguments[0]);
            const keyArg = unwrapParens(n.arguments[1]);
            if (ts.isIdentifier(objArg) && constObjectKeys.has(objArg.text) && ts.isPropertyAccessExpression(keyArg)) {
              const pName = keyArg.name.text;
              if (!enums.has(pName)) enums.set(pName, new Set());
              constObjectKeys.get(objArg.text).forEach(v => enums.get(pName).add(v));
            }
          }
        }
        // `delete q[key]` or `delete q.foo`
        if (ts.isDeleteExpression(n)) {
          const target = unwrapParens(n.expression);
          if (ts.isPropertyAccessExpression(target)) deletedKeys.add(target.name.text);
        }
        // Direct call to another local scope helper: `const q = scope(runRef, query)`
        if (ts.isCallExpression(n) && ts.isIdentifier(n.expression)) {
          callsHelpers.add(n.expression.text);
        }
        // `value.foo = ...` / `q.foo = ...`
        if (ts.isBinaryExpression(n) && n.operatorToken.kind === ts.SyntaxKind.EqualsToken && ts.isPropertyAccessExpression(n.left)) {
          const objName = ts.isIdentifier(n.left.expression) ? n.left.expression.text : null;
          if (objName && /^(value|q|query|args|next|body|params)$/.test(objName)) {
            const k = n.left.name.text;
            if (/^[a-z][a-z0-9_]*$/.test(k)) keys.add(k);
          }
        }
        ts.forEachChild(n, walkFn);
      }
      if (fnNode.body) walkFn(fnNode.body);
      return { keys, deletedKeys, callsHelpers, enums };
    }

    // Collect all local helper functions & transport wrapper helpers (like `const read = (runRef, leaf, query, signal) => T.read(BASE + runRef + '/decision' + leaf, ...)`)
    const localFns = new Map();
    const transportWrappers = new Map(); // fnName -> { httpMethod, urlArgIndex, leafParamIndex, baseTemplateExpr, queryParamIndex }

    function registerLocalFn(name, fnNode) {
      if (!name || !fnNode) return;
      localFns.set(name, fnNode);
      scopeFnInfo.set(name, extractParamsFromFn(fnNode));

      // Check if this is a thin transport wrapper like `const read = (runRef, leaf, query, signal) => T.read(...)`
      if (fnNode.body) {
        let innerCall = null;
        if (ts.isCallExpression(unwrapParens(fnNode.body))) {
          innerCall = unwrapParens(fnNode.body);
        } else if (ts.isBlock(fnNode.body) && fnNode.body.statements.length === 1 && ts.isReturnStatement(fnNode.body.statements[0]) && fnNode.body.statements[0].expression) {
          const ret = unwrapParens(fnNode.body.statements[0].expression);
          if (ts.isCallExpression(ret)) innerCall = ret;
        }
        if (innerCall) {
          // Handle `wait(() => T.read(path, query, ...))` too!
          if (ts.isIdentifier(innerCall.expression) && innerCall.expression.text === 'wait' && innerCall.arguments.length >= 1) {
            const cb = unwrapParens(innerCall.arguments[0]);
            if (ts.isArrowFunction(cb) && ts.isCallExpression(unwrapParens(cb.body))) {
              innerCall = unwrapParens(cb.body);
            }
          }
          if (ts.isPropertyAccessExpression(innerCall.expression)) {
            const m = innerCall.expression.name.text;
            const obj = innerCall.expression.expression.getText(sf);
            const isTransport = /^(T|APSWorkbenchTransport|transport|C|api|ReportAPI)$/.test(obj) && /^(read|preview|command|download|query|execute)$/.test(m);
            if (isTransport && innerCall.arguments.length >= 1) {
              const httpMethod = (m === 'preview' || m === 'command' || m === 'execute') ? 'POST' : 'GET';
              const params = fnNode.parameters.map(p => (ts.isIdentifier(p.name) ? p.name.text : null));
              // Only register as a generic transport wrapper if its URL expression takes a path/leaf parameter (not a fixed endpoint!)
              const urlTxt = innerCall.arguments[0].getText(sf);
              const hasPathParam = params.some(p => p && /^(path|leaf|url|suffix|endpoint)$/.test(p) && new RegExp(`\\b${p}\\b`).test(urlTxt));
              if (hasPathParam) {
                transportWrappers.set(name, {
                  httpMethod,
                  urlExpr: innerCall.arguments[0],
                  queryArgExpr: innerCall.arguments[1] || null,
                  params,
                });
              }
            }
          }
        }
      }
    }

    for (const stmt of sf.statements) {
      if (ts.isFunctionDeclaration(stmt) && stmt.name) {
        registerLocalFn(stmt.name.text, stmt);
      } else if (ts.isVariableStatement(stmt)) {
        for (const decl of stmt.declarationList.declarations) {
          if (ts.isIdentifier(decl.name) && decl.initializer) {
            const init = unwrapParens(decl.initializer);
            if (ts.isArrowFunction(init) || ts.isFunctionExpression(init)) {
              registerLocalFn(decl.name.text, init);
            }
          }
        }
      }
    }

    // Resolve transitive keys for a local helper function name
    function resolveHelperKeys(fnName, visited = new Set()) {
      if (visited.has(fnName) || !scopeFnInfo.has(fnName)) return { keys: new Set(), enums: new Map() };
      visited.add(fnName);
      const info = scopeFnInfo.get(fnName);
      const keys = new Set(info.keys);
      const enums = new Map();
      for (const [k, vs] of info.enums.entries()) enums.set(k, new Set(vs));
      for (const h of info.callsHelpers) {
        if (scopeFnInfo.has(h)) {
          const sub = resolveHelperKeys(h, visited);
          sub.keys.forEach(k => keys.add(k));
          for (const [k, vs] of sub.enums.entries()) {
            if (!enums.has(k)) enums.set(k, new Set());
            vs.forEach(v => enums.get(k).add(v));
          }
        }
      }
      for (const dk of info.deletedKeys) keys.delete(dk);
      return { keys, enums };
    }

    // 2. Walk entire AST of this file to extract:
    //    (a) all property reads + dynamic opaque accesses
    //    (b) all endpoint calls
    const filePropSet = new Set();
    const fileOpaqueProps = new Set();
    const fileOpaqueReasons = [];
    const fnStack = [];

    function visitAll(n) {
      if (ts.isImportDeclaration(n)) return;

      let pushedFn = false;
      if (ts.isFunctionDeclaration(n) && n.name) {
        fnStack.push({ name: n.name.text, node: n });
        pushedFn = true;
      } else if (ts.isMethodDeclaration(n)) {
        fnStack.push({ name: getPropertyNameText(n.name) || 'method', node: n });
        pushedFn = true;
      } else if (ts.isPropertyAssignment(n) && (ts.isArrowFunction(unwrapParens(n.initializer)) || ts.isFunctionExpression(unwrapParens(n.initializer)))) {
        fnStack.push({ name: getPropertyNameText(n.name) || 'propFn', node: unwrapParens(n.initializer) });
        pushedFn = true;
      } else if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name) && n.initializer && (ts.isArrowFunction(unwrapParens(n.initializer)) || ts.isFunctionExpression(unwrapParens(n.initializer)))) {
        fnStack.push({ name: n.name.text, node: unwrapParens(n.initializer) });
        pushedFn = true;
      }

      // (a) Property reads
      if (ts.isPropertyAccessExpression(n)) {
        recordPropRead(n.name.text, repoRel, filePropSet);
      } else if (ts.isElementAccessExpression(n)) {
        const lit = getStringLiteralValue(n.argumentExpression);
        if (lit !== null) {
          recordPropRead(lit, repoRel, filePropSet);
        } else {
          // Dynamic indexing `obj[var]`!
          const parentName = getChainLeafName(n.expression);
          if (parentName && !/^(Array|Math|Object|window|document|slots|results|items|rows|list|arr|map|byId)$/.test(parentName)) {
            recordDynamicOpaque(parentName, repoRel, getLine(sf, n.getStart(sf)), 'dynamic_index', fileOpaqueProps, fileOpaqueReasons);
          }
        }
      } else if (ts.isObjectBindingPattern(n)) {
        for (const el of n.elements) {
          if (el.dotDotDotToken) {
            const p = n.parent;
            if (ts.isVariableDeclaration(p) && p.initializer) {
              const parentName = getChainLeafName(p.initializer);
              if (parentName) recordDynamicOpaque(parentName, repoRel, getLine(sf, el.getStart(sf)), 'rest_destruct', fileOpaqueProps, fileOpaqueReasons);
            }
          } else {
            const prop = el.propertyName ? getPropertyNameText(el.propertyName) : (ts.isIdentifier(el.name) ? el.name.text : null);
            if (prop) recordPropRead(prop, repoRel, filePropSet);
          }
        }
      } else if (ts.isSpreadAssignment(n)) {
        const parentName = getChainLeafName(n.expression);
        if (parentName) recordDynamicOpaque(parentName, repoRel, getLine(sf, n.getStart(sf)), 'object_spread', fileOpaqueProps, fileOpaqueReasons);
      } else if (ts.isCallExpression(n) && ts.isPropertyAccessExpression(n.expression)) {
        const callee = n.expression.getText(sf);
        if (/^Object\.(keys|values|entries)$/.test(callee) && n.arguments.length >= 1) {
          const parentName = getChainLeafName(n.arguments[0]);
          if (parentName) recordDynamicOpaque(parentName, repoRel, getLine(sf, n.getStart(sf)), callee, fileOpaqueProps, fileOpaqueReasons);
        } else if (callee === 'JSON.stringify' && n.arguments.length >= 1) {
          const parentName = getChainLeafName(n.arguments[0]);
          if (parentName) recordDynamicOpaque(parentName, repoRel, getLine(sf, n.getStart(sf)), 'JSON.stringify', fileOpaqueProps, fileOpaqueReasons);
        }
      }

      // (b) Endpoint calls
      if (ts.isCallExpression(n)) {
        const curFn = fnStack.length > 0 ? fnStack[fnStack.length - 1] : null;
        const localBindings = curFn && curFn.node ? collectLocalVarBindings(curFn.node) : null;
        const { paramBodySpecs, paramUrlStrings } = resolveCallerParamBindings(curFn);
        let matched = null;

        if (ts.isPropertyAccessExpression(n.expression)) {
          const m = n.expression.name.text;
          const obj = n.expression.expression.getText(sf);
          const isRelativeReceiver = relativeApiReceivers.has(obj);
          const isDirectTransport =
            ((/^(T|APSWorkbenchTransport|transport|C|ReportAPI|api)$/.test(obj) || isRelativeReceiver)
              && /^(read|preview|command|download|query|execute)$/.test(m));
          if (isDirectTransport && n.arguments.length >= 1) {
            const rawBranches = evalUrlBranches(n.arguments[0], paramUrlStrings, 0, localBindings);
            const urlBranches = (isRelativeReceiver
              ? rawBranches.map(b => ({
                  url: b.url.startsWith('/') || b.url === '<PARAM>' ? b.url : '/api/workbench/v1/' + b.url,
                  guards: b.guards,
                  paramDomains: b.paramDomains || null,
                }))
              : rawBranches
            ).filter(b => b.url.includes('/api/'));
            if (urlBranches.length > 0) {
              const downloadBodyArg = m === 'download' ? findDownloadBodyArg(n.arguments) : null;
              const httpMethod = (m === 'preview' || m === 'command' || m === 'execute' || downloadBodyArg !== null) ? 'POST' : 'GET';
              const bodyArg = downloadBodyArg !== null
                ? downloadBodyArg
                : ((obj === 'api' && m === 'command' && n.arguments.length >= 4)
                  ? n.arguments[3]
                  : (n.arguments[1] || null));
              matched = {
                httpMethod,
                urlBranches,
                queryArg: httpMethod === 'GET' ? (n.arguments[1] || null) : null,
                bodyArg: httpMethod === 'POST' ? bodyArg : null,
                rawUrl: n.arguments[0].getText(sf),
              };
            }
          }
        } else if (ts.isIdentifier(n.expression)) {
          const calleeName = n.expression.text;
          if (calleeName === 'fetch' && n.arguments.length >= 1) {
            const urlBranches = evalUrlBranches(n.arguments[0], new Map(), 0, localBindings).filter(b => b.url.includes('/api/'));
            if (urlBranches.length > 0) {
              let httpMethod = 'GET';
              let bodyArg = null;
              if (n.arguments[1] && ts.isObjectLiteralExpression(unwrapParens(n.arguments[1]))) {
                for (const prop of unwrapParens(n.arguments[1]).properties) {
                  if (ts.isPropertyAssignment(prop) && getPropertyNameText(prop.name) === 'method') {
                    const mv = getStringLiteralValue(prop.initializer);
                    if (mv) httpMethod = mv.toUpperCase();
                  } else if (ts.isPropertyAssignment(prop) && getPropertyNameText(prop.name) === 'body') {
                    const initBody = unwrapParens(prop.initializer);
                    if (
                      ts.isCallExpression(initBody) &&
                      ts.isPropertyAccessExpression(initBody.expression) &&
                      initBody.expression.getText(sf) === 'JSON.stringify' &&
                      initBody.arguments.length >= 1
                    ) {
                      bodyArg = initBody.arguments[0];
                    } else {
                      bodyArg = initBody;
                    }
                  }
                }
              }
              matched = {
                httpMethod,
                urlBranches,
                queryArg: null,
                bodyArg: httpMethod !== 'GET' ? bodyArg : null,
                rawUrl: n.arguments[0].getText(sf),
              };
            }
          } else if (transportWrappers.has(calleeName)) {
            const tw = transportWrappers.get(calleeName);
            const bindings = new Map();
            tw.params.forEach((pName, idx) => {
              if (pName && n.arguments[idx]) {
                bindings.set(pName, evalUrlBranches(n.arguments[idx]));
              }
            });
            const urlBranches = evalUrlBranches(tw.urlExpr, bindings).filter(b => b.url.includes('/api/'));
            if (urlBranches.length > 0) {
              // Find which arg corresponds to queryArgExpr
              let secondArg = null;
              if (tw.queryArgExpr && ts.isIdentifier(tw.queryArgExpr)) {
                const qi = tw.params.indexOf(tw.queryArgExpr.text);
                if (qi >= 0) secondArg = n.arguments[qi] || null;
              }
              matched = {
                httpMethod: tw.httpMethod,
                urlBranches,
                queryArg: tw.httpMethod === 'GET' ? secondArg : null,
                bodyArg: tw.httpMethod === 'POST' ? secondArg : null,
                rawUrl: n.getText(sf).slice(0, 120),
              };
            }
          }
        }

        if (matched && !(curFn && transportWrappers.has(curFn.name))) {
          const TRANSPORT_META_KEYS = new Set([
            'signal', 'timeout', 'lane', 'expect', 'types', 'blob', 'filename', 'row_count',
            'headers', 'method', 'committed', 'code', 'status', 'data', 'meta', 'warnings',
          ]);
          // Keep 'status' only if it is NOT a transport option (e.g. dashboard/trial filter genuinely uses 'status'!)
          TRANSPORT_META_KEYS.delete('status');

          const paramKeys = new Set();
          const enumConstraints = {};

          if (matched.httpMethod === 'GET') {
            if (curFn && curFn.node) {
              const fnExtracted = extractParamsFromFn(curFn.node);
              fnExtracted.keys.forEach(k => { if (!TRANSPORT_META_KEYS.has(k)) paramKeys.add(k); });
              for (const h of fnExtracted.callsHelpers) {
                if (scopeFnInfo.has(h) && !transportWrappers.has(h)) {
                  const sub = resolveHelperKeys(h);
                  sub.keys.forEach(k => { if (!TRANSPORT_META_KEYS.has(k)) paramKeys.add(k); });
                  for (const [ek, evs] of sub.enums.entries()) {
                    if (!enumConstraints[ek]) enumConstraints[ek] = new Set();
                    evs.forEach(v => enumConstraints[ek].add(v));
                  }
                }
              }
              for (const [ek, evs] of fnExtracted.enums.entries()) {
                if (!enumConstraints[ek]) enumConstraints[ek] = new Set();
                evs.forEach(v => enumConstraints[ek].add(v));
              }
              for (const dk of fnExtracted.deletedKeys) paramKeys.delete(dk);
            }

            if (matched.queryArg) {
              const qa = unwrapParens(matched.queryArg);
              if (ts.isObjectLiteralExpression(qa)) {
                for (const prop of qa.properties) {
                  if (ts.isPropertyAssignment(prop) || ts.isShorthandPropertyAssignment(prop)) {
                    const k = getPropertyNameText(prop.name);
                    if (k && /^[a-z][a-z0-9_]*$/.test(k) && !TRANSPORT_META_KEYS.has(k)) paramKeys.add(k);
                  }
                }
              }
            }
          }

          const enumObj = {};
          for (const [ek, evs] of Object.entries(enumConstraints)) {
            enumObj[ek] = Array.from(evs).sort();
          }

          for (const branch of matched.urlBranches) {
            const norm = normalizeUrlTemplate(branch.url);
            if (!norm || !norm.startsWith('/api/')) continue;
            let bodySpec = { status: 'unknown', keys: new Set(), optionalKeys: new Set(), exact: false };
            if (matched.httpMethod !== 'GET' && matched.bodyArg) {
              bodySpec = extractTopLevelBodySpec(matched.bodyArg, localBindings, branch.guards, 0, new Set(), paramBodySpecs);
            }
            const bodyKeys = Array.from(bodySpec.keys).sort();
            const bodyOptionalKeys = Array.from(bodySpec.optionalKeys).sort();
            frontendEndpoints.push({
              file: repoRel,
              line: getLine(sf, n.getStart(sf)),
              function_name: curFn ? curFn.name : '<top-level>',
              http_method_hint: matched.httpMethod,
              normalized_url: norm,
              raw_url_expr: matched.rawUrl,
              url_param_domains: branch.paramDomains || {},
              param_keys: matched.httpMethod === 'GET'
                ? Array.from(paramKeys).sort()
                : Array.from(new Set([...bodyKeys, ...bodyOptionalKeys])).sort(),
              body_status: bodySpec.status,
              body_keys: bodyKeys,
              body_optional_keys: bodyOptionalKeys,
              body_is_exact: Boolean(bodySpec.status === 'known' && bodySpec.exact),
              enum_constraints: enumObj,
            });
          }
        }
      }

      ts.forEachChild(n, visitAll);
      if (pushedFn) fnStack.pop();
    }
    visitAll(sf);

    // Also capture standalone `/api/workbench/v1/...` string literals in API/Contract files
    // (like `const BASE = '/api/workbench/v1/...'` or `paths = { ... }`) if not already emitted as a call
    const emittedForFile = new Set(frontendEndpoints.filter(e => e.file === repoRel).map(e => e.normalized_url));
    function scanLiteralApis(n) {
      if (ts.isImportDeclaration(n)) return;
      const s = getStringLiteralValue(n);
      if (s && s.startsWith('/api/workbench/v1/') && s.length > '/api/workbench/v1/'.length) {
        const norm = normalizeUrlTemplate(s);
        if (norm && !emittedForFile.has(norm)) {
          emittedForFile.add(norm);
          frontendEndpoints.push({
            file: repoRel,
            line: getLine(sf, n.getStart(sf)),
            function_name: '<url_literal>',
            http_method_hint: 'UNKNOWN',
            normalized_url: norm,
            raw_url_expr: JSON.stringify(s),
            param_keys: [],
            enum_constraints: {},
          });
        }
      }
      ts.forEachChild(n, scanLiteralApis);
    }
    scanLiteralApis(sf);

    frontendPerFilePropReads[repoRel] = {
      props: Array.from(filePropSet).sort(),
      dynamic_opaque_props: Array.from(fileOpaqueProps).sort(),
      opaque_reasons: fileOpaqueReasons.slice(0, 30),
    };
  }

  const frontendAllPropReads = {};
  for (const [prop, info] of Array.from(propReadCounts.entries()).sort((a, b) => a[0].localeCompare(b[0]))) {
    frontendAllPropReads[prop] = {
      count: info.count,
      files: Array.from(info.files).sort(),
    };
  }

  const frontendDynamicOpaqueVars = {};
  for (const [parent, info] of Array.from(dynamicOpaqueParents.entries()).sort((a, b) => a[0].localeCompare(b[0]))) {
    frontendDynamicOpaqueVars[parent] = {
      file_count: info.files.size,
      files: Array.from(info.files).sort(),
      kinds: Array.from(info.kinds).sort(),
      samples: info.samples,
    };
  }

  return {
    frontendEndpoints,
    frontendModuleImports,
    frontendPerFilePropReads,
    frontendAllPropReads,
    frontendDynamicOpaqueVars,
  };
}

// =============================================================================
// PART 8: Cross-Language JS String Sets (for completeness / schema checks)
// =============================================================================
function extractJsStringSets(modules) {
  const jsStringSets = [];

  function inferContainerName(node) {
    let cur = node.parent;
    while (cur && (ts.isCallExpression(cur) || ts.isNewExpression(cur) || ts.isParenthesizedExpression(cur))) {
      cur = cur.parent;
    }
    if (!cur) return null;
    if (ts.isVariableDeclaration(cur) && ts.isIdentifier(cur.name)) return cur.name.text;
    if (ts.isPropertyAssignment(cur)) return getPropertyNameText(cur.name);
    if (ts.isBinaryExpression(cur) && cur.operatorToken.kind === ts.SyntaxKind.EqualsToken) {
      if (ts.isIdentifier(cur.left)) return cur.left.text;
      if (ts.isPropertyAccessExpression(cur.left)) return cur.left.name.text;
    }
    return null;
  }

  function extractLiteralStringsFromArray(arrNode) {
    if (!ts.isArrayLiteralExpression(arrNode)) return null;
    if (arrNode.elements.length < 2) return null;
    const raw = [];
    for (const el of arrNode.elements) {
      const s = getStringLiteralValue(el);
      if (s === null || s.length === 0 || s.length > 40) return null;
      raw.push(s);
    }
    const uniqueSorted = Array.from(new Set(raw)).sort();
    if (uniqueSorted.length < 2) return null;
    return { raw, uniqueSorted };
  }

  for (const mod of modules.values()) {
    const { sf, repoRel } = mod;
    const bucket = bucketOf(repoRel);
    const consumedArrays = new Set();

    function visit(n) {
      if (ts.isNewExpression(n) && ts.isIdentifier(n.expression) && n.expression.text === 'Set' && n.arguments && n.arguments.length === 1) {
        const arg = unwrapFreeze(n.arguments[0]);
        const extracted = extractLiteralStringsFromArray(arg);
        if (extracted) {
          consumedArrays.add(arg);
          jsStringSets.push({ path: repoRel, line: getLine(sf, n.getStart(sf)), name: inferContainerName(n), kind: 'set', values: extracted.uniqueSorted, size: extracted.uniqueSorted.length, bucket });
        }
      }
      if (isObjectFreezeCall(n) && n.arguments.length === 1) {
        const arg = unwrapParens(n.arguments[0]);
        if (!consumedArrays.has(arg)) {
          const extracted = extractLiteralStringsFromArray(arg);
          if (extracted) {
            consumedArrays.add(arg);
            jsStringSets.push({ path: repoRel, line: getLine(sf, n.getStart(sf)), name: inferContainerName(n), kind: 'frozen_array', values: extracted.uniqueSorted, size: extracted.uniqueSorted.length, bucket });
          }
        }
      }
      if (ts.isArrayLiteralExpression(n) && !consumedArrays.has(n)) {
        const extracted = extractLiteralStringsFromArray(n);
        if (extracted && extracted.uniqueSorted.length >= 3) {
          jsStringSets.push({ path: repoRel, line: getLine(sf, n.getStart(sf)), name: inferContainerName(n), kind: 'array', values: extracted.uniqueSorted, size: extracted.uniqueSorted.length, bucket });
        }
      }
      ts.forEachChild(n, visit);
    }
    visit(sf);
  }
  return jsStringSets;
}

// =============================================================================
// Shared Symbol-Level Export Classifier (used by main() AND --ce7-synthetic)
// =============================================================================
function classifyModuleExports(modules, testAnalysis, frozenDictRes) {
  const hits = [];
  const unusedImports = [];
  const symbolGraphSummary = {};
  const dualImportModules = new Set();

  for (const mod of modules.values()) {
    unusedImports.push(...mod.unusedImports);
    if (ENTRY_APP_RELS.has(mod.appRel)) continue;

    const bucket = bucketOf(mod.repoRel);
    const testMap = testAnalysis.testSymbolRefs.get(mod.appRel) || new Map();
    const testDefaultCalls = testAnalysis.testDefaultDirectRefs.get(mod.appRel) || [];
    const prodDefaultUsed = mod.prodDefaultDirectConsumers.length > 0;
    const isFrozenDefaultMod = frozenDictRes.frozenDefaultModules.has(mod.appRel);

    const modSymbols = {};
    symbolGraphSummary[mod.repoRel] = {
      eval_consumers: mod.prodEvalConsumers.size,
      has_default_export: mod.hasDefaultExport,
      prod_default_used: prodDefaultUsed,
      prod_default_opaque_escape: mod.prodDefaultOpaqueEscape,
      prod_namespace_opaque_escape: mod.prodNamespaceOpaqueEscape,
      default_is_frozen_dict: isFrozenDefaultMod,
      default_object_member_count: mod.defaultObjectMembers.size,
      test_loaded: testAnalysis.testLoadedModules.has(mod.appRel),
      test_default_refs: testDefaultCalls.length,
      exports: modSymbols,
    };

    const prodConsumedLocalSyms = new Set();
    for (const [ename2, expInfo2] of mod.namedExports.entries()) {
      if (expInfo2.localSym && (mod.prodNamedConsumers.get(ename2) || []).length > 0) {
        prodConsumedLocalSyms.add(expInfo2.localSym);
      }
    }

    const auditedDefaultMembers = new Set();

    for (const [ename, expInfo] of mod.namedExports.entries()) {
      const prodNamedSites = mod.prodNamedConsumers.get(ename) || [];
      const prodDefaultMemberSites = mod.prodDefaultMemberConsumers.get(ename) || [];
      const prodGenuineDefaultMemberSites = prodDefaultMemberSites.filter(s => !s.kind.startsWith('named_wrapper_'));
      const prodInternalLines = (expInfo.localSym && mod.internalRefsBySym.get(expInfo.localSym)) || [];
      const testRefList = testMap.get(ename) || [];

      const onDefaultObject = mod.defaultObjectMembers.has(ename);
      if (onDefaultObject) auditedDefaultMembers.add(ename);

      const usedViaDefaultInProd =
        (onDefaultObject && (prodDefaultMemberSites.length > 0 || mod.prodDefaultOpaqueEscape)) ||
        (Boolean(expInfo.isDefaultAlias) && prodDefaultUsed);

      const usedViaSiblingNamedExport =
        Boolean(expInfo.localSym && prodConsumedLocalSyms.has(expInfo.localSym) && prodNamedSites.length === 0);

      const usedViaNamespaceOpaque = mod.prodNamespaceOpaqueEscape;

      const symStats = {
        line: expInfo.line,
        on_default_object: onDefaultObject,
        is_default_alias: Boolean(expInfo.isDefaultAlias),
        is_default_alias_object: expInfo.isDefaultAliasObject,
        prod_named_refs: prodNamedSites.length,
        prod_default_member_refs: prodDefaultMemberSites.length,
        prod_internal_refs: prodInternalLines.length,
        test_refs: testRefList.length,
        used_via_default_in_prod: usedViaDefaultInProd,
        used_internally_too: prodInternalLines.length > 0,
        test_files: Array.from(new Set(testRefList.map(r => `${r.testFile}:${r.line}`))).slice(0, 6),
        prod_named_sites: prodNamedSites.slice(0, 5).map(s => `${s.file}:${s.line}`),
        prod_default_member_sites: prodDefaultMemberSites.slice(0, 5).map(s => `${s.file}:${s.line}`),
        internal_lines: prodInternalLines.slice(0, 5),
      };
      modSymbols[ename] = symStats;

      if (usedViaNamespaceOpaque) continue;

      if (prodNamedSites.length > 0) {
        if (onDefaultObject && prodGenuineDefaultMemberSites.length > 0) {
          dualImportModules.add(mod.repoRel);
          hits.push({
            rule: 'v5_js_dual_import_style',
            motif: 'C',
            path: mod.repoRel,
            line: expInfo.line,
            symbol: ename,
            style_kind: 'default_member_and_named',
            bucket,
            prod_named_refs: prodNamedSites.length,
            prod_default_refs: prodGenuineDefaultMemberSites.length,
            named_import_sites: Array.from(new Set(prodNamedSites.map(s => `${s.file}:${s.line}`))).slice(0, 6),
            default_import_sites: Array.from(new Set(prodGenuineDefaultMemberSites.map(s => `${s.file}:${s.line}`))).slice(0, 6),
            detail: `符号 \`${ename}\` 在生产代码中同时被默认对象成员访问（${prodGenuineDefaultMemberSites.length} 处）与命名导入（${prodNamedSites.length} 处）两种风格混用`,
          });
        } else if (expInfo.isDefaultAlias && mod.prodGenuineDefaultImportConsumers.length > 0) {
          dualImportModules.add(mod.repoRel);
          hits.push({
            rule: 'v5_js_dual_import_style',
            motif: 'C',
            path: mod.repoRel,
            line: expInfo.line,
            symbol: ename,
            style_kind: 'default_alias_and_named',
            bucket,
            prod_named_refs: prodNamedSites.length,
            prod_default_refs: mod.prodGenuineDefaultImportConsumers.length,
            named_import_sites: Array.from(new Set(prodNamedSites.map(s => `${s.file}:${s.line}`))).slice(0, 6),
            default_import_sites: Array.from(new Set(mod.prodGenuineDefaultImportConsumers.map(s => `${s.file}:${s.line}`))).slice(0, 6),
            detail: `默认导出别名 \`${ename}\` 在生产代码中同时被 \`import ${ename}\` 默认导入（${mod.prodGenuineDefaultImportConsumers.length} 处）与 \`import { ${ename} }\` 命名导入（${prodNamedSites.length} 处）混用`,
          });
        }
        continue;
      }

      if (usedViaDefaultInProd) continue;

      if (usedViaSiblingNamedExport) {
        if (testRefList.length === 0) {
          hits.push({
            rule: 'v5_js_dead_symbol',
            motif: 'C',
            path: mod.repoRel,
            line: expInfo.line,
            symbol: ename,
            reason: 'duplicate_alias_only',
            bucket,
            prod_named_refs: 0,
            prod_default_member_refs: 0,
            prod_internal_refs: prodInternalLines.length,
            test_refs: 0,
            detail: `命名导出 \`${ename}\` 在生产与测试均 0 引用，仅是同模块已用导出的重复别名`,
          });
        }
        continue;
      }

      if (testRefList.length > 0) {
        if (prodInternalLines.length === 0) {
          hits.push({
            rule: 'v5_js_pure_test_only_export',
            motif: 'D',
            path: mod.repoRel,
            line: expInfo.line,
            symbol: ename,
            bucket,
            prod_named_refs: 0,
            prod_default_member_refs: 0,
            prod_internal_refs: 0,
            test_refs: testRefList.length,
            test_sites: symStats.test_files,
            detail: `导出 \`${ename}\` 在全仓生产（跨文件与文件内）均 0 引用，仅在测试 AST（.cjs/.py）中被引用（${testRefList.length} 处，如 ${symStats.test_files[0]}）`,
          });
        } else {
          hits.push({
            rule: 'v5_js_test_coupled_internal_export',
            motif: 'INFO',
            path: mod.repoRel,
            line: expInfo.line,
            symbol: ename,
            bucket,
            prod_named_refs: 0,
            prod_default_member_refs: 0,
            prod_internal_refs: prodInternalLines.length,
            internal_lines: symStats.internal_lines,
            test_refs: testRefList.length,
            test_sites: symStats.test_files,
            detail: `内部实现 \`${ename}\` 在本文件生产逻辑中使用 ${prodInternalLines.length} 处，对外导出仅服务于单元测试（${testRefList.length} 处，信息类非母题 D）`,
          });
        }
        continue;
      }

      if (prodInternalLines.length > 0) {
        hits.push({
          rule: 'v5_js_internal_only_named_export',
          motif: 'C',
          path: mod.repoRel,
          line: expInfo.line,
          symbol: ename,
          bucket,
          prod_named_refs: 0,
          prod_default_member_refs: 0,
          prod_internal_refs: prodInternalLines.length,
          internal_lines: symStats.internal_lines,
          test_refs: 0,
          detail: `导出 \`${ename}\` 在生产跨文件与测试（.cjs/.py）均 0 引用，仅在本文件内部使用（${prodInternalLines.length} 处，如第 ${prodInternalLines[0]} 行），无需对外导出`,
        });
        continue;
      }

      hits.push({
        rule: 'v5_js_dead_symbol',
        motif: 'C',
        path: mod.repoRel,
        line: expInfo.line,
        symbol: ename,
        bucket,
        on_default_object: onDefaultObject,
        prod_named_refs: 0,
        prod_default_member_refs: 0,
        prod_internal_refs: 0,
        test_refs: 0,
        detail: `导出 \`${ename}\` 在全仓生产（跨文件与文件内）与测试 AST（.cjs/.py）均 0 引用（实证死符号）`,
      });
    }

    if (!mod.prodDefaultOpaqueEscape && !isFrozenDefaultMod) {
      for (const [propName, memInfo] of mod.defaultObjectMembers.entries()) {
        if (auditedDefaultMembers.has(propName)) continue;
        const prodDefaultMemberSites = mod.prodDefaultMemberConsumers.get(propName) || [];
        const prodInternalLines = (memInfo.valueSym && mod.internalRefsBySym.get(memInfo.valueSym)) || [];
        const testRefList = testMap.get(propName) || [];

        modSymbols[`default.${propName}`] = {
          line: memInfo.line,
          on_default_object: true,
          default_only_member: true,
          prod_named_refs: 0,
          prod_default_member_refs: prodDefaultMemberSites.length,
          prod_internal_refs: prodInternalLines.length,
          test_refs: testRefList.length,
          used_internally_too: prodInternalLines.length > 0,
          test_files: Array.from(new Set(testRefList.map(r => `${r.testFile}:${r.line}`))).slice(0, 6),
        };

        if (prodDefaultMemberSites.length > 0) continue;

        if (testRefList.length > 0) {
          if (prodInternalLines.length === 0) {
            hits.push({
              rule: 'v5_js_pure_test_only_export',
              motif: 'D',
              path: mod.repoRel,
              line: memInfo.line,
              symbol: `default.${propName}`,
              bucket,
              prod_named_refs: 0,
              prod_default_member_refs: 0,
              prod_internal_refs: 0,
              test_refs: testRefList.length,
              test_sites: Array.from(new Set(testRefList.map(r => `${r.testFile}:${r.line}`))).slice(0, 6),
              detail: `默认导出对象成员 \`default.${propName}\` 在全仓生产均 0 引用，仅在测试 AST 中引用（${testRefList.length} 处）`,
            });
          } else {
            hits.push({
              rule: 'v5_js_test_coupled_internal_export',
              motif: 'INFO',
              path: mod.repoRel,
              line: memInfo.line,
              symbol: `default.${propName}`,
              bucket,
              prod_named_refs: 0,
              prod_default_member_refs: 0,
              prod_internal_refs: prodInternalLines.length,
              test_refs: testRefList.length,
              test_sites: Array.from(new Set(testRefList.map(r => `${r.testFile}:${r.line}`))).slice(0, 6),
              detail: `默认导出对象成员 \`default.${propName}\` 仅在文件内自用（${prodInternalLines.length} 处），对外暴露仅服务于测试（信息类非母题 D）`,
            });
          }
        } else if (prodInternalLines.length > 0) {
          hits.push({
            rule: 'v5_js_internal_only_named_export',
            motif: 'C',
            path: mod.repoRel,
            line: memInfo.line,
            symbol: `default.${propName}`,
            bucket,
            prod_named_refs: 0,
            prod_default_member_refs: 0,
            prod_internal_refs: prodInternalLines.length,
            internal_lines: prodInternalLines.slice(0, 5),
            test_refs: 0,
            detail: `默认导出对象成员 \`default.${propName}\` 在生产跨文件与测试均 0 引用，仅在本文件内部使用（${prodInternalLines.length} 处）`,
          });
        } else {
          hits.push({
            rule: 'v5_js_dead_symbol',
            motif: 'C',
            path: mod.repoRel,
            line: memInfo.line,
            symbol: `default.${propName}`,
            bucket,
            on_default_object: true,
            prod_named_refs: 0,
            prod_default_member_refs: 0,
            prod_internal_refs: 0,
            test_refs: 0,
            detail: `默认导出对象成员 \`default.${propName}\` 在全仓生产与测试 AST 均 0 引用（实证死成员）`,
          });
        }
      }
    }
  }

  return { hits, unusedImports, symbolGraphSummary, dualImportModules };
}

function runSyntheticCe7Check() {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'aps-v5-ce7-'));
  try {
    const sampleFiles = {
      'SyntheticPanel.jsx': [
        'function InternalOnlyHelper(v) { return String(v); }',
        'function SyntheticPanel(props) { return InternalOnlyHelper(props.value); }',
        'const PureTestOnlyViews = { Card: () => null };',
        'const DeadUnusedExport = 42;',
        'const DefaultTable = { render: () => null };',
        'export { SyntheticPanel, InternalOnlyHelper, PureTestOnlyViews, DeadUnusedExport, DefaultTable };',
        'export default DefaultTable;',
        '',
      ].join('\n'),
      'SyntheticConsumer.jsx': [
        "import DefaultTable, { SyntheticPanel } from './SyntheticPanel.jsx';",
        'export function renderApp() { return [DefaultTable.render(), SyntheticPanel({ value: 1 })]; }',
        'export default renderApp;',
        '',
      ].join('\n'),
    };
    for (const [rel, content] of Object.entries(sampleFiles)) {
      fs.writeFileSync(path.join(tmpDir, rel), content, 'utf8');
    }
    const rels = Object.keys(sampleFiles).sort();
    const { modules } = analyzeProductionProgram(rels, new Set(rels), tmpDir);
    const testSymbolRefs = new Map([
      [
        'SyntheticPanel.jsx',
        new Map([
          ['PureTestOnlyViews', [{ testFile: 'tests/synthetic/ce7_contract.cjs', line: 12, kind: 'named_access' }]],
        ]),
      ],
    ]);
    const testAnalysis = {
      testLoadedModules: new Set(['SyntheticPanel.jsx']),
      testSymbolRefs,
      testDefaultDirectRefs: new Map(),
    };
    const frozenDictRes = { frozenDefaultModules: new Set(), hits: [] };
    const classified = classifyModuleExports(modules, testAnalysis, frozenDictRes);
    const panelHits = classified.hits
      .filter(h => h.path === 'frontend/workbench/app/SyntheticPanel.jsx')
      .map(h => ({ rule: h.rule, symbol: h.symbol, motif: h.motif }));
    process.stdout.write(JSON.stringify({ ok: true, hits: panelHits }, null, 2) + '\n');
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

// =============================================================================
// MAIN: Assemble Noise-Free V5 Frontend Symbol Graph & Output JSON
// =============================================================================
function main() {
  if (process.argv.includes('--ce7-synthetic')) {
    runSyntheticCe7Check();
    return;
  }
  const t0 = Date.now();
  const inv = collectModuleInventory();
  const { program, checker, modules } = analyzeProductionProgram(inv.prodAppRels, inv.allAppRelSet);
  const testAnalysis = analyzeTestsAst(inv.allAppRelSet, modules);
  const propHits = analyzeJsxPropNeverNullish(program, checker, modules);
  const frozenDictRes = analyzeFrozenDictDeadKeys(program, checker, modules, testAnalysis);
  const revalHits = analyzeRedundantDtoRevalidation(modules);
  const endpointAndPropData = extractFrontendEndpointsAndProps(program, checker, modules);
  const jsStringSets = extractJsStringSets(modules);

  const hits = [];

  // 1. Module reachability
  for (const appRel of inv.unreachableAppRels) {
    const repoRel = toRepoRel(appRel);
    const inTests = testAnalysis.testLoadedModules.has(appRel);
    hits.push({
      rule: inTests ? 'v5_js_test_only_module' : 'v5_js_dead_module',
      motif: inTests ? 'D' : 'C',
      path: repoRel,
      line: 1,
      symbol: appRel,
      bucket: bucketOf(repoRel),
      detail: inTests
        ? `前端模块 \`${appRel}\` 不在 esbuild 生产入口可达图内，仅在测试中加载`
        : `前端模块 \`${appRel}\` 不在 esbuild 生产入口可达图内，且测试均未加载`,
    });
  }

  // 2. Symbol-level export graph (V5 noise-free rules!)
  const classified = classifyModuleExports(modules, testAnalysis, frozenDictRes);
  hits.push(...classified.hits);
  const unusedImports = classified.unusedImports;
  const symbolGraphSummary = classified.symbolGraphSummary;
  const dualImportModules = classified.dualImportModules;

  // 3. Append JSX prop, frozen dict dead keys, and redundant DTO revalidation hits
  hits.push(...propHits);
  hits.push(...frozenDictRes.hits);
  hits.push(...revalHits);

  // Aggregate stats
  const byRule = {};
  const frozenDictSplit = { test_snapshot_only: 0, totally_dead: 0 };
  for (const h of hits) {
    if (!byRule[h.rule]) byRule[h.rule] = { total: 0, A: 0, B: 0 };
    byRule[h.rule].total += 1;
    byRule[h.rule][h.bucket] += 1;
    if (h.rule === 'v5_js_frozen_dict_dead_keys') {
      frozenDictSplit[h.status] = (frozenDictSplit[h.status] || 0) + 1;
    }
  }

  const output = {
    meta: {
      generator: 'v5_frontend_v5.cjs',
      tsVersion: ts.version,
      changedFilesSource: changedPath,
      elapsedMs: Date.now() - t0,
      allAppFileCount: inv.allAppRels.length,
      prodBundleInputCount: inv.prodAppRels.length,
      unreachableModuleCount: inv.unreachableAppRels.length,
      cjsTestFileCount: testAnalysis.cjsTestFiles.length,
      pyTestFileCount: testAnalysis.pyTestFiles.length,
      pyEmbeddedJsBlockCount: testAnalysis.pyJsBlockCount,
      testLoadedModuleCount: testAnalysis.testLoadedModules.size,
      testRouteStubCount: testAnalysis.testRouteStubs.length,
      dualImportModuleCount: dualImportModules.size,
      unusedImportCount: unusedImports.length,
      jsStringSetCount: jsStringSets.length,
      frontendEndpointCallCount: endpointAndPropData.frontendEndpoints.length,
      frontendUniquePropCount: Object.keys(endpointAndPropData.frontendAllPropReads).length,
      frontendDynamicOpaqueParentCount: Object.keys(endpointAndPropData.frontendDynamicOpaqueVars).length,
    },
    totalHits: hits.length,
    byRule,
    frozenDictSplit,
    unusedImports,
    hits,
    js_string_sets: jsStringSets,
    frontend_endpoints: endpointAndPropData.frontendEndpoints,
    frontend_module_imports: endpointAndPropData.frontendModuleImports,
    frontend_per_file_prop_reads: endpointAndPropData.frontendPerFilePropReads,
    frontend_all_prop_reads: endpointAndPropData.frontendAllPropReads,
    frontend_dynamic_opaque_vars: endpointAndPropData.frontendDynamicOpaqueVars,
    test_route_stubs: testAnalysis.testRouteStubs,
    symbolGraphSummary,
  };

  fs.writeFileSync(OUT_FILE, JSON.stringify(output, null, 2), 'utf8');

  console.log(
    `[v5_frontend_v5] ts=${ts.version} prod=${inv.prodAppRels.length}/${inv.allAppRels.length} ` +
    `cjsTests=${testAnalysis.cjsTestFiles.length} pyTests=${testAnalysis.pyTestFiles.length}(${testAnalysis.pyJsBlockCount} blocks) ` +
    `endpoints=${endpointAndPropData.frontendEndpoints.length} props=${output.meta.frontendUniquePropCount} ` +
    `elapsed=${output.meta.elapsedMs}ms`
  );
  console.log(`  totalHits=${hits.length} (dualImportModules=${dualImportModules.size})`);
  for (const [r, st] of Object.entries(byRule).sort((a, b) => b[1].total - a[1].total)) {
    console.log(`  ${r.padEnd(38)} total=${String(st.total).padStart(4)}  A=${String(st.A).padStart(4)}  B=${String(st.B).padStart(4)}`);
  }
  console.log('  frozenDictSplit:', JSON.stringify(frozenDictSplit));
}

if (require.main === module) {
  main();
} else {
  module.exports = {
    analyzeProductionProgram,
    extractFrontendEndpointsAndProps,
  };
}
