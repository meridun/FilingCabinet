// Tests for sdlc/tools/check-lint-baseline.mjs — zero-dependency, node's built-in runner:
//   node --test "test/*.test.mjs"
// The "committed baseline passes on the live tree" assertion is deliberately
// CI's job in an adopting repo, not a unit test here: this template has no
// ESLint config, and a repo-wide lint is too slow for a unit suite anyway.

import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'fs';
import os from 'os';
import path from 'path';

import {
  FATAL_KEY,
  BASELINE_PATH,
  aggregateCounts,
  compareToBaseline,
  readBaseline,
  writeBaseline,
  reportCheck,
  parseArgs,
  lintRepo,
  total,
  MAX_LISTED_RULES,
  defaultDetailPath,
  reportLoadFailure,
  checkAndReport,
  createDetailFile,
  reportBaselineFailure,
  reportMissingBaseline,
  reportUsageFailure,
  loadESLint,
} from '../sdlc/tools/check-lint-baseline.mjs';
import { spawnSync } from 'child_process';
import { fileURLToPath } from 'url';

const SCRIPT = fileURLToPath(new URL('../sdlc/tools/check-lint-baseline.mjs', import.meta.url));

/** `n` distinct violating rules (each at 1 over a 0 baseline). */
function manyViolations(n) {
  const counts = {};
  for (let i = 0; i < n; i++) counts[`rule-${String(i).padStart(2, '0')}`] = 1;
  return counts;
}
const isRuleLine = (l) => /^ {2}rule-\d+: /.test(l);

describe('check-lint-baseline: aggregateCounts', () => {
  it('counts error-severity messages per rule id', () => {
    const counts = aggregateCounts([
      { messages: [{ severity: 2, ruleId: 'no-undef' }, { severity: 2, ruleId: 'no-unused-vars' }] },
    ]);
    assert.deepEqual(counts, { 'no-undef': 1, 'no-unused-vars': 1 });
  });

  it('ignores warning-severity messages', () => {
    const counts = aggregateCounts([
      { messages: [{ severity: 1, ruleId: 'no-undef' }, { severity: 2, ruleId: 'no-undef' }] },
    ]);
    assert.deepEqual(counts, { 'no-undef': 1 });
  });

  it('sums the same rule across multiple result entries', () => {
    const counts = aggregateCounts([
      { messages: [{ severity: 2, ruleId: 'no-undef' }] },
      { messages: [{ severity: 2, ruleId: 'no-undef' }, { severity: 2, ruleId: 'no-undef' }] },
    ]);
    assert.deepEqual(counts, { 'no-undef': 3 });
  });

  it('buckets a null ruleId (parse/config failure) under the fatal key', () => {
    const counts = aggregateCounts([{ messages: [{ severity: 2, ruleId: null, fatal: true }] }]);
    assert.deepEqual(counts, { [FATAL_KEY]: 1 });
  });

  it('does not count suppressedMessages', () => {
    const counts = aggregateCounts([
      { messages: [], suppressedMessages: [{ severity: 2, ruleId: 'no-undef' }] },
    ]);
    assert.deepEqual(counts, {});
  });

  it('returns an empty tally for empty or undefined results', () => {
    assert.deepEqual(aggregateCounts([]), {});
    assert.deepEqual(aggregateCounts(undefined), {});
  });
});

