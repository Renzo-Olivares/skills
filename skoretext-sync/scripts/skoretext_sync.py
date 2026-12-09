#!/usr/bin/env python3
"""Keeps a Skia Gerrit CL chain and the Flutter branches built on it in sync.

Run `skoretext_sync.py -h` for the commands. Machine-specific settings live in
`<home>/config.json` (written by `init`), where <home> is $SKORETEXT_SYNC_HOME
or ~/skoretext-sync. Requires Python 3.8+ and git; uses only the standard library.

Exit codes: 0 done, 2 error, 3 needs the agent (resolve, then `continue`),
4 finished what it could but some branches wait for the user.
"""
import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

EXIT_OK, EXIT_ERROR, EXIT_NEEDS_AGENT, EXIT_NEEDS_USER = 0, 2, 3, 4
REF_NS = 'refs/skoretext-sync'
TIP_REF = REF_NS + '/tip'
DNS_RE = re.compile(r'do[\s_-]*not[\s_-]*submit', re.I)
SKIA_REV_RE = re.compile(r"^(\s*'skia_revision':\s*')[^']*(')", re.M)
MARKER_RE = re.compile(r'^(<<<<<<<|>>>>>>>)( |$)', re.M)
DONE = ('pushed', 'unchanged', 'blocked')

DEFAULT_CONFIG = {
    'gerrit_host': 'https://skia-review.googlesource.com',
    'gerrit_project': 'skia',
    'skia_fetch_url': 'https://skia.googlesource.com/skia.git',
    'tip_change': None,
    'skia': {'repo': None, 'origin': 'origin', 'upstream': 'upstream',
             'main': 'main', 'branch': 'skoretext'},
    'flutter': {'repo': None, 'origin': 'origin', 'upstream': 'upstream',
                'main': 'master', 'base_branch': 'skoretext',
                'derived_branches': ['skoretext-enabled-test-verification',
                                     'skunicode_apple-enabled-test-verification'],
                'custom_branch': 'skoretext-custom',
                # Optional branch that sits directly on upstream and carries no pin. When
                # set, the base branch is built on it instead of on upstream, and the
                # branches listed with it are built on it the way derived branches are
                # built on the base branch.
                'foundation_branch': None,
                'foundation_derived_branches': []},
    'fork_deps_url': None,
    'max_age_days': 1,
    'keep_days': 30,
    # 'run' lets the repository's pre-push hook run when pushing from a sync worktree.
    # 'skip' turns it off for those pushes; use it only when the hook cannot run there.
    'push_hooks': 'run',
    # 'sync' runs `gclient sync` in the Flutter sync worktree so that the checks that need
    # the engine's dependencies (engine formatting, gn_test.py) can run. 'none' keeps a
    # plain checkout and leaves those checks to CI.
    'engine_deps': 'sync',
    'gclient': 'gclient',
    # False leaves the Skia fork (its main and chain branch) and the Flutter custom
    # branch alone and syncs only the Flutter base and derived branches.
    'sync_skia_fork': True,
    'python': 'python3',
    # Test files that also run whenever the branch changes Dart code in their package,
    # because they check package-wide rules that the changed test files do not cover.
    'extra_tests': ['packages/flutter_tools/test/general.shard/args_test.dart'],
    # Path of the Skia dependency entry in the Flutter DEPS file.
    'skia_dep_path': 'engine/src/flutter/third_party/skia',
    'name_check_dirs': ['engine/src/flutter/skia/modules/skparagraph',
                        'engine/src/flutter/skia/modules/skunicode'],
}


class Fatal(Exception):
    """Unexpected failure; the run cannot continue."""


class NeedsAgent(Exception):
    """A step needs judgement: a conflict or a failed check."""

    def __init__(self, unit, kind, detail):
        Exception.__init__(self, kind)
        self.unit, self.kind, self.detail = unit, kind, detail


class Blocked(Exception):
    """A branch cannot proceed without the user."""


# --------------------------------------------------------------------------- helpers

def log(msg):
    sys.stderr.write(msg + '\n')
    sys.stderr.flush()


def now():
    return datetime.datetime.now().astimezone()


def home_dir():
    return os.path.expanduser(os.environ.get('SKORETEXT_SYNC_HOME', '~/skoretext-sync'))


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path) as f:
        return json.load(f)


def save_json(path, data):
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write('\n')
    os.replace(tmp, path)


def git(repo, *args, **kw):
    check = kw.pop('check', True)
    env = dict(os.environ)
    env.update({'GIT_EDITOR': 'true', 'GIT_SEQUENCE_EDITOR': 'true', 'GIT_TERMINAL_PROMPT': '0'})
    p = subprocess.run(['git', '-C', repo] + list(args), stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, universal_newlines=True, env=env)
    if check and p.returncode != 0:
        raise Fatal('git %s (in %s) failed:\n%s' % (' '.join(args), repo,
                                                     (p.stderr or p.stdout).strip()))
    return p


def wgit(wt, *args, **kw):
    """git for local work in a sync worktree, with repository hooks off.

    The sync worktrees are plain checkouts. Hooks that expect a fully provisioned
    tree (Flutter's need the engine's own Dart SDK) cannot run there, and the
    checkout, merge and rebase hooks only print reminders. The pre-push hook is
    handled separately; see `push_hooks` in the config.
    """
    return git(wt, '-c', 'core.hooksPath=/dev/null', *args, **kw)


def out(repo, *args):
    return git(repo, *args).stdout.strip()


def ok(repo, *args):
    return git(repo, *args, check=False).returncode == 0


def rev(repo, name):
    p = git(repo, 'rev-parse', '-q', '--verify', name + '^{commit}', check=False)
    return p.stdout.strip() if p.returncode == 0 else None


def subject(repo, commit):
    return out(repo, 'log', '-1', '--format=%s', commit)


def is_ancestor(repo, a, b):
    return ok(repo, 'merge-base', '--is-ancestor', a, b)


def worktrees(repo):
    """Returns [(path, branch-or-None)] for every worktree of repo."""
    result, path = [], None
    for line in out(repo, 'worktree', 'list', '--porcelain').splitlines() + ['']:
        if line.startswith('worktree '):
            path, branch = line[len('worktree '):], None
        elif line.startswith('branch refs/heads/'):
            branch = line[len('branch refs/heads/'):]
        elif line == '' and path:
            result.append((path, branch))
            path = None
    return result


def is_dirty(path):
    return bool(out(path, 'status', '--porcelain', '--untracked-files=no'))


def change_ref(number, patchset):
    return 'refs/changes/%02d/%d/%d' % (number % 100, number, patchset)


# --------------------------------------------------------------------------- Gerrit

class Gerrit(object):
    def __init__(self, cfg):
        self.host = cfg['gerrit_host'].rstrip('/')
        self.project = urllib.parse.quote(cfg['gerrit_project'], safe='')

    def get(self, path):
        last = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(self.host + path, timeout=30) as r:
                    body = r.read().decode('utf-8')
                return json.loads(body[body.index('\n') + 1:])
            except (urllib.error.URLError, ValueError, OSError) as e:
                last = e
                time.sleep(2 * (attempt + 1))
        raise Fatal('Gerrit request failed: %s%s: %s' % (self.host, path, last))

    def change(self, number):
        return self.get('/changes/%s~%d?o=CURRENT_REVISION&o=CURRENT_COMMIT' %
                        (self.project, number))

    def related(self, number):
        return self.get('/changes/%s~%d/revisions/current/related' %
                        (self.project, number)).get('changes', [])


def _entry(c):
    number, ps = c['_change_number'], c['_revision_number']
    parents = c['commit'].get('parents') or [{}]
    return {'change': number, 'patchset': ps, 'current_patchset': c['_current_revision_number'],
            'commit': c['commit']['commit'], 'parent': parents[0].get('commit'),
            'subject': c['commit']['subject'], 'status': c.get('status', 'NEW'),
            'ref': change_ref(number, ps)}


def _entry_from_detail(d):
    sha = d['current_revision']
    r = d['revisions'][sha]
    parents = r['commit'].get('parents') or [{}]
    return {'change': d['_number'], 'patchset': r['_number'], 'current_patchset': r['_number'],
            'commit': sha, 'parent': parents[0].get('commit'), 'subject': d['subject'],
            'status': d['status'], 'ref': r['ref']}


