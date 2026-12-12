"""Pure verification report and reply tests."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from verify.core import select_cases, parse_replies, case_result, build_report, new_executor


def case(cid='R1', method='command', sha='same'):
    return dict(id=cid, method=method, sha256=sha, title='用例', command='true', steps='操作', expected='成功')


class VerifyTest(unittest.TestCase):
    def test_selection(self):
        base = {'cases': [case(), case('R2')]}
        head = {'cases': [case(), case('R2', sha='new'), case('R3', 'manual'), case('R4', 'ai-operate')]}
        groups = select_cases(base, head)
        self.assertEqual([c['id'] for c in groups['auto']], ['R1'])
        self.assertEqual([c['id'] for c in groups['confirm']], ['R2'])
        self.assertEqual([c['id'] for c in groups['manual']], ['R3'])
        self.assertEqual(len(select_cases(None, head)['confirm']), 2)

    def test_replies(self):
        def comment(cid, body, owner=1, edited=False):
            return dict(id=cid, body=body, user={'id': owner}, html_url='https://example.test/'+str(cid),
                        created_at='a', updated_at='b' if edited else 'a')
        comments = [comment(1, 'R1 通过'), comment(3, 'R1 通过', owner=2),
                    comment(4, 'R1 通过', edited=True), comment(5, '确认执行 R5、R6,R7\nR2 通过\nR3 不通过：说明\n意见：文字\n意见 R2：建议'),
                    comment(6, 'R2 不通过:最新')]
        replies = parse_replies(comments, 1, 2)
        self.assertNotIn('R1', replies['results'])
        self.assertEqual(replies['confirmed'], {'R5', 'R6', 'R7'})
        self.assertEqual(replies['results']['R2']['detail'], '最新')
        self.assertEqual(replies['results']['R2']['comment']['id'], 6)
        self.assertEqual(replies['results']['R3']['result'], 'fail')
        self.assertEqual([n['location'] for n in replies['notes']], [None, 'R2'])

    def test_results(self):
        evidence = dict(type='log', path='R1.log', sha256='a'*64, source=None)
        ok = {'exit': 0, 'timeout': False}
        bad = {'exit': 1, 'timeout': False}
        self.assertEqual(case_result(case(), ok, [evidence])['result'], 'pass')
        result = case_result(case(), bad, [evidence], bad, [evidence], 'base')
        self.assertEqual((result['result'], result['baselineCommit'], len(result['evidence'])), ('baseline-fail', 'base', 2))
        self.assertEqual(case_result(case(), bad, [evidence], ok)['failCategory'], 'check-failure')
        self.assertEqual(case_result(case(), {'exit': None, 'timeout': True}, [evidence])['failCategory'], 'run-failure')
        quote = dict(evidence, type='user-quote', source='https://example.test/comment')
        result = case_result(case(method='manual'), evidence=[quote], reply={'result': 'fail', 'detail': '错误'})
        self.assertEqual(result['failCategory'], 'user-bug')
        self.assertEqual(result['evidence'][0]['source'], quote['source'])

    def test_report(self):
        doc = dict(document='tasks/m/regression.md', sha256='d'*64, cases=[case()])
        passed = case_result(case(), {'exit': 0}, [])
        for results, notes, verdict in [([passed], [], 'pass'), ([passed], [{'title': '意见'}], 'pass-with-notes'),
                                        ([dict(passed, result='fail')], [], 'fail')]:
            report = build_report('m', doc, 'base', 'head', 'patch', new_executor(), results, notes)
            self.assertEqual(report['verdict'], verdict)
            self.assertEqual(set(report), {'schema', 'module', 'usage', 'regression', 'base', 'head', 'patchId', 'executor', 'verdict', 'cases', 'notes'})
        self.assertNotEqual(new_executor()['sessionId'], new_executor()['sessionId'])


class AiOperateTest(unittest.TestCase):
    def test_ai_and_manual_are_separate_even_for_changed_cases(self):
        base = {'cases': [case('R1', 'ai-operate')]}
        ai = [case('R1', 'ai-operate', sha='changed'), case('R2', 'ai-operate')]
        manual = case('R3', 'manual')
        self.assertEqual(select_cases(base, {'cases': [manual, *ai]}),
                         {'auto': [], 'confirm': [], 'manual': [manual], 'ai': ai})

    def test_delegate_result_and_evidence_are_in_report(self):
        entry = case(method='ai-operate')
        doc = dict(document='tasks/m/regression.md', sha256='d'*64, cases=[entry])
        evidence = dict(type='log', path='R1-delegate.log', sha256='a'*64, source=None)
        for outcome, category in [('pass', None), ('fail', 'check-failure')]:
            with self.subTest(outcome=outcome):
                execution = dict(executor='delegate:codex', result=outcome, evidence=[evidence], exit=0)
                result = case_result(entry, execution)
                report = build_report('m', doc, 'base', 'head', 'patch', new_executor(), [result], [])
                self.assertEqual(report['verdict'], outcome)
                self.assertEqual(report['cases'], [dict(id='R1', method='ai-operate', result=outcome,
                    failCategory=category, baselineCommit=None, evidence=[evidence], executor='delegate:codex', exit=0)])


def _find_spec_guard_plugin():
    candidates = []
    cache_dir = Path.home() / '.claude/plugins/cache/spec-guard-marketplace/spec-guard'
    try:
        if cache_dir.is_dir():
            for entry in cache_dir.iterdir():
                if entry.is_dir() and (entry / 'hooks/verification.py').is_file():
                    parts = tuple(int(p) for p in entry.name.lstrip('vV').split('.') if p.isdigit())
                    candidates.append((parts, entry.name, entry))
    except OSError:
        pass
    if candidates:
        return max(candidates, key=lambda item: (item[0], item[1]))[2]
    agy_dir = Path.home() / '.gemini/config/plugins/spec-guard'
    try:
        if (agy_dir / 'hooks/verification.py').is_file():
            return agy_dir
    except OSError:
        pass
    return None


PLUGIN = _find_spec_guard_plugin()

_SG_REQ = """# a