describe('check-lint-baseline: compareToBaseline', () => {
  it('passes when every rule is at or below baseline', () => {
    const res = compareToBaseline({ 'no-undef': 5, 'no-unused-vars': 3 }, { 'no-undef': 5, 'no-unused-vars': 3 });
    assert.equal(res.ok, true);
    assert.deepEqual(res.violations, []);
    assert.deepEqual(res.decreases, []);
  });

  it('fails and reports the delta when a baselined rule grows', () => {
    const res = compareToBaseline({ 'no-undef': 6 }, { 'no-undef': 5 });
    assert.equal(res.ok, false);
    assert.deepEqual(res.violations, [{ rule: 'no-undef', base: 5, cur: 6 }]);
  });

  it('fails on a rule id absent from the baseline (newly introduced class)', () => {
    const res = compareToBaseline({ 'no-undef': 5, 'no-dupe-keys': 1 }, { 'no-undef': 5 });
    assert.equal(res.ok, false);
    assert.deepEqual(res.violations, [{ rule: 'no-dupe-keys', base: 0, cur: 1 }]);
  });

  it('reports a shrunk rule as a decrease and still passes', () => {
    const res = compareToBaseline({ 'no-undef': 3 }, { 'no-undef': 5 });
    assert.equal(res.ok, true);
    assert.deepEqual(res.decreases, [{ rule: 'no-undef', base: 5, cur: 3 }]);
  });

  it('treats a rule that disappeared as a decrease to zero', () => {
    const res = compareToBaseline({}, { 'no-undef': 2 });
    assert.equal(res.ok, true);
    assert.deepEqual(res.decreases, [{ rule: 'no-undef', base: 2, cur: 0 }]);
  });

  it('tolerates undefined inputs', () => {
    assert.equal(compareToBaseline(undefined, undefined).ok, true);
  });
});