def _walk_down(gerrit, number):
    """Returns (detail, related, chain) with chain ordered bottom to top."""
    d = gerrit.change(number)
    rel = [_entry(c) for c in gerrit.related(number)]
    by_commit = dict((e['commit'], e) for e in rel)
    chain, sha = [], d['current_revision']
    while sha in by_commit:
        chain.append(by_commit[sha])
        sha = by_commit[sha]['parent']
    if not chain:
        chain = [_entry_from_detail(d)]
    chain.reverse()
    return d, rel, chain


def discover(cfg, tip_change):
    """Finds the chain under the tip CL. Returns a plan dict; plan['stop'] is set
    when the whole run must stop for the user."""
    gerrit = Gerrit(cfg)
    notes, tip = [], tip_change
    while True:
        d, rel, chain = _walk_down(gerrit, tip)
        kids = [e for e in rel if e['parent'] == d['current_revision'] and
                e['patchset'] == e['current_patchset'] and e['status'] == 'NEW']
        for e in kids:
            if DNS_RE.search(e['subject']):
                notes.append('Left out DO NOT SUBMIT CL %d on top of the tip: %s' %
                             (e['change'], e['subject']))
        real = [e for e in kids if not DNS_RE.search(e['subject'])]
        if len(real) == 1:
            notes.append('Tip advanced from CL %d to CL %d (%s)' %
                         (tip, real[0]['change'], real[0]['subject']))
            tip = real[0]['change']
            continue
        break
    top = _entry_from_detail(d)
    plan = {'tip_change': tip, 'tip_patchset': top['patchset'], 'tip_ref': top['ref'],
            'tip_commit': top['commit'], 'tip_subject': top['subject'], 'notes': notes,
            'stop': None, 'skia_block': None, 'latest_block': None,
            'as_built': [], 'latest': [], 'newer_patchsets': []}
    if len(real) > 1:
        plan['stop'] = 'The stack splits above CL %d into CLs %s. Choose the new tip.' % (
            tip, ', '.join(str(e['change']) for e in real))
        return plan
    if d['status'] != 'NEW':
        plan['stop'] = 'The tip CL %d is %s. Choose a new tip or retire the sync.' % (
            tip, d['status'])
        return plan

    for e in chain:
        if e['status'] == 'MERGED':
            notes.append('CL %d is merged upstream; left out (%s)' % (e['change'], e['subject']))
        elif e['status'] == 'ABANDONED':
            plan['skia_block'] = 'CL %d in the middle of the chain is abandoned (%s)' % (
                e['change'], e['subject'])
        elif DNS_RE.search(e['subject']) and e['change'] != tip:
            plan['skia_block'] = 'DO NOT SUBMIT CL %d sits in the middle of the chain (%s)' % (
                e['change'], e['subject'])
        else:
            plan['as_built'].append(e)

    seen = set()
    for e in plan['as_built']:
        if e['patchset'] == e['current_patchset']:
            if e['change'] not in seen:
                plan['latest'].append(e)
                seen.add(e['change'])
            continue
        plan['newer_patchsets'].append('CL %d: chain uses patchset %d, latest is %d' % (
            e['change'], e['patchset'], e['current_patchset']))
        _, _, sub = _walk_down(gerrit, e['change'])
        for s in sub:
            if s['status'] == 'MERGED' or s['change'] in seen:
                continue
            if s['status'] == 'ABANDONED' or DNS_RE.search(s['subject']):
                plan['latest_block'] = 'latest patchset of CL %d sits on CL %d (%s, %s)' % (
                    e['change'], s['change'], s['status'], s['subject'])
            plan['latest'].append(s)
            seen.add(s['change'])
    plan['latest_differs'] = ([x['commit'] for x in plan['latest']] !=
                              [x['commit'] for x in plan['as_built']])
    plan['signature'] = {
        'tip': '%d/%d' % (tip, top['patchset']),
        'as_built': ['%d/%d' % (x['change'], x['patchset']) for x in plan['as_built']],
        'latest': ['%d/%d' % (x['change'], x['patchset']) for x in plan['latest']],
    }
    return plan


# --------------------------------------------------------------------------- context

class Ctx(object):
    def __init__(self, need_config=True):
        self.home = home_dir()
        self.config_path = os.path.join(self.home, 'config.json')
        self.state_path = os.path.join(self.home, 'state.json')
        self.log_path = os.path.join(self.home, 'sync-log.jsonl')
        cfg = load_json(self.config_path, None)
        if cfg is None and need_config:
            raise Fatal('No config at %s. Run `init` first.' % self.config_path)
        merged = json.loads(json.dumps(DEFAULT_CONFIG))
        for k, v in (cfg or {}).items():
            if isinstance(v, dict) and isinstance(merged.get(k), dict):
                merged[k].update(v)
            else:
                merged[k] = v
        self.cfg = merged
        self.state = load_json(self.state_path, {})
        self.skia, self.flutter = merged['skia'], merged['flutter']
        self.skia_wt = os.path.join(self.home, 'skia')
        self.flutter_wt = os.path.join(self.home, 'flutter')

    def save(self):
        save_json(self.state_path, self.state)

    @property
    def run(self):
        return self.state.get('run')

    def tip_change(self):
        return self.state.get('tip_change') or self.cfg['tip_change']

    def fork_url(self):
        if self.cfg.get('fork_deps_url'):
            return self.cfg['fork_deps_url'].rstrip('/')
        url = out(self.skia['repo'], 'remote', 'get-url', self.skia['origin'])
        m = re.match(r'^(?:git@|ssh://git@|https://)([^/:]+)[:/](.+?)(?:\.git)?/?$', url)
        if not m:
            raise Fatal('Cannot derive an https URL from %s; set fork_deps_url in config' % url)
        return 'https://%s/%s' % (m.group(1), m.group(2))

    def wt(self, unit):
        return self.skia_wt if unit['repo'] == 'skia' else self.flutter_wt

    def repo(self, unit):
        return (self.skia if unit['repo'] == 'skia' else self.flutter)['repo']

    def origin(self, unit):
        return (self.skia if unit['repo'] == 'skia' else self.flutter)['origin']


def ensure_worktree(repo, path, start):
    registered = [p for p, _ in worktrees(repo)]
    real = os.path.realpath(path)
    if any(os.path.realpath(p) == real for p in registered):
        return
    if os.path.exists(path):
        raise Fatal('%s exists but is not a worktree of %s' % (path, repo))
    log('Creating sync worktree %s' % path)
    wgit(repo, 'worktree', 'add', '--detach', path, start)


def provision_engine(ctx, upstream, run_id):
    """Runs `gclient sync` in the Flutter sync worktree at the upstream commit.

    Returns None on success, or the reason the dependencies could not be synced.
    """
    wt, repo = ctx.flutter_wt, ctx.flutter['repo']
    reset_worktree(wt, upstream)
    deps = out(repo, 'rev-parse', upstream + ':DEPS')
    if ctx.state.get('engine_deps') == deps and os.path.exists(
            os.path.join(wt, '.gclient_entries')):
        return None
    gclient_file = os.path.join(wt, '.gclient')
    if not os.path.exists(gclient_file):
        template = os.path.join(wt, 'engine', 'scripts', 'standard.gclient')
        if not os.path.exists(template):
            return 'no gclient template at engine/scripts/standard.gclient'
        shutil.copyfile(template, gclient_file)
    # A gclient hook of the Flutter repository turns on per-worktree git config for the
    # whole repository when run inside a worktree. Put that setting back as it was.
    key = 'extensions.worktreeConfig'
    before = git(repo, 'config', '--local', '--get', key, check=False).stdout.strip()
    log_dir = os.path.join(ctx.home, 'logs', run_id)
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, 'gclient-sync.log')
    try:
        with open(log_file, 'w') as f:
            rc = subprocess.run([ctx.cfg['gclient'], 'sync', '-D'], cwd=wt, stdout=f,
                                stderr=subprocess.STDOUT, timeout=3 * 3600).returncode
    except subprocess.TimeoutExpired:
        rc = 124
    except OSError as e:
        return 'could not start %s: %s' % (ctx.cfg['gclient'], e)
    finally:
        if not before:
            git(repo, 'config', '--local', '--unset', key, check=False)
    if rc != 0:
        return 'gclient sync failed with exit code %d; see %s' % (rc, log_file)
    ctx.state['engine_deps'] = deps
    ctx.save()
    return None