<!-- spec-guard: review approved -->
<!-- spec-guard: flow v2 tier=normal -->

## 目标

不涉及

## 给谁用

不涉及

## 使用场景

不涉及

## 业务规则和异常情形

不涉及

## 不做什么

不涉及

## 成功标准

- **S1** 能做到 S1

## 待定问题

不涉及

## 外部审查意见

<!-- spec-guard: requirement-review reviewer=none sha256=000000000000 reason=测试夹具 -->

## 并行边界

- 独占：`src/a/`
"""

_SG_REGRESSION = """# Regression

## Cases

### R1: save
- Steps: open, save
- Expected: saved
- Method: ai-operate
- Evidence: screenshot

### R2: confirm by hand
- Steps: look
- Expected: same
- Method: manual
- Evidence: user quote

### R3: old export
- Steps: export
- Expected: same as before
- Method: command
- Command: `make export`
- Evidence: log

## Success criteria coverage

| Criterion | Cases |
|---|---|
| S1 | R1 |

## Affected existing features

不涉及
"""


def _git(root, *args):
    env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null')
    return subprocess.run(['git', '-C', str(root), '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
                          capture_output=True, text=True, check=True, env=env).stdout.strip()


def _run_sg(root, *args, session=None):
    env = {k: v for k, v in os.environ.items() if k not in ('CLAUDE_CODE_SESSION_ID', 'CODEX_THREAD_ID')}
    env['GIT_CONFIG_GLOBAL'] = '/dev/null'
    if session:
        env['CLAUDE_CODE_SESSION_ID'] = session
    return subprocess.run([sys.executable, '-B', str(PLUGIN / 'hooks/verification.py'), *args, '--project', str(root)],
                          capture_output=True, text=True, env=env)


def _patch_id(root, base, head):
    env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null')
    diff = subprocess.run(['git', '-C', str(root), 'diff', base, head], capture_output=True, check=True, env=env).stdout
    out = subprocess.run(['git', '-C', str(root), 'patch-id', '--stable'], input=diff, capture_output=True, check=True,
                         env=env).stdout
    return out.decode().split()[0]


class _FixtureRepo:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        _git(self.root, 'init', '-q', '-b', 'main')
        self.write('spec/CAPABILITY-MAP.md',
                   '# Capability Map: t\n\n| Module id | Responsibility | Depends on |\n|---|---|---|\n'
                   '| a | x | — |\n\nBuild order: a\n')
        self.write('spec/a.md', _SG_REQ)
        self.write('tasks/a/regression.md', _SG_REGRESSION)
        self.write('src/x.py', 'x = 1\n')
        _git(self.root, 'add', '-A')
        _git(self.root, 'commit', '-qm', 'base')
        self.base = _git(self.root, 'rev-parse', 'HEAD')
        _git(self.root, 'switch', '-q', '-c', 'feature')
        self.write('src/x.py', 'x = 2\n')
        _git(self.root, 'add', '-A')
        _git(self.root, 'commit', '-qm', 'change')
        self.head = _git(self.root, 'rev-parse', 'HEAD')

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')

    def close(self):
        self.tmp.cleanup()


@unittest.skipUnless(
    PLUGIN is not None and (PLUGIN / 'hooks/verification.py').is_file() and (PLUGIN / 'hooks/regression_view.py').is_file(),
    '本机没有可用的 spec-guard 插件缓存（CI 不安装插件）',
)
class RealContractTest(unittest.TestCase):
    """Reports built by verify/core.py, with evidence laid out like ~/.autopilot/evidence (outside the project,
    paths relative to the report), must stand under installed spec-guard's own `verification.py check`."""

    def setUp(self):
        # Use a self-contained fixture repo; installed plugin caches omit test_verification.py since v0.104.0.
        self.run_sg, self.repo = _run_sg, _FixtureRepo()
        self.addCleanup(self.repo.close)
        self.assertEqual(_run_sg(self.repo.root, 'author', '--module', 'a', session='author-test').returncode, 0)
        done = subprocess.run(
            [sys.executable, '-B', str(PLUGIN / 'hooks/regression_view.py'), '--json', '--project',
             str(self.repo.root), '--module', 'a'],
            capture_output=True, text=True, env=dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null'),
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.doc = json.loads(done.stdout)
        self.patch = _patch_id(self.repo.root, self.repo.base, self.repo.head)
        self.folder = Path(tempfile.mkdtemp(prefix='autopilot-evidence-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(self.folder, ignore_errors=True))
        self.report_path = self.folder/(self.patch + '.verification.json')

    def evidence(self, name, text, kind='log', source=None):
        path = self.folder/(self.patch + '.logs')/name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode('utf-8'))
        return dict(type=kind, path=os.path.relpath(path, self.folder),
                    sha256=hashlib.sha256(text.encode('utf-8')).hexdigest(), source=source)

    def check(self, head_exit, base_exit, reply_word, note=True):
        comment = dict(id=5, body='', user={'id': 1}, html_url='https://example.test/c/5', created_at='t', updated_at='t')
        comment['body'] = 'R1 通过\nR2 %s' % reply_word + ('\n意见 R2：列名可以更清楚' if note else '')
        replies = parse_replies([comment], 1, 0)
        cases = []
        for entry in self.doc['cases']:
            cid = entry['id']
            if entry['method'] in ('manual', 'ai-operate'):
                quote = self.evidence(cid + '-quote.txt', comment['body'], 'user-quote', comment['html_url'])
                cases.append(case_result(entry, evidence=[quote], reply=replies['results'][cid]))
                continue
            ev = self.evidence(cid + '.log', 'head run\n')
            base_ev = [self.evidence(cid + '-base.log', 'base run\n')] if head_exit else []
            baseline = {'exit': base_exit, 'timeout': False} if head_exit else None
            cases.append(case_result(entry, {'exit': head_exit, 'timeout': False}, [ev], baseline, base_ev, self.repo.base))
        report = build_report('a', self.doc, self.repo.base, self.repo.head, self.patch, new_executor(), cases,
                              replies['notes'])
        self.report_path.write_text(json.dumps(report, ensure_ascii=False), encoding='utf-8')
        checked = self.run_sg(self.repo.root, 'check', '--module', 'a', '--report', str(self.report_path), '--json')
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        out = json.loads(checked.stdout)
        self.assertEqual((out['established'], out['unverified']), (True, []), out)
        return report

    def test_pass_with_notes_and_baseline_fail_stand(self):
        report = self.check(1, 1, '通过')
        self.assertEqual(report['verdict'], 'pass-with-notes')
        self.assertIn('baseline-fail', [c['result'] for c in report['cases']])

    def test_fail_report_stands(self):
        report = self.check(1, 0, '不通过：页面打不开')
        self.assertEqual(report['verdict'], 'fail')
        self.assertEqual(sorted(c['failCategory'] for c in report['cases'] if c['result'] == 'fail'),
                         ['check-failure', 'user-bug'])

    def test_all_pass_stands(self):
        self.assertEqual(self.check(0, None, '通过')['verdict'], 'pass-with-notes')
        self.assertEqual(self.check(0, None, '通过', note=False)['verdict'], 'pass')

    def test_baseline_fail_without_notes_is_plain_pass(self):
        report = self.check(1, 1, '通过', note=False)
        self.assertEqual(report['verdict'], 'pass')
        self.assertIn('baseline-fail', [c['result'] for c in report['cases']])