describe('check-lint-baseline: readBaseline / writeBaseline', () => {
  it('round-trips with sorted keys and a trailing newline', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lint-baseline-'));
    const file = path.join(dir, 'lint-baseline.json');
    try {
      writeBaseline({ 'z-rule': 2, 'a-rule': 1 }, file);
      const text = fs.readFileSync(file, 'utf8');
      assert.equal(text.endsWith('\n'), true);
      assert.deepEqual(Object.keys(JSON.parse(text)), ['a-rule', 'z-rule']);
      assert.deepEqual(readBaseline(file), { 'a-rule': 1, 'z-rule': 2 });
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it('reads {} for a missing file (every rule baselines at 0)', () => {
    assert.deepEqual(readBaseline(path.join(os.tmpdir(), 'no-such-baseline-xyz.json')), {});
  });

  it('the committed baseline parses as a flat rule-id → count map', () => {
    const baseline = readBaseline(BASELINE_PATH);
    assert.equal(typeof baseline, 'object');
    for (const [rule, count] of Object.entries(baseline)) {
      assert.equal(typeof rule, 'string');
      assert.equal(typeof count, 'number');
    }
  });
});

describe('check-lint-baseline: reportCheck / parseArgs / total', () => {
  it('FAIL exits 1 and lists each grown rule with its delta', () => {
    const { code, lines } = reportCheck({ 'no-undef': 7, 'eqeqeq': 1 }, { 'no-undef': 5 }, 'npm run lint:baseline -- --update');
    assert.equal(code, 1);
    assert.ok(lines[0].startsWith('lint-baseline: FAIL'));
    assert.ok(lines.includes('  eqeqeq: 1 > baseline 0 (+1)'));
    assert.ok(lines.includes('  no-undef: 7 > baseline 5 (+2)'));
    assert.ok(lines.at(-1).includes('npm run lint:baseline -- --update'));
  });

  it('OK with decreases exits 0 and nudges toward --update', () => {
    const { code, lines } = reportCheck({ 'no-undef': 3 }, { 'no-undef': 5 });
    assert.equal(code, 0);
    assert.ok(lines[0].includes('some rules shrank'));
    assert.ok(lines.includes('  no-undef: 3 < baseline 5 (-2)'));
  });

  it('OK within baseline exits 0 with a totals line', () => {
    const { code, lines } = reportCheck({ 'no-undef': 5 }, { 'no-undef': 5 });
    assert.equal(code, 0);
    assert.deepEqual(lines, ['lint-baseline: OK — 5 errors across 1 rules, within baseline.']);
  });

  it('parseArgs handles --update and --baseline <path>', () => {
    assert.deepEqual(parseArgs([]), { update: false, baseline: BASELINE_PATH });
    assert.equal(parseArgs(['--update']).update, true);
    assert.equal(parseArgs(['--baseline', 'x/y.json']).baseline, path.resolve('x/y.json'));
  });

  it('total sums counts and tolerates undefined', () => {
    assert.equal(total({ a: 2, b: 3 }), 5);
    assert.equal(total(undefined), 0);
  });
});

describe('check-lint-baseline: remediation + capped output (#31)', () => {
  it('(h) FAIL ends with exactly one next: line naming the hint and forbidding a re-baseline', () => {
    const hint = 'npm run lint:baseline -- --update';
    const { code, lines } = reportCheck({ 'no-undef': 7 }, { 'no-undef': 5 }, hint);
    assert.equal(code, 1);
    const nextLines = lines.filter((l) => l.includes('next:'));
    assert.equal(nextLines.length, 1);
    assert.equal(lines.at(-1), nextLines[0]);
    assert.ok(lines.at(-1).startsWith('lint-baseline: next: '));
    assert.ok(lines.at(-1).includes(hint));
    assert.match(lines.at(-1), /do not re-baseline/i);
  });

  it('(i) caps the listed rules and names the detail file', () => {
    const { code, lines, detail } = reportCheck(manyViolations(25), {}, undefined, { detailFile: '/tmp/x.txt' });
    assert.equal(code, 1);
    assert.equal(MAX_LISTED_RULES, 20);
    assert.equal(lines.filter(isRuleLine).length, 20);
    assert.ok(lines.includes('  … and 5 more rules.'));
    assert.ok(lines.includes('Full per-rule list: /tmp/x.txt'));
    assert.equal(detail.length, 25);
    assert.ok(lines.at(-1).startsWith('lint-baseline: next: '));
  });

  it('(j) no truncation note at or under the cap; detail is [] on OK', () => {
    const { lines } = reportCheck(manyViolations(20), {});
    assert.equal(lines.filter(isRuleLine).length, 20);
    assert.ok(!lines.some((l) => l.includes('more rules')));
    assert.deepEqual(reportCheck({ a: 1 }, { a: 1 }).detail, []);
  });

  it('(k) reportLoadFailure exits 2 and ends with a next: line', () => {
    const { code, lines } = reportLoadFailure(new Error('Cannot find module eslint\nstack…'));
    assert.equal(code, 2);
    assert.ok(lines[0].startsWith('lint-baseline: could not run ESLint — Cannot find module eslint'));
    assert.ok(!lines.join('\n').includes('stack…'));
    assert.ok(lines.at(-1).startsWith('lint-baseline: next: '));
    assert.equal(lines.filter((l) => l.includes('next:')).length, 1);
  });

  it('(l) checkAndReport writes the full list to the detail file and caps the console lines', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lint-baseline-detail-'));
    const detailFile = path.join(dir, 'detail.txt');
    try {
      const { code, lines } = checkAndReport(manyViolations(25), {}, { detailFile });
      assert.equal(code, 1);
      assert.equal(lines.filter(isRuleLine).length, 20);
      const written = fs.readFileSync(detailFile, 'utf8');
      assert.ok(written.endsWith('\n'));
      assert.equal(written.trimEnd().split('\n').filter(isRuleLine).length, 25);
      assert.ok(lines.at(-1).startsWith('lint-baseline: next: '));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it('(m) an unwritable detail file degrades to the uncapped list, next: still last', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lint-baseline-detail-'));
    try {
      const { code, lines } = checkAndReport(manyViolations(25), {}, { detailFile: dir });
      assert.equal(code, 1);
      assert.equal(lines.filter(isRuleLine).length, 25);
      assert.ok(lines.some((l) => l.startsWith('lint-baseline: could not write full list (')));
      assert.ok(!lines.some((l) => l.startsWith('Full per-rule list:')));
      assert.ok(lines.at(-1).startsWith('lint-baseline: next: '));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it('checkAndReport writes nothing on OK', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lint-baseline-detail-'));
    const detailFile = path.join(dir, 'detail.txt');
    try {
      const { code } = checkAndReport({ a: 1 }, { a: 1 }, { detailFile });
      assert.equal(code, 0);
      assert.equal(fs.existsSync(detailFile), false);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it('(n) defaultDetailPath is stable per cwd, distinct across cwds, under os.tmpdir()', () => {
    const a = defaultDetailPath('/repo/a');
    assert.equal(a, defaultDetailPath('/repo/a'));
    assert.notEqual(a, defaultDetailPath('/repo/b'));
    assert.equal(path.dirname(a), os.tmpdir());
    assert.match(path.basename(a), /^lint-baseline-[0-9a-f]{8}\.txt$/);
  });
});

describe('check-lint-baseline: exclusive detail file + malformed baseline (#43)', () => {
  const NEXT = 'lint-baseline: next: ';

  it('(o) a pre-existing file at the detail path is never overwritten; output degrades', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lint-baseline-detail-'));
    const detailFile = path.join(dir, 'detail.txt');
    try {
      fs.writeFileSync(detailFile, 'planted\n');
      const { code, lines } = checkAndReport(manyViolations(25), {}, { detailFile });
      assert.equal(code, 1);
      assert.equal(fs.readFileSync(detailFile, 'utf8'), 'planted\n');
      assert.equal(lines.filter(isRuleLine).length, 25);
      assert.ok(lines.some((l) => l.startsWith('lint-baseline: could not write full list (')));
      assert.ok(!lines.some((l) => l.startsWith('Full per-rule list:')));
      assert.ok(lines.at(-1).startsWith(NEXT));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it('(p) a pre-existing symlink at the detail path is never followed', (t) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lint-baseline-detail-'));
    const victim = path.join(dir, 'victim.txt');
    const detailFile = path.join(dir, 'detail.txt');
    try {
      fs.writeFileSync(victim, 'victim\n');
      try {
        fs.symlinkSync(victim, detailFile, 'file');
      } catch (err) {
        if (err?.code === 'EPERM' || err?.code === 'EACCES') {
          t.skip(`cannot create symlinks here (${err.code})`);
          return;
        }
        throw err;
      }
      const { code, lines } = checkAndReport(manyViolations(25), {}, { detailFile });
      assert.equal(code, 1);
      assert.equal(fs.readFileSync(victim, 'utf8'), 'victim\n');
      assert.equal(lines.filter(isRuleLine).length, 25);
      assert.ok(lines.some((l) => l.startsWith('lint-baseline: could not write full list (')));
      assert.ok(lines.at(-1).startsWith(NEXT));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it('(q) a detail-file factory is called only on FAIL and its path is printed', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lint-baseline-detail-'));
    const target = path.join(dir, 'detail.txt');
    let calls = 0;
    const factory = () => {
      calls += 1;
      return target;
    };
    try {
      assert.equal(checkAndReport({ a: 1 }, { a: 1 }, { detailFile: factory }).code, 0);
      assert.equal(calls, 0);
      const { code, lines } = checkAndReport(manyViolations(25), {}, { detailFile: factory });
      assert.equal(code, 1);
      assert.equal(calls, 1);
      assert.ok(lines.includes(`Full per-rule list: ${target}`));
      assert.equal(lines.filter(isRuleLine).length, 20);
      assert.equal(fs.readFileSync(target, 'utf8').trimEnd().split('\n').filter(isRuleLine).length, 25);
      assert.ok(lines.at(-1).startsWith(NEXT));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it('(r) createDetailFile returns detail.txt in a fresh private lint-baseline-* directory', () => {
    const a = createDetailFile();
    const b = createDetailFile();
    try {
      assert.equal(typeof a, 'string');
      assert.equal(path.basename(a), 'detail.txt');
      assert.equal(path.dirname(path.dirname(a)), os.tmpdir());
      assert.match(path.basename(path.dirname(a)), /^lint-baseline-.+/);
      assert.ok(fs.statSync(path.dirname(a)).isDirectory());
      assert.equal(fs.existsSync(a), false);
      assert.notEqual(path.dirname(a), path.dirname(b));
    } finally {
      for (const p of [a, b]) if (typeof p === 'string') fs.rmSync(path.dirname(p), { recursive: true, force: true });
    }
  });

  it('(s) a throwing detail-file factory degrades to the uncapped list, next: last', () => {
    const { code, lines } = checkAndReport(manyViolations(25), {}, {
      detailFile: () => {
        throw new Error('ENOSPC: no space left\nsecond line');
      },
    });
    assert.equal(code, 1);
    assert.equal(lines.filter(isRuleLine).length, 25);
    assert.ok(lines.some((l) => l.startsWith('lint-baseline: could not write full list (ENOSPC')));
    assert.ok(!lines.some((l) => l.includes('second line')));
    assert.ok(lines.at(-1).startsWith(NEXT));
  });

  it('(t) readBaseline throws a one-line, file-naming Error on a malformed or unreadable baseline', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lint-baseline-bad-'));
    try {
      const cases = { 'bad.json': '{ not json', 'arr.json': '[]', 'neg.json': '{"a":-1}', 'str.json': '{"a":"x"}', 'nul.json': 'null', 'frac.json': '{"a":1.5}' };
      const files = Object.entries(cases).map(([name, text]) => {
        const file = path.join(dir, name);
        fs.writeFileSync(file, text);
        return file;
      });
      files.push(dir); // a directory: exists but cannot be read as a file
      for (const file of files) {
        let caught = null;
        try {
          readBaseline(file);
        } catch (err) {
          caught = err;
        }
        assert.ok(caught instanceof Error, `expected a throw for ${file}`);
        assert.ok(!caught.message.includes('\n'), `one line for ${file}: ${caught.message}`);
        assert.ok(caught.message.includes(file), `names the file: ${caught.message}`);
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it('(u) reportBaselineFailure exits 2 with a one-line reason and one trailing next: line', () => {
    const { code, lines } = reportBaselineFailure(new Error('baseline x is not valid JSON\n    at stack'), 'x.json');
    assert.equal(code, 2);
    assert.ok(lines[0].startsWith('lint-baseline: could not read baseline — baseline x is not valid JSON'));
    assert.ok(!lines.join('\n').includes('    at '));
    assert.equal(lines.filter((l) => l.includes('next:')).length, 1);
    assert.ok(lines.at(-1).startsWith(NEXT));
    assert.ok(lines.at(-1).includes('x.json'));
  });

  it('(w) reportBaselineFailure masks control characters in the path so next: stays the single last line', () => {
    const { lines } = reportBaselineFailure(new Error('x'), 'a\nb\rc.json');
    const split = lines.join('\n').split(/\r?\n|\r/);
    assert.equal(split.length, 2);
    assert.ok(lines.every((l) => !l.includes('\n') && !l.includes('\r')));
    assert.ok(split.at(-1).startsWith(NEXT));
    assert.ok(split.at(-1).includes('a?b?c.json'));
  });

  it('(v) the CLI exits 2 on a malformed baseline with no stack trace (no ESLint needed)', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lint-baseline-cli-'));
    try {
      const bad = path.join(dir, 'bad.json');
      fs.writeFileSync(bad, '{ not json');
      const res = spawnSync(process.execPath, [SCRIPT, '--baseline', bad], { cwd: dir, encoding: 'utf8' });
      assert.equal(res.status, 2);
      const errLines = res.stderr.trimEnd().split(/\r?\n/);
      assert.ok(errLines[0].startsWith('lint-baseline: could not read baseline — '), res.stderr);
      assert.ok(errLines.at(-1).startsWith(NEXT), res.stderr);
      assert.ok(!res.stderr.includes('SyntaxError'), res.stderr);
      assert.ok(!/^\s+at /m.test(res.stderr), res.stderr);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

/**
 * A temp repo at `<parentDir>/<name>` holding a copy of the script under
 * `sdlc/tools/`, a stub ESLint package, and an empty `sub/` directory. The stub
 * reports one `stub/at-root` error only when linting a directory that has
 * `sdlc/tools/` (the repository root), and nothing from anywhere narrower.
 */
function makeStubRepo(parentDir, name) {
  const root = path.join(parentDir, name);
  const tools = path.join(root, 'sdlc', 'tools');
  fs.mkdirSync(tools, { recursive: true });
  fs.copyFileSync(SCRIPT, path.join(tools, 'check-lint-baseline.mjs'));
  const eslintDir = path.join(root, 'node_modules', 'eslint');
  fs.mkdirSync(eslintDir, { recursive: true });
  fs.writeFileSync(
    path.join(eslintDir, 'package.json'),
    JSON.stringify({ name: 'eslint', version: '0.0.0-stub', type: 'module', main: 'index.js' }),
  );
  fs.writeFileSync(
    path.join(eslintDir, 'index.js'),
    [
      "import fs from 'fs';",
      "import path from 'path';",
      'export class ESLint {',
      '  constructor(opts) { this.cwd = opts.cwd; }',
      '  async lintFiles() {',
      "    return fs.existsSync(path.join(this.cwd, 'sdlc', 'tools'))",
      "      ? [{ messages: [{ severity: 2, ruleId: 'stub/at-root' }] }]",
      '      : [];',
      '  }',
      '}',
      '',
    ].join('\n'),
  );
  fs.mkdirSync(path.join(root, 'sub'));
  return { root, script: path.join(tools, 'check-lint-baseline.mjs'), baseline: path.join(tools, 'lint-baseline.json') };
}

describe('check-lint-baseline: loader, root and arguments (#104)', () => {
  const NEXT = 'lint-baseline: next: ';
  const OK_LINE = 'lint-baseline: OK — 1 errors across 1 rules, within baseline.';

  for (const name of ['hash#dir', 'pct%41dir']) {
    it(`(x) loads a stub ESLint from a repository path containing ${name.includes('#') ? '#' : '%'} and runs`, async () => {
      const parent = fs.mkdtempSync(path.join(os.tmpdir(), 'lint-baseline-url-'));
      try {
        const repo = makeStubRepo(parent, name);
        fs.writeFileSync(repo.baseline, '{"stub/at-root":1}\n');
        const res = spawnSync(process.execPath, [repo.script], { cwd: repo.root, encoding: 'utf8' });
        assert.equal(res.status, 0, res.stderr);
        assert.equal(res.stdout.trimEnd(), OK_LINE);
        assert.equal(typeof (await loadESLint(repo.root)), 'function');
      } finally {
        fs.rmSync(parent, { recursive: true, force: true });
      }
    });
  }

  it('(y) a run from a subdirectory lints the repository root, same as a run from the root', () => {
    const parent = fs.mkdtempSync(path.join(os.tmpdir(), 'lint-baseline-root-'));
    try {
      const repo = makeStubRepo(parent, 'repo');
      fs.writeFileSync(repo.baseline, '{"stub/at-root":1}\n');
      const fromRoot = spawnSync(process.execPath, [repo.script], { cwd: repo.root, encoding: 'utf8' });
      const fromSub = spawnSync(process.execPath, [repo.script], { cwd: path.join(repo.root, 'sub'), encoding: 'utf8' });
      assert.equal(fromRoot.status, 0, fromRoot.stderr);
      assert.equal(fromSub.status, 0, fromSub.stderr);
      assert.equal(fromSub.stdout, fromRoot.stdout);
      assert.equal(fromSub.stdout.trimEnd(), OK_LINE);
      assert.ok(!fromRoot.stdout.includes('--update') && !fromSub.stdout.includes('--update'), fromSub.stdout);
    } finally {
      fs.rmSync(parent, { recursive: true, force: true });
    }
  });

  it('(z) a missing baseline exits 2 naming the file, distinct from the new-errors failure', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lint-baseline-missing-'));
    try {
      const absent = path.join(dir, 'absent.json');
      const res = spawnSync(process.execPath, [SCRIPT, '--baseline', absent], { cwd: dir, encoding: 'utf8' });
      assert.equal(res.status, 2, res.stderr);
      const errLines = res.stderr.trimEnd().split(/\r?\n/);
      assert.ok(errLines[0].startsWith('lint-baseline: baseline not found — '), res.stderr);
      assert.ok(errLines[0].includes(absent), res.stderr);
      assert.ok(errLines.at(-1).startsWith(NEXT), res.stderr);
      assert.ok(errLines.at(-1).includes('--baseline'), res.stderr);
      assert.ok(!res.stderr.includes('FAIL — new ESLint errors'), res.stderr);
      assert.ok(!fs.existsSync(absent));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it('(z) reportMissingBaseline masks control characters and keeps two lines', () => {
    const { code, lines } = reportMissingBaseline('a\nb\rc.json');
    assert.equal(code, 2);
    assert.equal(lines.length, 2);
    assert.ok(lines[0].includes('a?b?c.json'), lines[0]);
    assert.ok(lines.every((l) => !/[\u0000-\u001f]/.test(l)));
    assert.ok(lines[1].startsWith(NEXT));
  });

  it('(aa) a valueless --baseline exits 2 with its own message', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lint-baseline-args-'));
    try {
      for (const args of [['--baseline'], ['--baseline', '--update']]) {
        const res = spawnSync(process.execPath, [SCRIPT, ...args], { cwd: dir, encoding: 'utf8' });
        assert.equal(res.status, 2, `${args.join(' ')}: ${res.stderr}`);
        const errLines = res.stderr.trimEnd().split(/\r?\n/);
        assert.equal(errLines[0], 'lint-baseline: bad arguments — --baseline needs a path', res.stderr);
        assert.ok(errLines.at(-1).startsWith(NEXT), res.stderr);
        assert.ok(!/^\s+at /m.test(res.stderr), res.stderr);
      }
      assert.throws(() => parseArgs(['--baseline']), /--baseline needs a path/);
      assert.throws(() => parseArgs(['--baseline', '--update']), /--baseline needs a path/);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it('(aa) reportUsageFailure exits 2 with a masked first line and one next: line', () => {
    const { code, lines } = reportUsageFailure(new Error('bad\u0007thing\n    at stack'));
    assert.equal(code, 2);
    assert.equal(lines.length, 2);
    assert.equal(lines[0], 'lint-baseline: bad arguments — bad?thing');
    assert.ok(lines[1].startsWith(NEXT));
  });

  it('(bb) reportBaselineFailure masks control characters on the first line too', () => {
    const file = 'a\u0007b\tc.json';
    const { lines } = reportBaselineFailure(new Error(`baseline ${file} is not valid JSON`), file);
    assert.equal(lines.length, 2);
    assert.ok(lines[0].includes('a?b?c.json'), lines[0]);
    assert.ok(lines.every((l) => !/[\u0000-\u001f\u007f-\u009f]/.test(l)), JSON.stringify(lines));
  });

  it('(cc) the re-baseline hint is carried into the next: line', () => {
    const hint = 'node sdlc/tools/check-lint-baseline.mjs --update --baseline .sdlc/lint-baseline.json';
    assert.ok(reportBaselineFailure(new Error('x'), 'x.json', hint).lines.at(-1).includes(hint));
    assert.ok(String(reportMissingBaseline('x.json', hint).lines.at(-1)).includes(hint));
  });
});

describe('check-lint-baseline: lintRepo', () => {
  it('drives an injected ESLint class with cache:false and lints "."', async () => {
    const seen = {};
    class FakeESLint {
      constructor(opts) {
        seen.opts = opts;
      }
      async lintFiles(patterns) {
        seen.patterns = patterns;
        return [{ messages: [{ severity: 2, ruleId: 'no-undef' }] }];
      }
    }
    const results = await lintRepo('/x/repo', { overrideConfigFile: true }, FakeESLint);
    assert.deepEqual(aggregateCounts(results), { 'no-undef': 1 });
    assert.equal(seen.opts.cache, false);
    assert.equal(seen.opts.cwd, '/x/repo');
    assert.equal(seen.opts.overrideConfigFile, true);
    assert.deepEqual(seen.patterns, ['.']);
  });

  it('rejects (not crashes) when ESLint cannot be resolved from cwd', async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lint-baseline-noeslint-'));
    try {
      await assert.rejects(() => lintRepo(dir));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