def abort_ops(wt):
    if not os.path.isdir(wt):
        return
    wgit(wt, 'cherry-pick', '--abort', check=False)
    wgit(wt, 'rebase', '--abort', check=False)


def reset_worktree(wt, commit):
    abort_ops(wt)
    wgit(wt, 'checkout', '-f', '--detach', commit)
    wgit(wt, 'reset', '--hard', commit)
    wgit(wt, 'clean', '-fd')


# --------------------------------------------------------------------------- DEPS pins

def _dep_entry_re(ctx):
    """Matches the Skia dependency entry: its key line, the value expression, the comma."""
    return re.compile(r"^(\s*'%s':\s*\n\s*)([^\n]*?)(,[ \t]*)$" %
                      re.escape(ctx.cfg['skia_dep_path']), re.M)


def skia_revision_in(ctx, text):
    """Returns the revision the Skia dependency entry of this DEPS text resolves to."""
    m = _dep_entry_re(ctx).search(text or '')
    if not m:
        return None
    expr = m.group(2)
    if "'@'" in expr:
        tail = expr.rsplit("'@'", 1)[1].lstrip(' +').strip()
        var = re.match(r"Var\('([^']+)'\)$", tail)
        if var:
            value = re.search(r"^\s*'%s':\s*'([^']*)'" % re.escape(var.group(1)), text, re.M)
            return value.group(1) if value else None
        literal = re.match(r"'([^']*)'$", tail)
        return literal.group(1) if literal else None
    inline = re.search(r"@([^'@]+)'$", expr)
    return inline.group(1) if inline else None


def read_skia_revision(ctx, commit):
    p = git(ctx.flutter['repo'], 'show', '%s:DEPS' % commit, check=False)
    return skia_revision_in(ctx, p.stdout) if p.returncode == 0 else None


def skia_variable_in(text):
    m = SKIA_REV_RE.search(text or '')
    return text[m.end(1):m.start(2)] if m else None


def pinned_deps_text(ctx, text, item):
    """Returns DEPS text whose Skia dependency entry points at the pin.

    Only the dependency entry is edited. The skia_revision variable keeps the upstream
    value, which the upstream Skia roller rewrites several times a day; leaving that line
    alone keeps the pin commit from conflicting with every roll.
    """
    if item['pin'] == 'gerrit':
        expr = "Var('skia_git') + '/skia.git' + '@' + '%s'" % item['value']
    else:
        expr = "'%s.git' + '@' + '%s'" % (item['url'], item['value'])
    new, n = _dep_entry_re(ctx).subn(lambda m: m.group(1) + expr + m.group(3), text)
    if n != 1:
        raise Blocked('expected one Skia dependency entry in DEPS, found %d' % n)
    return new


def apply_pin(ctx, unit, item):
    wt = ctx.flutter_wt
    path = os.path.join(wt, 'DEPS')
    with open(path) as f:
        text = f.read()
    new = pinned_deps_text(ctx, text, item)
    if new == text:
        return
    if item['pin'] == 'gerrit':
        subject = 'DO NOT SUBMIT: Point the Skia dependency in DEPS to %s' % item['value']
    else:
        subject = 'DO NOT SUBMIT: Point the Skia dependency in DEPS to %s at %s' % (
            item['url'], item['value'][:12])
    body = ('Only the Skia dependency entry is edited. The skia_revision variable keeps the\n'
            'upstream value and is not used on this branch, so Skia rolls upstream do not\n'
            'conflict with this commit.')
    with open(path, 'w') as f:
        f.write(new)
    git(wt, 'add', 'DEPS')
    wgit(wt, 'commit', '-m', subject, '-m', body)


# --------------------------------------------------------------------------- pick loop

def conflict_detail(wt, files):
    detail = []
    for f in files:
        hunks = 0
        try:
            with open(os.path.join(wt, f), errors='replace') as fh:
                hunks = len(re.findall(r'^<<<<<<<', fh.read(), re.M))
        except (IOError, OSError):
            pass
        detail.append({'file': f, 'hunks': hunks})
    return detail


def advance_picks(ctx, unit):
    """Applies unit['todo'] from unit['next'] onward in the unit's worktree."""
    wt = ctx.wt(unit)
    todo = unit['todo']
    while unit['next'] < len(todo):
        item = todo[unit['next']]
        if rev(wt, 'CHERRY_PICK_HEAD'):
            unmerged = out(wt, 'diff', '--name-only', '--diff-filter=U').splitlines()
            left = [f for f in unit.get('conflict_files', []) if _has_markers(wt, f)]
            if unmerged or left:
                raise NeedsAgent(unit, 'conflict', {
                    'commit': item.get('commit'), 'subject': item.get('subject'),
                    'files': conflict_detail(wt, unmerged or left),
                    'problem': 'files are still unmerged or contain conflict markers; '
                               'resolve them and `git add` each one'})
            if out(wt, 'status', '--porcelain', '--untracked-files=no'):
                wgit(wt, 'cherry-pick', '--continue')
            else:
                wgit(wt, 'cherry-pick', '--skip')
            unit.setdefault('fixes', []).append({
                'commit': item.get('subject'), 'files': unit.pop('conflict_files', [])})
            unit['next'] += 1
            ctx.save()
            continue
        if 'pin' in item:
            apply_pin(ctx, unit, item)
        else:
            p = wgit(wt, 'cherry-pick', item['commit'], check=False)
            if p.returncode != 0:
                unmerged = out(wt, 'diff', '--name-only', '--diff-filter=U').splitlines()
                if unmerged:
                    unit['conflict_files'] = unmerged
                    ctx.save()
                    raise NeedsAgent(unit, 'conflict', {
                        'commit': item['commit'], 'subject': item.get('subject'),
                        'files': conflict_detail(wt, unmerged)})
                if rev(wt, 'CHERRY_PICK_HEAD') and not out(
                        wt, 'status', '--porcelain', '--untracked-files=no'):
                    wgit(wt, 'cherry-pick', '--skip')
                    unit.setdefault('skipped', []).append(item.get('subject'))
                else:
                    raise Fatal('cherry-pick of %s failed:\n%s' % (
                        item['commit'], (p.stderr or p.stdout).strip()))
        unit['next'] += 1
        ctx.save()
    unit['new'] = rev(wt, 'HEAD')


def _has_markers(wt, f):
    try:
        with open(os.path.join(wt, f), errors='replace') as fh:
            return bool(MARKER_RE.search(fh.read()))
    except (IOError, OSError):
        return False


# --------------------------------------------------------------------------- checks

def name_check(ctx, flutter_rev, skia_rev):
    """Checks that Skia names used by Flutter's Skia build files exist in skia_rev."""
    fl, sk = ctx.flutter['repo'], ctx.skia['repo']
    problems = []
    assign = re.compile(r'^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=', re.M)
    for d in ctx.cfg['name_check_dirs']:
        p = git(fl, 'show', '%s:%s/BUILD.gn' % (flutter_rev, d), check=False)
        if p.returncode != 0:
            continue
        text = p.stdout
        defined = set(assign.findall(text))
        for gni in sorted(set(re.findall(r'import\("\$_skia_root/([^"]+\.gni)"\)', text))):
            q = git(sk, 'show', '%s:%s' % (skia_rev, gni), check=False)
            if q.returncode != 0:
                problems.append('%s/BUILD.gn imports %s, which the pinned Skia lacks' % (d, gni))
            else:
                defined |= set(assign.findall(q.stdout))
        used = set(re.findall(
            r'\b((?:skparagraph|skia_unicode|skunicode|skshaper|skia_shaper)_[a-z0-9_]+)\b', text))
        for name in sorted(used - defined):
            problems.append('%s/BUILD.gn uses %s, which the pinned Skia does not define' % (d, name))
        for path in sorted(set(re.findall(r'"\$_skia_root/([^"$:]+\.(?:cc|cpp|c|h|mm|m))"', text))):
            if not ok(sk, 'cat-file', '-e', '%s:%s' % (skia_rev, path)):
                problems.append('%s/BUILD.gn names %s, which the pinned Skia lacks' % (d, path))
        for define in sorted(set(re.findall(r'"(SK_(?:PARAGRAPH|UNICODE|SHAPER)_[A-Z0-9_]+)"', text))):
            if git(sk, 'grep', '-q', '-w', define, skia_rev, '--', 'modules', 'src', 'include',
                   check=False).returncode != 0:
                problems.append('%s/BUILD.gn sets %s, which the pinned Skia never reads' % (d, define))
    return problems


def _tail(path, n=40):
    try:
        with open(path, errors='replace') as f:
            return ''.join(f.readlines()[-n:])
    except (IOError, OSError):
        return ''


def _package_root(wt, rel):
    d = os.path.dirname(rel)
    while d:
        if os.path.exists(os.path.join(wt, d, 'pubspec.yaml')):
            return d
        d = os.path.dirname(d)
    return None


def flutter_checks(ctx, unit, base, skia_rev):
    """Returns a list of failures for the agent. Raises Blocked on a name mismatch."""
    wt = ctx.flutter_wt
    if skia_rev:
        problems = name_check(ctx, rev(wt, 'HEAD'), skia_rev)
        if problems:
            raise Blocked('Skia build-file names are missing: ' + '; '.join(problems))
    changed = out(wt, 'diff', '--name-only', '--diff-filter=AM', base, 'HEAD').splitlines()
    dart_files = [f for f in changed if f.endswith('.dart')]
    steps = []
    dart, flutter = os.path.join(wt, 'bin', 'dart'), os.path.join(wt, 'bin', 'flutter')
    if dart_files:
        # Builds the tool and resolves packages; a fresh or re-based tree has neither.
        steps.append(('prepare', [flutter, '--version'], wt))
        steps.append(('dart-format', [dart, 'format', '--output=none', '--set-exit-if-changed'] +
                      dart_files, wt))
        steps.append(('dart-analyze', [dart, 'analyze', '--fatal-infos'] + dart_files, wt))
        by_pkg = {}
        for f in dart_files:
            if f.endswith('_test.dart') and '/test/' in f and '/integration' not in f:
                root = _package_root(wt, f)
                if root:
                    by_pkg.setdefault(root, []).append(os.path.relpath(f, root))
        for extra in ctx.cfg.get('extra_tests') or []:
            root = _package_root(wt, extra)
            if (root and os.path.exists(os.path.join(wt, extra)) and
                    any(f.startswith(root + '/') for f in dart_files)):
                rel = os.path.relpath(extra, root)
                if rel not in by_pkg.setdefault(root, []):
                    by_pkg[root].append(rel)
        for root, tests in sorted(by_pkg.items()):
            steps.append(('tests-' + os.path.basename(root), [flutter, 'test'] + tests,
                          os.path.join(wt, root)))
    skipped = []
    have_deps = ctx.cfg.get('engine_deps') == 'sync'
    no_deps = ' (needs engine dependencies; engine_deps in config is "none")'
    if any(f in ('engine/src/flutter/tools/gn', 'engine/src/flutter/tools/gn_test.py')
           for f in changed):
        if have_deps:
            steps.append(('gn-test', [ctx.cfg['python'], 'engine/src/flutter/tools/gn_test.py'],
                          wt))
        else:
            skipped.append('gn-test' + no_deps)
    if any(f.startswith('engine/') for f in changed):
        if have_deps:
            et = os.path.join(wt, 'engine', 'src', 'flutter', 'bin', 'et')
            steps.append(('engine-format', [et, 'format', '--dry-run'], wt))
        else:
            skipped.append('engine-format' + no_deps)
    log_dir = os.path.join(ctx.home, 'logs', ctx.run['id'])
    os.makedirs(log_dir, exist_ok=True)
    failures, ran = [], []
    for name, cmd, cwd in steps:
        log_file = os.path.join(log_dir, '%s-%s.log' % (unit['name'].replace(':', '-'), name))
        log('  check %s ...' % name)
        with open(log_file, 'w') as f:
            try:
                rc = subprocess.run(cmd, cwd=cwd, stdout=f, stderr=subprocess.STDOUT,
                                    timeout=3600).returncode
            except subprocess.TimeoutExpired:
                rc = 124
            except OSError as e:
                f.write(str(e))
                rc = 127
        ran.append(name)
        if rc != 0 and name == 'prepare':
            failures.append({'check': name, 'exit': rc, 'cwd': cwd, 'log': log_file,
                             'command': ' '.join(cmd), 'tail': _tail(log_file),
                             'note': 'the toolchain could not be prepared; later checks '
                                     'were not run'})
            break
        if rc != 0:
            failures.append({'check': name, 'exit': rc, 'cwd': cwd, 'log': log_file,
                             'command': ' '.join(cmd[:4]) + (' ...' if len(cmd) > 4 else ''),
                             'tail': _tail(log_file)})
    unit['checks_ran'] = ran
    unit['checks_skipped'] = skipped
    return failures


def check_phase(ctx, unit, base, skia_rev):
    wt = ctx.flutter_wt
    if unit.get('checking'):
        if out(wt, 'status', '--porcelain', '--untracked-files=no'):
            raise NeedsAgent(unit, 'checks', {
                'problem': 'the worktree has uncommitted changes; commit each fix with '
                           '`git commit --fixup=<commit that owns the code>`'})
        if _fixups(wt, base):
            p = wgit(wt, 'rebase', '-i', '--autosquash', base, check=False)
            if p.returncode != 0:
                wgit(wt, 'rebase', '--abort', check=False)
                raise NeedsAgent(unit, 'checks', {
                    'problem': 'folding the fixup commits failed: ' + p.stderr.strip()[-400:]})
            left = _fixups(wt, base)
            if left:
                # The commit a fixup names is not one of this branch's own commits, so it
                # stayed a separate commit. Pushing it would publish a stray fixup.
                raise NeedsAgent(unit, 'checks', {
                    'problem': 'these fixup commits name a commit that this branch does not '
                               'own (it belongs to the branch underneath), so they could not '
                               'be folded in: %s. Remove them; this branch cannot change '
                               'that code.' % '; '.join(left)})
            unit.setdefault('fixes', []).append({'commit': 'check fixes folded in', 'files': []})
    unit['checking'] = True
    ctx.save()
    failures = flutter_checks(ctx, unit, base, skia_rev)
    if failures:
        raise NeedsAgent(unit, 'checks', {'failures': failures, 'base': base})
    unit['checking'] = False
    unit['new'] = rev(wt, 'HEAD')


def _fixups(wt, base):
    return [s for s in out(wt, 'log', '--format=%s', '%s..HEAD' % base).splitlines()
            if s.startswith(('fixup! ', 'squash! '))]


# --------------------------------------------------------------------------- pushing

def update_local_branch(repo, branch, new, warnings):
    for path, b in worktrees(repo):
        if b == branch:
            if is_dirty(path):
                warnings.append('%s has uncommitted changes; left on the old %s' % (path, branch))
            else:
                git(path, 'reset', '--hard', new)
            return
    git(repo, 'update-ref', 'refs/heads/' + branch, new)


def push_unit(ctx, unit):
    run = ctx.run
    repo, wt, origin = ctx.repo(unit), ctx.wt(unit), ctx.origin(unit)
    branch, new = unit['branch'], unit['new']
    if unit.get('old'):
        git(repo, 'update-ref', '%s/backup/%s/%s' % (REF_NS, run['id'], branch), unit['old'])
    lease = '--force-with-lease=refs/heads/%s:%s' % (branch, unit.get('remote_old') or '')
    pusher = wgit if ctx.cfg.get('push_hooks') == 'skip' else git
    p = pusher(wt, 'push', lease, origin, '%s:refs/heads/%s' % (new, branch), check=False)
    if p.returncode != 0:
        raise Blocked('push of %s failed or was refused: %s' % (
            branch, (p.stderr or p.stdout).strip()[-600:]))
    update_local_branch(repo, branch, new, run['warnings'])
    unit['status'] = 'pushed'
    log('Pushed %s %s -> %s' % (branch, (unit.get('old') or 'new')[:12], new[:12]))


# --------------------------------------------------------------------------- units

def _base_unit(ctx):
    return ctx.run['units']['flutter:' + ctx.flutter['base_branch']]


def _parent(ctx, unit):
    """The unit this branch is built on, or None when it sits directly on upstream."""
    return ctx.run['units'][unit['on']] if unit.get('on') else None


def _source(unit):
    """The commit this branch's own commits are read from: its tip, unless --take names one."""
    return unit.get('source') or unit['old']


def _fork_point(ctx, unit, parent):
    """Returns the commit of the parent branch that this branch's own commits start after.

    The branch sits on the parent's current tip, or (when an earlier run pushed the parent
    but not this branch) on the parent tip recorded when it was last rebuilt. In a run
    started with --take it may instead sit on the commit the parent is taken from.
    """
    fl, source = ctx.flutter['repo'], _source(unit)
    recorded = ctx.state.get('derived_bases', {}).get(unit['branch'])
    for c in (parent.get('source'), parent.get('old'), recorded):
        if c and rev(fl, c) and is_ancestor(fl, c, source):
            return c
    raise Blocked('%s is not built on %s' % (unit['branch'], parent['branch']))


def drive_base(ctx, unit):
    """Rebuilds a branch that carries feature commits.

    That is the foundation branch, which sits on upstream and has no pin, or the base
    branch, which gets the Gerrit pin and sits on the foundation branch when one is
    configured and on upstream otherwise.
    """
    fl, wt = ctx.flutter['repo'], ctx.flutter_wt
    plan, run = ctx.run['plan'], ctx.run
    parent, pinned = _parent(ctx, unit), unit.get('pinned', True)
    bases = ctx.state.setdefault('derived_bases', {})
    if run.get('flutter_block'):
        raise Blocked('engine dependencies: ' + run['flutter_block'])
    if parent and parent['status'] == 'blocked':
        raise Blocked('waits for %s' % parent['branch'])
    editing = run.get('edit') in (True, unit['branch'])
    if unit['status'] == 'pending':
        old, source, up = unit['old'], _source(unit), run['flutter_upstream']
        target = parent['new'] if parent else up
        fork = _fork_point(ctx, unit, parent) if parent else out(fl, 'merge-base', source, up)
        todo, pins = [], 0
        for c in out(fl, 'rev-list', '--reverse', '%s..%s' % (fork, source)).split():
            files = out(fl, 'diff-tree', '--no-commit-id', '--name-only', '-r', c).splitlines()
            if pinned and files == ['DEPS']:
                pins += 1
                if pins == 1:
                    todo.append({'pin': 'gerrit', 'value': plan['tip_ref']})
            else:
                todo.append({'commit': c, 'subject': subject(fl, c)})
        if pinned and pins == 0:
            if not unit.get('source'):
                raise Blocked('%s has no commit that changes only DEPS; cannot place the '
                              'Skia pin' % unit['branch'])
            # Commits taken from elsewhere carry no pin yet; it goes on top of them.
            todo.append({'pin': 'gerrit', 'value': plan['tip_ref']})
        current = fork == target and not unit.get('source') and not editing
        if current and pinned:
            old_deps = git(fl, 'show', old + ':DEPS', check=False).stdout
            up_deps = git(fl, 'show', up + ':DEPS', check=False).stdout
            # Unchanged only when the pin is current and written on the dependency entry,
            # that is, when the skia_revision variable still has the upstream value.
            current = (skia_revision_in(ctx, old_deps) == plan['tip_ref'] and
                       skia_variable_in(old_deps) == skia_variable_in(up_deps))
        if current:
            unit['status'], unit['new'] = 'unchanged', old
            if parent:
                bases[unit['branch']] = fork
            return
        unit.update({'base': target, 'todo': todo, 'next': 0, 'status': 'working'})
        reset_worktree(wt, target)
        ctx.save()
    if unit['status'] == 'working':
        advance_picks(ctx, unit)
        if editing and not unit.get('edited'):
            # Hand the rebuilt branch to the agent before its checks run. `continue` folds
            # any fixup commits into the commits they name and then runs the checks.
            unit['edited'] = True
            unit['checking'] = True
            ctx.save()
            raise NeedsAgent(unit, 'edit', {
                'base': unit['base'],
                'instructions': 'Make the requested change to this branch here. Commit a '
                                'change to existing code with `git commit --fixup=<commit that '
                                'owns it>`; commit new work as a normal commit. Then run '
                                '`continue`.'})
        # The base branch is checked against the Skia it pins. A branch without a pin is
        # checked against the Skia revision upstream uses, when the Skia checkout has it.
        skia_rev = TIP_REF if pinned else run['stale'].get('flutter_pin')
        check_phase(ctx, unit, unit['base'], skia_rev)
        if not skia_rev:
            unit['checks_skipped'] = unit.get('checks_skipped', []) + [
                'Skia name check (the Skia revision upstream uses is not in the Skia checkout)']
        unit['status'] = 'ready'
        ctx.save()
    if unit['status'] == 'ready' and not run['no_push']:
        push_unit(ctx, unit)
        if parent:
            bases[unit['branch']] = parent['new']


def drive_derived(ctx, unit):
    fl, wt, run = ctx.flutter['repo'], ctx.flutter_wt, ctx.run
    parent = _parent(ctx, unit) or _base_unit(ctx)
    if parent['status'] == 'blocked':
        raise Blocked('waits for %s' % parent['branch'])
    bases = ctx.state.setdefault('derived_bases', {})
    if unit['status'] == 'pending':
        old, source = unit['old'], _source(unit)
        fork = _fork_point(ctx, unit, parent)
        if fork == parent['new'] and not unit.get('source'):
            unit['status'], unit['new'] = 'unchanged', old
            bases[unit['branch']] = fork
            return
        todo = [{'commit': c, 'subject': subject(fl, c)} for c in
                out(fl, 'rev-list', '--reverse', '%s..%s' % (fork, source)).split()]
        unit.update({'base': parent['new'], 'todo': todo, 'next': 0, 'status': 'working'})
        reset_worktree(wt, parent['new'])
        ctx.save()
    if unit['status'] == 'working':
        advance_picks(ctx, unit)
        check_phase(ctx, unit, unit['base'], None)
        unit['status'] = 'ready'
        ctx.save()
    if unit['status'] == 'ready' and not run['no_push']:
        push_unit(ctx, unit)
        bases[unit['branch']] = parent['new']


def drive_skia(ctx, unit):
    sk, wt, run = ctx.skia['repo'], ctx.skia_wt, ctx.run
    plan = run['plan']
    if plan.get('skia_block'):
        raise Blocked(plan['skia_block'])
    if unit['status'] == 'pending':
        up = run['skia_upstream']
        if not unit.get('attempt'):
            use_latest = plan['latest_differs'] and not plan.get('latest_block')
            unit['attempt'] = 'latest' if use_latest else 'as_built'
            last = ctx.state.get('last_synced', {})
            if (unit.get('old') and out(sk, 'merge-base', unit['old'], up) == up and
                    last.get('signature') == plan['signature'] and
                    last.get('skia_sha') == unit['old']):
                unit['status'], unit['new'] = 'unchanged', unit['old']
                unit['attempt'] = last.get('skia_attempt', unit['attempt'])
                return
        picks = plan[unit['attempt']]
        for e in picks:
            if not rev(sk, e['commit']):
                git(sk, 'fetch', '--no-tags', ctx.cfg['skia_fetch_url'], e['ref'])
        todo = [{'commit': e['commit'], 'subject': e['subject'], 'change': e['change'],
                 'patchset': e['patchset']} for e in picks]
        unit.update({'base': up, 'todo': todo, 'next': 0, 'status': 'working'})
        reset_worktree(wt, up)
        ctx.save()
    if unit['status'] == 'working':
        advance_picks(ctx, unit)
        unit['status'] = 'ready'
        ctx.save()
    if (unit['status'] == 'ready' and not run['no_push'] and
            not ctx.flutter.get('custom_branch')):
        push_unit(ctx, unit)


def drive_custom(ctx, unit):
    fl, wt, run = ctx.flutter['repo'], ctx.flutter_wt, ctx.run
    base, skia = _base_unit(ctx), run['units']['skia']
    for dep in (base, skia):
        if dep['status'] == 'blocked':
            raise Blocked('waits for %s' % dep['branch'])
    if unit['status'] == 'pending':
        old = unit.get('old')
        if (old and base['status'] == 'unchanged' and skia['status'] == 'unchanged' and
                rev(fl, old + '~1') == base['new'] and
                read_skia_revision(ctx, old) == skia['new']):
            unit['status'], unit['new'] = 'unchanged', old
            return
        todo = [{'pin': 'fork', 'value': skia['new'], 'url': ctx.fork_url()}]
        unit.update({'base': base['new'], 'todo': todo, 'next': 0, 'status': 'working'})
        reset_worktree(wt, base['new'])
        ctx.save()
    if unit['status'] == 'working':
        advance_picks(ctx, unit)
        check_phase(ctx, unit, unit['base'], skia['new'])
        unit['status'] = 'ready'
        ctx.save()
    if unit['status'] == 'ready' and not run['no_push']:
        if skia['status'] == 'ready':
            push_unit(ctx, skia)
        push_unit(ctx, unit)


DRIVERS = {'base': drive_base, 'derived': drive_derived, 'skia': drive_skia,
           'custom': drive_custom}


# --------------------------------------------------------------------------- run

def acquire_lock(ctx):
    path = os.path.join(ctx.home, 'lock')
    if os.path.exists(path):
        try:
            pid = int(open(path).read().strip())
            os.kill(pid, 0)
            raise Fatal('Another sync (pid %d) is running' % pid)
        except (ValueError, OSError):
            pass
    with open(path, 'w') as f:
        f.write(str(os.getpid()))
    return path


def flutter_branches(ctx):
    """The Flutter branches that carry commits of their own, in the order they are built."""
    fl = ctx.flutter
    lower = []
    if fl.get('foundation_branch'):
        lower = [fl['foundation_branch']] + list(fl.get('foundation_derived_branches') or [])
    return lower + [fl['base_branch']] + list(fl['derived_branches'])


def managed_branches(ctx):
    """Returns [(repo config, [branch])] for the branches this configuration syncs."""
    sk, fl = ctx.skia, ctx.flutter
    fork = ctx.cfg.get('sync_skia_fork')
    flutter = flutter_branches(ctx)
    if fork and fl.get('custom_branch'):
        flutter.append(fl['custom_branch'])
    return [(sk, [sk['main'], sk['branch']] if fork else []), (fl, flutter)]


def fetch_all(ctx):
    sk, fl = ctx.skia, ctx.flutter
    git(sk['repo'], 'fetch', '--no-tags', sk['upstream'], sk['main'])
    git(fl['repo'], 'fetch', '--no-tags', fl['upstream'], fl['main'])
    for r, branches in managed_branches(ctx):
        for b in branches:
            git(r['repo'], 'fetch', '--no-tags', r['origin'], b, check=False)


def staleness(ctx, tip_commit):
    sk, fl = ctx.skia, ctx.flutter
    up = rev(sk['repo'], '%s/%s' % (sk['upstream'], sk['main']))
    tip_base = out(sk['repo'], 'merge-base', tip_commit, up)
    info = {'gerrit_tip_base': tip_base,
            'gerrit_tip_base_date': out(sk['repo'], 'log', '-1', '--format=%cs', tip_base),
            'behind_upstream_skia': int(out(sk['repo'], 'rev-list', '--count',
                                            '%s..%s' % (tip_base, up)))}
    pin = read_skia_revision(ctx, '%s/%s' % (fl['upstream'], fl['main']))
    if pin and rev(sk['repo'], pin):
        info['flutter_pin'] = pin
        info['behind_flutter_pin'] = int(out(sk['repo'], 'rev-list', '--count',
                                             '%s..%s' % (tip_base, pin)))
    return info


def sync_skia_main(ctx, no_push, warnings):
    sk = ctx.skia
    repo, main = sk['repo'], sk['main']
    up = rev(repo, '%s/%s' % (sk['upstream'], main))
    remote, local = rev(repo, '%s/%s' % (sk['origin'], main)), rev(repo, main)
    if no_push:
        return
    if remote != up:
        if remote is None or is_ancestor(repo, remote, up):
            p = git(repo, 'push', sk['origin'], '%s:refs/heads/%s' % (up, main), check=False)
            if p.returncode != 0:
                warnings.append('could not fast-forward %s/%s: %s' % (
                    sk['origin'], main, p.stderr.strip()[-200:]))
        else:
            warnings.append('%s/%s has commits that are not upstream; left alone' % (
                sk['origin'], main))
    if local != up:
        if local is None or is_ancestor(repo, local, up):
            update_local_branch(repo, main, up, warnings)
        else:
            warnings.append('local %s has commits that are not upstream; left alone' % main)


def new_unit(name, kind, repo, branch, old, remote_old):
    return {'name': name, 'kind': kind, 'repo': repo, 'branch': branch, 'old': old,
            'remote_old': remote_old, 'status': 'pending', 'new': None, 'note': None}


def start_run(ctx, args):
    sk, fl = ctx.skia, ctx.flutter
    found = fl.get('foundation_branch')
    takes = {}
    for spec in args.take or []:
        branch, sep, commit = spec.partition('=')
        sha = rev(fl['repo'], commit) if sep else None
        if branch not in flutter_branches(ctx):
            raise Fatal('--take names %s, which is not a Flutter branch this sync builds' % (
                branch or spec))
        if not sha:
            raise Fatal('--take needs BRANCH=COMMIT with a commit that is in the Flutter '
                        'checkout; got %s' % spec)
        takes[branch] = sha
    edit = None
    if args.edit:
        edit = fl['base_branch'] if args.edit is True else args.edit
        if edit not in ([found] if found else []) + [fl['base_branch']]:
            raise Fatal('--edit names %s; it takes the base branch or the foundation branch'
                        % edit)
    if ctx.run:
        log('Discarding unfinished run %s' % ctx.run['id'])
        abort_ops(ctx.skia_wt)
        abort_ops(ctx.flutter_wt)
        ctx.state['run'] = None
    if not ctx.tip_change():
        raise Fatal('No tip CL configured. Run `init --tip-change N`.')
    fork = bool(ctx.cfg.get('sync_skia_fork'))
    dirty = []
    for r, branches in managed_branches(ctx):
        if not branches:
            continue
        for path, b in worktrees(r['repo']):
            if b in branches and is_dirty(path):
                dirty.append('%s (on %s)' % (path, b))
    if dirty:
        finish_early(ctx, 'Uncommitted changes in a checkout of a branch the sync rewrites: ' +
                     ', '.join(dirty))
    log('Fetching remotes ...')
    fetch_all(ctx)
    log('Querying Gerrit ...')
    plan = discover(ctx.cfg, ctx.tip_change())
    if plan['stop']:
        finish_early(ctx, plan['stop'], plan)
    ctx.state['tip_change'] = plan['tip_change']
    git(sk['repo'], 'fetch', '--no-tags', ctx.cfg['skia_fetch_url'],
        '+%s:%s' % (plan['tip_ref'], TIP_REF))
    if fork:
        ensure_worktree(sk['repo'], ctx.skia_wt, '%s/%s' % (sk['upstream'], sk['main']))
    ensure_worktree(fl['repo'], ctx.flutter_wt, '%s/%s' % (fl['upstream'], fl['main']))

    run = {'id': now().strftime('%Y%m%d-%H%M%S'), 'started': now().isoformat(timespec='seconds'),
           'no_push': bool(args.no_push), 'edit': edit, 'plan': plan, 'warnings': [],
           'waiting': None,
           'skia_upstream': rev(sk['repo'], '%s/%s' % (sk['upstream'], sk['main'])),
           'flutter_upstream': rev(fl['repo'], '%s/%s' % (fl['upstream'], fl['main'])),
           'stale': staleness(ctx, plan['tip_commit']), 'units': {}, 'order': []}

    def add(kind, repo_key, branch, on=None, pinned=False):
        r = sk if repo_key == 'skia' else fl
        name = 'skia' if repo_key == 'skia' else 'flutter:' + branch
        local = rev(r['repo'], 'refs/heads/' + branch)
        remote = rev(r['repo'], 'refs/remotes/%s/%s' % (r['origin'], branch))
        u = new_unit(name, kind, repo_key, branch, local or remote, remote)
        u['on'], u['pinned'] = ('flutter:' + on if on else None), pinned
        if repo_key == 'flutter' and branch in takes:
            u['source'] = takes[branch]
            plan['notes'].append('%s is rebuilt from the commits of %s (--take)' % (
                branch, takes[branch][:12]))
        if local and remote and local != remote:
            u['status'] = 'blocked'
            u['note'] = 'local %s and %s/%s differ; reconcile them first' % (
                branch, r['origin'], branch)
        elif not local and not remote and kind != 'custom' and not u.get('source'):
            u['status'], u['note'] = 'blocked', 'branch %s does not exist' % branch
        run['units'][name] = u
        run['order'].append(name)

    if found:
        add('base', 'flutter', found)
        for b in fl.get('foundation_derived_branches') or []:
            add('derived', 'flutter', b, on=found)
    add('base', 'flutter', fl['base_branch'], on=found, pinned=True)
    for b in fl['derived_branches']:
        add('derived', 'flutter', b, on=fl['base_branch'])
    if fork:
        add('skia', 'skia', sk['branch'])
        if fl.get('custom_branch'):
            add('custom', 'flutter', fl['custom_branch'])
    else:
        plan['notes'].append('The Skia fork and the Flutter custom branch were not synced '
                             '(sync_skia_fork in config is false)')
    ctx.state['run'] = run
    ctx.save()
    if ctx.cfg.get('engine_deps') == 'sync':
        log('Syncing engine dependencies (gclient sync) ...')
        run['flutter_block'] = provision_engine(ctx, run['flutter_upstream'], run['id'])
        ctx.save()
    if fork:
        sync_skia_main(ctx, run['no_push'], run['warnings'])
    advance(ctx)


def advance(ctx):
    run = ctx.run
    run['waiting'] = None
    for name in run['order']:
        unit = run['units'][name]
        if unit['status'] in DONE or (unit['status'] == 'ready' and run['no_push']):
            continue
        log('== %s' % name)
        try:
            DRIVERS[unit['kind']](ctx, unit)
        except Blocked as b:
            unit['status'], unit['note'] = 'blocked', str(b)
            abort_ops(ctx.wt(unit))
        except NeedsAgent as n:
            run['waiting'] = {'unit': name, 'kind': n.kind, 'detail': n.detail}
            ctx.save()
            emit({'status': 'needs_agent', 'run': run['id'], 'unit': name, 'kind': n.kind,
                  'worktree': ctx.wt(unit), 'attempt': unit.get('attempt'),
                  'detail': n.detail,
                  'next': 'Resolve it in the worktree, then run `continue`. If it is not '
                          'yours to resolve, run `cannot-resolve --reason "..."`.'})
            sys.exit(EXIT_NEEDS_AGENT)
        ctx.save()
    finalize(ctx)


def summarize(ctx):
    run = ctx.run
    plan = run['plan']
    skia = run['units'].get('skia', {})
    return {
        'run': run['id'], 'started': run['started'],
        'finished': now().isoformat(timespec='seconds'), 'pushed': not run['no_push'],
        'tip': {'change': plan['tip_change'], 'patchset': plan['tip_patchset'],
                'ref': plan['tip_ref']},
        'chain': plan['signature'], 'skia_attempt': skia.get('attempt'),
        'skia_fallback_reason': skia.get('fallback_reason'),
        'bases': {'skia': run['skia_upstream'], 'flutter': run['flutter_upstream']},
        'stale': run['stale'], 'newer_patchsets': plan['newer_patchsets'],
        'notes': plan['notes'], 'warnings': run['warnings'],
        'branches': dict((u['branch'] if u['repo'] == 'flutter' else 'skia:' + u['branch'], {
            'status': u['status'], 'old': u.get('old'), 'new': u.get('new'),
            'built_on': run['units'][u['on']]['branch'] if u.get('on') else None,
            'taken_from': u.get('source'),
            'note': u.get('note'), 'conflicts_fixed': u.get('fixes', []),
            'already_upstream': u.get('skipped', []), 'checks': u.get('checks_ran', []),
            'checks_skipped': u.get('checks_skipped', []) + (
                ['pre-push hook (push_hooks in config is "skip")']
                if u['status'] == 'pushed' and ctx.cfg.get('push_hooks') == 'skip' else []),
        }) for u in run['units'].values()),
    }


def finalize(ctx):
    run = ctx.run
    summary = summarize(ctx)
    blocked = [u for u in run['units'].values() if u['status'] == 'blocked']
    summary['status'] = 'needs_user' if blocked else ('dry_run' if run['no_push'] else 'done')
    with open(ctx.log_path, 'a') as f:
        f.write(json.dumps(summary, sort_keys=True) + '\n')
    skia = run['units'].get('skia', {})
    if not run['no_push']:
        if skia.get('status') in ('pushed', 'unchanged'):
            ctx.state['last_synced'] = {
                'signature': run['plan']['signature'], 'skia_sha': skia.get('new'),
                'skia_attempt': skia.get('attempt'), 'run': run['id']}
        ctx.state['run'] = None
        prune(ctx)
    ctx.save()
    emit(summary)
    sys.exit(EXIT_NEEDS_USER if blocked else EXIT_OK)


def finish_early(ctx, reason, plan=None):
    entry = {'status': 'needs_user', 'reason': reason,
             'finished': now().isoformat(timespec='seconds'), 'branches': {}}
    if plan:
        entry['tip'] = {'change': plan['tip_change'], 'patchset': plan['tip_patchset']}
        entry['notes'] = plan['notes']
    os.makedirs(ctx.home, exist_ok=True)
    with open(ctx.log_path, 'a') as f:
        f.write(json.dumps(entry, sort_keys=True) + '\n')
    emit(entry)
    sys.exit(EXIT_NEEDS_USER)


def prune(ctx):
    cutoff = now() - datetime.timedelta(days=ctx.cfg['keep_days'])
    stamp = cutoff.strftime('%Y%m%d-%H%M%S')
    for repo in (ctx.skia['repo'], ctx.flutter['repo']):
        for ref in out(repo, 'for-each-ref', '--format=%(refname)', REF_NS + '/backup').split():
            if ref.split('/')[3] < stamp:
                git(repo, 'update-ref', '-d', ref, check=False)
    if os.path.exists(ctx.log_path):
        keep = []
        for line in open(ctx.log_path):
            try:
                when = datetime.datetime.fromisoformat(json.loads(line)['finished'])
            except (ValueError, KeyError):
                continue
            if when >= cutoff:
                keep.append(line)
        with open(ctx.log_path, 'w') as f:
            f.writelines(keep)


def emit(data):
    print(json.dumps(data, indent=2, sort_keys=True))


# --------------------------------------------------------------------------- commands

def cmd_init(args):
    home = home_dir()
    os.makedirs(home, exist_ok=True)
    path = os.path.join(home, 'config.json')
    cfg = load_json(path, {})
    cfg.setdefault('skia', {})
    cfg.setdefault('flutter', {})
    if args.skia_repo:
        cfg['skia']['repo'] = os.path.abspath(os.path.expanduser(args.skia_repo))
    if args.flutter_repo:
        cfg['flutter']['repo'] = os.path.abspath(os.path.expanduser(args.flutter_repo))
    if args.tip_change:
        cfg['tip_change'] = args.tip_change
        state_path = os.path.join(home, 'state.json')
        state = load_json(state_path, {})
        state['tip_change'] = args.tip_change
        save_json(state_path, state)
    for key in ('skia', 'flutter'):
        repo = cfg[key].get('repo')
        if not repo or not os.path.isdir(os.path.join(repo, '.git')):
            raise Fatal('%s repo is missing or not a git checkout: %s' % (key, repo))
        merged = dict(DEFAULT_CONFIG[key])
        merged.update(cfg[key])
        for remote in (merged['origin'], merged['upstream']):
            if not ok(repo, 'remote', 'get-url', remote):
                raise Fatal('%s repo has no remote named %s' % (key, remote))
    save_json(path, cfg)
    emit({'status': 'ok', 'config': path, 'home': home})


def cmd_check(args):
    ctx = Ctx()
    sk, fl = ctx.skia, ctx.flutter
    git(sk['repo'], 'fetch', '--no-tags', sk['upstream'], sk['main'])
    git(fl['repo'], 'fetch', '--no-tags', fl['upstream'], fl['main'])
    plan = discover(ctx.cfg, ctx.tip_change())
    reasons = []
    result = {'tip': {'change': plan['tip_change'], 'patchset': plan['tip_patchset'],
                      'ref': plan['tip_ref']}, 'chain': plan.get('signature'),
              'newer_patchsets': plan['newer_patchsets'], 'notes': plan['notes']}
    if plan['stop']:
        reasons.append(plan['stop'])
    last = ctx.state.get('last_synced')
    if last:
        if last.get('signature') != plan.get('signature'):
            reasons.append('The CL chain changed since the last sync')
    else:
        pinned = read_skia_revision(ctx, fl['base_branch'])
        if pinned != plan['tip_ref']:
            reasons.append('%s pins %s; the tip is now %s' % (
                fl['base_branch'], pinned, plan['tip_ref']))
    up = '%s/%s' % (fl['upstream'], fl['main'])
    if rev(fl['repo'], fl['base_branch']):
        mb = out(fl['repo'], 'merge-base', fl['base_branch'], up)
        behind = int(out(fl['repo'], 'rev-list', '--count', '%s..%s' % (mb, up)))
        age = (time.time() - int(out(fl['repo'], 'log', '-1', '--format=%ct', mb))) / 86400.0
        result['flutter'] = {'commits_behind': behind, 'base_age_days': round(age, 1)}
        if behind and age > ctx.cfg['max_age_days']:
            reasons.append('Flutter branches are %.1f days behind %s' % (age, up))
    sup = '%s/%s' % (sk['upstream'], sk['main'])
    if rev(sk['repo'], sk['branch']):
        mb = out(sk['repo'], 'merge-base', sk['branch'], sup)
        result['skia'] = {'commits_behind': int(out(sk['repo'], 'rev-list', '--count',
                                                    '%s..%s' % (mb, sup)))}
    result['sync_needed'] = bool(reasons)
    result['reasons'] = reasons
    emit(result)


def cmd_run(args):
    ctx = Ctx()
    os.makedirs(ctx.home, exist_ok=True)
    lock = acquire_lock(ctx)
    try:
        start_run(ctx, args)
    finally:
        os.remove(lock)


def cmd_continue(args):
    ctx = Ctx()
    if not ctx.run:
        raise Fatal('No unfinished run. Use `run`.')
    lock = acquire_lock(ctx)
    try:
        if args.push:
            ctx.run['no_push'] = False
            if ctx.cfg.get('sync_skia_fork'):
                sync_skia_main(ctx, False, ctx.run['warnings'])
        advance(ctx)
    finally:
        os.remove(lock)


def cmd_cannot_resolve(args):
    ctx = Ctx()
    run = ctx.run
    if not run or not run.get('waiting'):
        raise Fatal('No step is waiting for the agent.')
    lock = acquire_lock(ctx)
    try:
        unit = run['units'][run['waiting']['unit']]
        abort_ops(ctx.wt(unit))
        plan = run['plan']
        if (unit['kind'] == 'skia' and unit.get('attempt') == 'latest' and
                run['waiting']['kind'] == 'conflict'):
            log('Falling back to the patchsets the tip was built on')
            unit.update({'attempt': 'as_built', 'status': 'pending',
                         'fallback_reason': args.reason, 'fixes': [], 'skipped': []})
            unit.pop('conflict_files', None)
        else:
            unit['status'] = 'blocked'
            unit['note'] = 'needs you: ' + args.reason
            unit['waiting_detail'] = run['waiting']['detail']
        advance(ctx)
    finally:
        os.remove(lock)


def cmd_status(args):
    ctx = Ctx()
    run = ctx.run
    if not run:
        emit({'status': 'idle', 'tip_change': ctx.tip_change(),
              'last_synced': ctx.state.get('last_synced')})
        return
    emit({'status': 'unfinished', 'run': run['id'], 'no_push': run['no_push'],
          'waiting': run.get('waiting'),
          'units': dict((n, {'status': u['status'], 'note': u.get('note'), 'new': u.get('new'),
                             'attempt': u.get('attempt')}) for n, u in run['units'].items())})


def cmd_abort(args):
    ctx = Ctx()
    if ctx.run:
        abort_ops(ctx.skia_wt)
        abort_ops(ctx.flutter_wt)
        ctx.state['run'] = None
        ctx.save()
    emit({'status': 'idle'})


def cmd_cleanup(args):
    ctx = Ctx()
    if ctx.run:
        raise Fatal('A run is unfinished. Finish it or run `abort` first.')
    result = {}
    for repo, path in ((ctx.skia['repo'], ctx.skia_wt), (ctx.flutter['repo'], ctx.flutter_wt)):
        if not os.path.exists(path):
            continue
        p = git(repo, 'worktree', 'remove', '--force', path, check=False)
        result[path] = 'removed' if not os.path.exists(path) else (
            'not removed: ' + (p.stderr or p.stdout).strip()[-300:])
    shutil.rmtree(os.path.join(ctx.home, 'logs'), ignore_errors=True)
    ctx.state.pop('engine_deps', None)
    ctx.save()
    emit({'status': 'ok', 'worktrees': result,
          'kept': ['config.json', 'state.json', 'sync-log.jsonl', 'backup refs']})


def cmd_undo(args):
    ctx = Ctx()
    entry = None
    for line in open(ctx.log_path) if os.path.exists(ctx.log_path) else []:
        e = json.loads(line)
        if e.get('run') == args.run:
            entry = e
    if not entry:
        raise Fatal('No log entry for run %s' % args.run)
    results = {}
    for name, b in entry['branches'].items():
        if b['status'] != 'pushed' or not b.get('old'):
            continue
        r = ctx.skia if name.startswith('skia:') else ctx.flutter
        branch = name.split(':', 1)[-1]
        lease = '--force-with-lease=refs/heads/%s:%s' % (branch, b['new'])
        p = git(r['repo'], 'push', lease, r['origin'], '%s:refs/heads/%s' % (b['old'], branch),
                check=False)
        if p.returncode == 0:
            warnings = []
            update_local_branch(r['repo'], branch, b['old'], warnings)
            results[name] = 'restored to %s' % b['old'][:12] + ''.join('; ' + w for w in warnings)
        else:
            results[name] = 'not restored: ' + p.stderr.strip()[-200:]
    emit({'status': 'ok', 'run': args.run, 'branches': results})


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='command')
    p = sub.add_parser('init', help='write or update the local config')
    p.add_argument('--skia-repo')
    p.add_argument('--flutter-repo')
    p.add_argument('--tip-change', type=int, help='Gerrit change number at the top of the chain')
    p.set_defaults(func=cmd_init)
    p = sub.add_parser('check', help='read-only: report whether a sync is needed')
    p.set_defaults(func=cmd_check)
    p = sub.add_parser('run', help='start a sync')
    p.add_argument('--edit', nargs='?', const=True, default=None, metavar='BRANCH',
                   help='stop after rebuilding BRANCH (the base branch when no name is given, '
                        'or the foundation branch) so a change can be committed to it; the '
                        'change then flows into the branches built on it')
    p.add_argument('--take', action='append', metavar='BRANCH=COMMIT',
                   help='rebuild BRANCH from the commits of COMMIT instead of from its own '
                        'tip; for changing how commits are divided between branches. '
                        'May be given more than once')
    p.add_argument('--no-push', action='store_true',
                   help='rebuild and check in the sync worktrees but push and move nothing')
    p.set_defaults(func=cmd_run)
    p = sub.add_parser('continue', help='resume after resolving a conflict or failed check')
    p.add_argument('--push', action='store_true', help='push a run started with --no-push')
    p.set_defaults(func=cmd_continue)
    p = sub.add_parser('cannot-resolve', help='the waiting step is not the agent\'s to resolve')
    p.add_argument('--reason', required=True)
    p.set_defaults(func=cmd_cannot_resolve)
    p = sub.add_parser('status', help='show an unfinished run')
    p.set_defaults(func=cmd_status)
    p = sub.add_parser('abort', help='drop an unfinished run')
    p.set_defaults(func=cmd_abort)
    p = sub.add_parser('cleanup', help='delete the sync worktrees, engine dependencies and '
                                       'check logs; the next run recreates them')
    p.set_defaults(func=cmd_cleanup)
    p = sub.add_parser('undo', help='restore the branches a run pushed')
    p.add_argument('--run', required=True, help='run id from sync-log.jsonl')
    p.set_defaults(func=cmd_undo)
    args = parser.parse_args()
    if not getattr(args, 'func', None):
        parser.print_help()
        return EXIT_ERROR
    try:
        args.func(args)
    except Fatal as e:
        emit({'status': 'error', 'error': str(e)})
        return EXIT_ERROR
    return EXIT_OK


if __name__ == '__main__':
    sys.exit(main())
