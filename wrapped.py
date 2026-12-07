#!/usr/bin/env python3
"""Vibecoding Wrapped: local stats from Claude Code and Codex history.

Reads ~/.claude/projects (jsonl transcripts) and ~/.codex (sqlite indexes),
aggregates everything in memory, writes one self-contained HTML page into the
current directory and opens it. Nothing leaves the machine, no dependencies
beyond the standard library. The page template is embedded at the end of this file.

    python3 wrapped.py                      # -> ./wrapped.html, opened in the browser
    python3 wrapped.py --since 2026-01-01   # only this period
    python3 wrapped.py --json stats.json    # also dump raw numbers
    curl -fsSL <raw url of this file> | python3 - --no-open
"""
import argparse
import collections
import glob
import json
import multiprocessing
import os
import re
import sqlite3
import sys
import time
import webbrowser
from datetime import date, datetime, timedelta

HOME = os.path.expanduser('~')

# Record types that are large and carry nothing we count.
SKIP_PREFIXES = tuple(b'{"type":"' + t for t in (
    b'api-request', b'file-history', b'queue-operation', b'atis-latch', b'last-prompt',
    b'agent-name', b'tools-used', b'mode"', b'attachment'))

RE_REMINDER = re.compile(r'<system-reminder>.*?</system-reminder>', re.S)
RE_SWEAR = re.compile(
    r'\b(?:бля\w*|(?:на|по|о|а|ни|до|от)?ху[йеяёю]\w*|\w{0,4}пизд\w*'
    r'|(?:за|на|вы|у|до|отъ|съ|разъ|по|про|объ|долбо)?[её]б(?:ан|ал|ат|ну|уч|ись|аш|ёт|ет|у)\w*'
    r'|сук[аиу]|нахер|похер|херн\w+|хренов\w*|говн\w+|дерьм\w+|муда\w+|fuck\w*|shit\w*|wtf)\b', re.I)
RE_THANKS = re.compile(r'\b(?:спасибо|спс|пасиб\w*|благодар\w+|thanks|thx|thank you)\b', re.I)
RE_PLEASE = re.compile(r'\b(?:пожалуйста|плиз|пж|пжлст|please|pls)\b', re.I)
RE_COMMIT = re.compile(r'\b(git|arc)\s+(?:-\S+\s+)*commit\b')
RE_PUSH = re.compile(r'\b(?:git|arc)\s+push\b')
RE_PR = re.compile(r'\b(?:gh\s+pr\s+create|arc\s+pr\s+create)\b')
RE_SPLIT = re.compile(r'&&|\|\||[;|\n]')
RE_WORD = re.compile(r'^[A-Za-z][\w.+-]*$')
RE_SHELL_WRAP = re.compile(r'''^(?:/bin/|/usr/bin/)?(?:zsh|bash|sh) -l?c (['"])(.*)\1$''', re.S)
SKIP_CMDS = {'cd', 'echo', 'true', 'false', 'then', 'do', 'done', 'fi', 'if', 'for', 'while', 'else',
             'export', 'set', 'time', 'sudo', 'exit', 'printf', 'test', 'in', 'local', 'return'}


def parse_ts(s):
    try:
        return datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()
    except Exception:
        return None


def clean_prompt(content):
    """User message content -> (text, image count, has tool_result)."""
    if isinstance(content, str):
        parts, imgs = [content], 0
    elif isinstance(content, list):
        parts, imgs = [], 0
        for b in content:
            if not isinstance(b, dict):
                continue
            t = b.get('type')
            if t == 'text':
                parts.append(b.get('text') or '')
            elif t == 'image':
                imgs += 1
            elif t == 'tool_result':
                return None, 0, True
    else:
        return None, 0, False
    return RE_REMINDER.sub('', '\n'.join(parts)).strip(), imgs, False


def prompt_flags(text):
    return (len(RE_SWEAR.findall(text)), len(RE_THANKS.findall(text)), len(RE_PLEASE.findall(text)))


def patch_lines(tr):
    """toolUseResult of Edit/Write -> (added, removed)."""
    if not isinstance(tr, dict):
        return 0, 0
    sp = tr.get('structuredPatch')
    if sp:
        a = r = 0
        for h in sp:
            for ln in h.get('lines') or ():
                if ln[:1] == '+':
                    a += 1
                elif ln[:1] == '-':
                    r += 1
        return a, r
    if tr.get('type') == 'create' and isinstance(tr.get('content'), str):
        return tr['content'].count('\n') + 1, 0
    return 0, 0


def scan_claude_file(path):
    is_sub = '/subagents/' in path
    msgs, tools, results, prompts, cost, titles = {}, {}, {}, {}, {}, {}
    interrupts, prs, minutes = set(), set(), collections.defaultdict(set)
    misc = collections.Counter()
    try:
        fh = open(path, 'rb')
    except OSError:
        return None
    with fh:
        for raw in fh:
            if raw.startswith(SKIP_PREFIXES):
                continue
            try:
                r = json.loads(raw)
            except Exception:
                continue
            t = r.get('type')
            if t == 'assistant':
                m = r.get('message') or {}
                model = m.get('model')
                ts = parse_ts(r.get('timestamp') or '')
                if ts is None or not model or model.startswith('<'):
                    continue
                sid = r.get('sessionId')
                minutes[sid].add(int(ts // 60))
                u = m.get('usage') or {}
                out = u.get('output_tokens') or 0
                key = m.get('id') or r.get('uuid')
                old = msgs.get(key)
                # Old versions logged subagent replies before the final usage arrived:
                # no stop_reason and a placeholder output_tokens.
                final = m.get('stop_reason') is not None or bool(old and old[10])
                if old is None or out >= old[3]:
                    think = (u.get('output_tokens_details') or {}).get('thinking_tokens') or 0
                    msgs[key] = (ts, model, u.get('input_tokens') or 0, out,
                                 u.get('cache_creation_input_tokens') or 0,
                                 u.get('cache_read_input_tokens') or 0, think,
                                 r.get('cwd') or '', sid, is_sub, final)
                elif final and not old[10]:
                    msgs[key] = old[:10] + (True,)
                for b in m.get('content') or ():
                    if not isinstance(b, dict):
                        continue
                    if b.get('type') == 'tool_use':
                        name, inp = b.get('name') or '?', b.get('input') or {}
                        if not isinstance(inp, dict):
                            inp = {}
                        if name == 'Bash':
                            detail = (inp.get('command') or '')[:600]
                        elif name in ('Edit', 'Write', 'MultiEdit', 'NotebookEdit'):
                            detail = inp.get('file_path') or inp.get('notebook_path') or ''
                        elif name == 'Skill':
                            detail = inp.get('skill') or ''
                        elif name in ('Agent', 'Task'):
                            detail = inp.get('subagent_type') or 'general-purpose'
                        else:
                            detail = ''
                        tools[b.get('id')] = (name, detail, ts)
            elif t == 'user':
                ts = parse_ts(r.get('timestamp') or '')
                if ts is None:
                    continue
                m = r.get('message') or {}
                text, imgs, is_result = clean_prompt(m.get('content'))
                if is_result:
                    a, d = patch_lines(r.get('toolUseResult'))
                    for b in m['content']:
                        if isinstance(b, dict) and b.get('type') == 'tool_result':
                            results[b.get('tool_use_id')] = (bool(b.get('is_error')), a, d)
                    continue
                if text is None or r.get('isSidechain') or is_sub:
                    continue
                if text.startswith('[Request interrupted'):
                    interrupts.add(r.get('uuid'))
                    continue
                if r.get('isMeta') or r.get('isCompactSummary') or r.get('promptSource') == 'system':
                    continue
                if r.get('turnOrigin') not in (None, 'human'):
                    continue
                if text.startswith('<bash-input>'):
                    misc['bang'] += 1
                    continue
                if text.startswith(('<', '[Image:', 'This session is being continued', 'Caveat:')):
                    continue
                if text == 'Try again':
                    misc['retry'] += 1
                    continue
                if not text and not imgs:
                    continue
                sid = r.get('sessionId')
                minutes[sid].add(int(ts // 60))
                short = text.lower().strip(' .!?') if len(text) <= 32 else None
                prompts[r.get('uuid')] = (ts, len(text), len(text.split()), prompt_flags(text), imgs,
                                          r.get('cwd') or '', sid, short)
            elif t == 'cost-state':
                sid = r.get('sessionId')
                if sid and (sid not in cost or (r.get('totalCostUSD') or 0) >= cost[sid]['usd']):
                    cost[sid] = {'usd': r.get('totalCostUSD') or 0,
                                 'api_ms': r.get('totalAPIDuration') or 0,
                                 'tool_ms': r.get('totalToolDuration') or 0,
                                 'models': {k: [v.get('inputTokens') or 0, v.get('outputTokens') or 0,
                                                v.get('cacheCreationInputTokens') or 0,
                                                v.get('cacheReadInputTokens') or 0, v.get('costUSD') or 0]
                                            for k, v in (r.get('modelUsage') or {}).items()}}
            elif t == 'custom-title':
                if r.get('sessionId') and r.get('customTitle'):
                    titles[r['sessionId']] = r['customTitle']
            elif t == 'pr-link':
                if r.get('prUrl'):
                    prs.add(r['prUrl'])
            elif t == 'system' and r.get('subtype') == 'api_error':
                misc['api_errors'] += 1
    return {'msgs': msgs, 'tools': tools, 'results': results, 'prompts': prompts, 'cost': cost,
            'titles': titles, 'interrupts': interrupts, 'prs': prs,
            'minutes': {k: v for k, v in minutes.items()}, 'misc': misc, 'top': not is_sub}


def project_name(cwd):
    if not cwd:
        return '?'
    p = cwd.rstrip('/')
    if '/scratch-workspaces/' in p or '/local-agent-mode-sessions/' in p or '/Documents/Codex/' in p + '/':
        return 'без папки'
    for marker in ('/.claude/worktrees', '/.claude-worktrees', '/.worktrees'):
        if marker in p:
            p = p.split(marker)[0]
    m = re.search(r'/\.codex/worktrees/[^/]+/([^/]+)', p)
    if m:
        return m.group(1)
    m = re.match(re.escape(HOME) + r'/(arcadias?)(/|$)', p)
    if m:
        return 'arcadia'
    if p == HOME:
        return '~'
    m = re.match(re.escape(HOME) + r'/(?:proj|projects|code|src|dev|work|IdeaProjects|Documents|Desktop|Downloads)/([^/]+)', p)
    if m:
        return m.group(1)
    m = re.match(re.escape(HOME) + r'/([^/]+)', p)
    if m:
        return m.group(1)
    return os.path.basename(p) or p


def model_name(m):
    if not m.startswith('claude-'):
        return m
    parts = re.sub(r'-20\d{6}$', '', m[7:]).split('-')
    words = [p.title() for p in parts if not p.isdigit()]
    nums = [p for p in parts if p.isdigit()]
    return (' '.join(words) + ' ' + '.'.join(nums)).strip()


def bash_commands(cmd):
    """First word of each simple command in a shell line (heredoc bodies dropped)."""
    cmd = cmd.split('<<')[0]
    out = []
    for seg in RE_SPLIT.split(cmd):
        words = seg.strip().split()
        while words and ('=' in words[0] or words[0] in ('sudo', 'time', 'timeout', 'nohup', 'env', 'exec')
                         or words[0][:1].isdigit()):
            words.pop(0)
        if not words:
            continue
        w = os.path.basename(words[0].strip('()"\'`'))
        if not w:
            continue
        if w == 'ya' and len(words) > 1 and RE_WORD.match(words[1]):
            w = 'ya ' + words[1]
        if RE_WORD.match(w.split()[0]) and w not in SKIP_CMDS:
            out.append(w)
    return out


def day_of(ts):
    lt = time.localtime(ts)
    return '%04d-%02d-%02d' % (lt.tm_year, lt.tm_mon, lt.tm_mday), lt


def active_minutes(mins):
    """Minutes of activity: gaps up to 5 minutes count as work, longer ones as a break."""
    s = sorted(mins)
    total = 1 if s else 0
    for a, b in zip(s, s[1:]):
        total += (b - a) if b - a <= 5 else 1
    return total


class Agg:
    def __init__(self, since, until):
        self.since, self.until = since, until
        self.tok = collections.Counter()          # in/out/cw/cr/think per source
        self.models = collections.defaultdict(lambda: [0, 0, 0, ''])   # tokens, output, msgs, src
        self.projects = collections.defaultdict(lambda: [0, 0, set()])  # tokens, prompts, sessions
        self.days = collections.defaultdict(lambda: [0, 0, 0])          # claude tok, codex tok, prompts
        self.hours = [0] * 24
        self.weekdays = [0] * 7
        self.tools = collections.Counter()
        self.bash = collections.Counter()
        self.mcp = collections.Counter()
        self.skills = collections.Counter()
        self.agents = collections.Counter()
        self.exts = collections.Counter()
        self.phrases = collections.Counter()
        self.c = collections.Counter()            # scalar counters
        self.longest_prompt = 0
        self.prompt_lens = []

    def ok(self, ts):
        return (self.since is None or ts >= self.since) and (self.until is None or ts < self.until)

    def prompt(self, ts, nchar, flags, imgs, cwd, short, src):
        d, lt = day_of(ts)
        self.days[d][2] += 1
        self.hours[lt.tm_hour] += 1
        self.weekdays[lt.tm_wday] += 1
        self.projects[project_name(cwd)][1] += 1
        self.c['prompts'] += 1
        self.c['prompts_' + src] += 1
        self.c['prompt_chars'] += nchar
        self.c['swears'] += flags[0]
        self.c['swear_prompts'] += 1 if flags[0] else 0
        self.c['thanks'] += flags[1]
        self.c['please'] += flags[2]
        self.c['images'] += imgs
        self.longest_prompt = max(self.longest_prompt, nchar)
        self.prompt_lens.append(nchar)
        if short:
            self.phrases[short] += 1

    def shell(self, cmd, ok):
        for w in bash_commands(cmd):
            self.bash[w] += 1
        if not ok:
            return
        for m in RE_COMMIT.finditer(cmd.split('<<')[0]):
            self.c['commits_' + m.group(1)] += 1
            break
        if RE_PUSH.search(cmd):
            self.c['pushes'] += 1
        if RE_PR.search(cmd):
            self.c['prs_created'] += 1

    def edit(self, path, added, removed):
        self.c['lines_added'] += added
        self.c['lines_removed'] += removed
        ext = os.path.splitext(path)[1].lower().lstrip('.')
        if ext and len(ext) <= 8:
            self.exts[ext] += added + removed


def pool_map(fn, items, jobs):
    """Unordered parallel map. Fork is used on purpose: the default spawn method has to
    re-import the main script, which does not exist when the code is piped into python."""
    if jobs > 1 and 'fork' in multiprocessing.get_all_start_methods():
        with multiprocessing.get_context('fork').Pool(jobs) as pool:
            yield from pool.imap_unordered(fn, items, chunksize=8)
    else:
        yield from map(fn, items)


def collect_claude(agg, root, jobs):
    files = glob.glob(os.path.join(root, '**', '*.jsonl'), recursive=True)
    files.sort(key=lambda p: -os.path.getsize(p))
    msgs, tools, results, prompts, cost, titles = {}, {}, {}, {}, {}, {}
    interrupts, prs, minutes = set(), set(), collections.defaultdict(set)
    misc, top_sessions, done = collections.Counter(), 0, 0
    for res in pool_map(scan_claude_file, files, jobs):
        done += 1
        if done % 200 == 0 or done == len(files):
            print(f'\r  Claude: {done}/{len(files)} файлов', end='', file=sys.stderr)
        if not res:
            continue
        for k, v in res['msgs'].items():
            old = msgs.get(k)
            if old is None:
                msgs[k] = v
            else:
                best = v if v[3] >= old[3] else old
                msgs[k] = best[:10] + (old[10] or v[10],)
        tools.update(res['tools'])
        results.update(res['results'])
        prompts.update(res['prompts'])
        titles.update(res['titles'])
        for sid, c in res['cost'].items():
            if sid not in cost or c['usd'] >= cost[sid]['usd']:
                cost[sid] = c
        interrupts |= res['interrupts']
        prs |= res['prs']
        for sid, s in res['minutes'].items():
            minutes[sid] |= s
        misc.update(res['misc'])
    print(file=sys.stderr)

    sess_tok, sess_cwd, sess_msgs = collections.Counter(), {}, collections.Counter()
    all_w = collections.Counter()
    avg_num, avg_den = collections.Counter(), collections.Counter()
    for v in msgs.values():
        if v[10] and v[9]:
            avg_num[v[1]] += v[3]
            avg_den[v[1]] += 1
    for ts, model, inp, out, cw, cr, think, cwd, sid, is_sub, final in msgs.values():
        if not agg.ok(ts):
            continue
        if not final and avg_den[model] >= 100:
            guess = avg_num[model] // avg_den[model]
            if guess > out:
                agg.tok['output_imputed'] += guess - out
                out = guess
        total = inp + out + cw + cr
        agg.tok['input'] += inp
        agg.tok['output'] += out
        agg.tok['cache_write'] += cw
        agg.tok['cache_read'] += cr
        agg.tok['thinking'] += think
        agg.tok['claude'] += total
        agg.c['messages_claude'] += 1
        agg.c['sub_messages'] += 1 if is_sub else 0
        mm = agg.models[model_name(model)]
        mm[0] += total; mm[1] += out; mm[2] += 1; mm[3] = 'claude'
        pr = agg.projects[project_name(cwd)]
        pr[0] += total; pr[2].add(sid)
        agg.days[day_of(ts)[0]][0] += total
        sess_tok[sid] += total
        sess_cwd.setdefault(sid, cwd)
        sess_msgs[sid] += 1
        all_w[model] += inp + 5 * out + 2 * cw + 0.1 * cr

    for uid, (ts, nchar, nwords, flags, imgs, cwd, sid, short) in prompts.items():
        if agg.ok(ts):
            agg.prompt(ts, nchar, flags, imgs, cwd, short, 'claude')

    for tid, (name, detail, ts) in tools.items():
        if not agg.ok(ts):
            continue
        res = results.get(tid)
        ok = res is not None and not res[0]
        agg.c['tool_calls'] += 1
        agg.c['tool_errors'] += 1 if res and res[0] else 0
        if name.startswith('mcp__'):
            parts = name.split('__')
            agg.mcp[parts[1]] += 1
            if parts[1].startswith('ccd_'):   # desktop app plumbing, not real work
                continue
            agg.tools[parts[1] + ' · ' + '__'.join(parts[2:])] += 1
            continue
        agg.tools[name] += 1
        if name == 'Bash':
            agg.shell(detail, ok)
        elif name in ('Edit', 'Write', 'MultiEdit', 'NotebookEdit') and res and ok:
            agg.edit(detail, res[1], res[2])
        elif name == 'Skill' and detail:
            agg.skills[detail.split(':')[-1]] += 1
        elif name in ('Agent', 'Task'):
            agg.agents[detail] += 1
            agg.c['subagents'] += 1

    # Cost at API prices. Claude Code logs a running dollar total per session, but those totals
    # are inherited by forked sessions, so summing them double counts. Instead take the price per
    # weighted token that those records imply for each model and apply it to the deduplicated
    # tokens. Weights are the public price ratios: output 5x, 1h cache write 2x, cache read 0.1x.
    rate_num, rate_den = collections.Counter(), collections.Counter()
    for c in cost.values():
        for model, (i, o, cw, cr, usd) in c['models'].items():
            rate_num[model] += usd
            rate_den[model] += i + 5 * o + 2 * cw + 0.1 * cr
    rates = {m: rate_num[m] / rate_den[m] for m in rate_den if rate_den[m] > 0}
    fallback = (sum(rate_num.values()) / sum(rate_den.values())) if sum(rate_den.values()) else 0
    agg.c['usd'] = sum(w * rates.get(m, fallback) for m, w in all_w.items())
    sess_cost = {sid: c['usd'] for sid, c in cost.items() if sess_msgs[sid] >= 50}

    act = {sid: active_minutes(m) for sid, m in minutes.items() if sid in sess_tok}
    agg.c['agent_minutes_claude'] = sum(act.values())
    agg.c['sessions_claude'] = len(sess_tok)
    agg.c['interrupts'] += len(interrupts)
    agg.c['prs_linked'] = len(prs)
    agg.c['bang'] = misc['bang']
    agg.c['retries'] = misc['retry']
    agg.c['api_errors'] = misc['api_errors']

    def sess(sid):
        return {'title': titles.get(sid) or 'без названия', 'project': project_name(sess_cwd.get(sid, ''))}
    rec = {}
    if act:
        sid = max(act, key=act.get)
        rec['longest_session'] = dict(sess(sid), hours=round(act[sid] / 60, 1))
    if sess_cost:
        sid = max(sess_cost, key=sess_cost.get)
        rec['priciest_session'] = dict(sess(sid), usd=round(sess_cost[sid], 2))
    if sess_tok:
        sid = max(sess_tok, key=sess_tok.get)
        rec['biggest_session'] = dict(sess(sid), tokens=sess_tok[sid])
    return rec


def newest(pattern):
    found = sorted(glob.glob(pattern), key=lambda p: [int(x) for x in re.findall(r'\d+', os.path.basename(p))])
    return found[-1] if found else None


def collect_codex(agg, root):
    state, hist = newest(os.path.join(root, 'state_*.sqlite')), newest(os.path.join(root, 'thread_history_*.sqlite'))
    if not state:
        return False
    db = sqlite3.connect(f'file:{state}?mode=ro', uri=True)
    cols = {r[1] for r in db.execute('pragma table_info(threads)')}
    sel = ', '.join(c if c in cols else f'NULL as {c}' for c in
                    ('id', 'created_at', 'created_at_ms', 'source', 'thread_source', 'cwd', 'tokens_used', 'model'))
    threads = {}
    for tid, created, created_ms, source, tsrc, cwd, tokens, model in db.execute(f'select {sel} from threads'):
        ts = created_ms / 1000 if created_ms else (created / 1000 if created and created > 1e11 else created or 0)
        kind = tsrc or ''
        if 'guardian' in kind or 'guardian' in (source or ''):
            kind = 'guardian'
        elif kind == 'subagent' or 'subagent' in (source or ''):
            kind = 'sub'
        else:
            kind = 'user'
        threads[tid] = {'ts': ts, 'kind': kind, 'cwd': cwd or '', 'tokens': tokens or 0,
                        'model': model or '?', 'days': collections.Counter()}
    db.close()

    if hist:
        db = sqlite3.connect(f'file:{hist}?mode=ro', uri=True)
        for tid, typ, ms, raw in db.execute('select thread_id, item_type, created_at_ms, item_json from thread_items'):
            ts = (ms or 0) / 1000
            th = threads.get(tid)
            if th is not None and ts:
                th['days'][day_of(ts)[0]] += 1
            if not ts or not agg.ok(ts) or typ not in ('commandExecution', 'fileChange', 'userMessage',
                                                       'mcpToolCall', 'webSearch'):
                continue
            agg.c['tool_calls'] += 0 if typ == 'userMessage' else 1
            if typ == 'webSearch':
                agg.tools['web_search (Codex)'] += 1
                continue
            try:
                it = json.loads(raw)
            except Exception:
                continue
            if typ == 'commandExecution':
                agg.tools['exec (Codex)'] += 1
                cmd = it.get('command') or ''
                m = RE_SHELL_WRAP.match(cmd)
                if m:
                    cmd = m.group(2).replace('\\"', '"')
                agg.shell(cmd, it.get('status') == 'completed' and it.get('exitCode') in (0, None))
            elif typ == 'fileChange':
                agg.tools['apply_patch (Codex)'] += 1
                if it.get('status') != 'completed':
                    continue
                for ch in it.get('changes') or ():
                    a = d = 0
                    for ln in (ch.get('diff') or '').split('\n'):
                        if ln[:1] == '+' and ln[:3] != '+++':
                            a += 1
                        elif ln[:1] == '-' and ln[:3] != '---':
                            d += 1
                    agg.edit(ch.get('path') or '', a, d)
            elif typ == 'mcpToolCall':
                agg.mcp[(it.get('server') or '?') + ' (Codex)'] += 1
                agg.tools[f"{it.get('server')} · {it.get('tool')} (Codex)"] += 1
            elif typ == 'userMessage' and th is not None and th['kind'] == 'user':
                text, imgs = [], 0
                for b in it.get('content') or ():
                    if b.get('type') == 'text':
                        text.append(b.get('text') or '')
                    elif 'image' in (b.get('type') or '').lower():
                        imgs += 1
                text = RE_REMINDER.sub('', '\n'.join(text)).strip()
                if not text and not imgs:
                    continue
                short = text.lower().strip(' .!?') if len(text) <= 32 else None
                agg.prompt(ts, len(text), prompt_flags(text), imgs, th['cwd'], short, 'codex')
        tcols = {r[1] for r in db.execute('pragma table_info(thread_turns)')}
        if {'status', 'duration_ms', 'started_at'} <= tcols:
            for status, dur, started in db.execute('select status, duration_ms, started_at from thread_turns'):
                ts = (started or 0) / (1000 if started and started > 1e11 else 1)
                if ts and not agg.ok(ts):
                    continue
                agg.c['agent_minutes_codex'] += (dur or 0) / 60000
                agg.c['interrupts'] += 1 if status == 'interrupted' else 0
        db.close()

    for th in threads.values():
        # Tokens are stored per thread; spread them over the days the thread was active.
        spread = th['days'] or collections.Counter({day_of(th['ts'])[0]: 1}) if th['ts'] else None
        if not spread:
            continue
        n, counted = sum(spread.values()), 0
        for d, k in spread.items():
            ts = time.mktime(time.strptime(d, '%Y-%m-%d')) + 43200
            if not agg.ok(ts):
                continue
            part = th['tokens'] * k // n
            agg.days[d][1] += part
            counted += part
        if not counted:
            continue
        agg.tok['codex'] += counted
        agg.c['threads_codex_' + th['kind']] += 1
        mm = agg.models[th['model']]
        mm[0] += counted; mm[2] += 1; mm[3] = 'codex'
        pr = agg.projects[project_name(th['cwd'])]
        pr[0] += counted
        if th['kind'] == 'user':
            pr[2].add(id(th))
    return True


def streak(days_with_prompts):
    best = cur = 0
    best_end = prev = None
    for d in sorted(days_with_prompts):
        dd = date.fromisoformat(d)
        cur = cur + 1 if prev and dd - prev == timedelta(days=1) else 1
        if cur > best:
            best, best_end = cur, dd
        prev = dd
    if not best:
        return {'days': 0}
    return {'days': best, 'from': (best_end - timedelta(days=best - 1)).isoformat(), 'to': best_end.isoformat()}


def build(args):
    since = time.mktime(time.strptime(args.since, '%Y-%m-%d')) if args.since else None
    until = time.mktime(time.strptime(args.until, '%Y-%m-%d')) + 86400 if args.until else None
    agg = Agg(since, until)
    records, has_claude, has_codex = {}, False, False
    if not args.no_claude and os.path.isdir(args.claude_dir):
        records = collect_claude(agg, args.claude_dir, args.jobs)
        has_claude = agg.tok['claude'] > 0
    if not args.no_codex and os.path.isdir(args.codex_dir):
        print('  Codex: читаю sqlite', file=sys.stderr)
        has_codex = collect_codex(agg, args.codex_dir) and agg.tok['codex'] > 0

    days = {d: v for d, v in sorted(agg.days.items()) if any(v)}
    if not days:
        sys.exit('Данных не нашлось: проверь --claude-dir / --codex-dir и период.')
    busiest = max(days, key=lambda d: days[d][0] + days[d][1])
    chatty = max(days, key=lambda d: days[d][2])
    top = lambda counter, n: [[k, v] for k, v in counter.most_common(n)]
    c = agg.c
    return {
        'generated': datetime.now().isoformat(timespec='minutes'),
        'period': {'from': min(days), 'to': max(days), 'active_days': len(days)},
        'sources': {'claude': has_claude, 'codex': has_codex},
        'tokens': {'total': agg.tok['claude'] + agg.tok['codex'], 'claude': agg.tok['claude'],
                   'codex': agg.tok['codex'], 'input': agg.tok['input'], 'output': agg.tok['output'],
                   'cache_write': agg.tok['cache_write'], 'cache_read': agg.tok['cache_read'],
                   'thinking': agg.tok['thinking'], 'output_imputed': agg.tok['output_imputed']},
        'claude': {'sessions': c['sessions_claude'], 'messages': c['messages_claude'],
                   'sub_messages': c['sub_messages'], 'prompts': c['prompts_claude'],
                   'agent_hours': round(c['agent_minutes_claude'] / 60, 1)},
        'codex': {'threads': c['threads_codex_user'], 'subagents': c['threads_codex_sub'],
                  'guardians': c['threads_codex_guardian'], 'prompts': c['prompts_codex'],
                  'agent_hours': round(c['agent_minutes_codex'] / 60, 1)},
        'cost': {'usd': round(c['usd'], 2)},
        'models': sorted(([k, v[0], v[1], v[2], v[3]] for k, v in agg.models.items()), key=lambda x: -x[1])[:8],
        'projects': sorted(([k, v[0], v[1], len(v[2])] for k, v in agg.projects.items()), key=lambda x: -x[1])[:8],
        'project_count': len(agg.projects),
        'days': {d: v for d, v in days.items()},
        'hours': agg.hours, 'weekdays': agg.weekdays,
        'streak': streak(d for d, v in days.items() if v[2]),
        'busiest_day': {'date': busiest, 'tokens': days[busiest][0] + days[busiest][1]},
        'chattiest_day': {'date': chatty, 'prompts': days[chatty][2]},
        'tools': top(agg.tools, 10), 'tool_calls': c['tool_calls'], 'tool_errors': c['tool_errors'],
        'bash': top(agg.bash, 14), 'mcp': top(agg.mcp, 8), 'skills': top(agg.skills, 8),
        'agents': top(agg.agents, 6), 'subagents': c['subagents'] + c['threads_codex_sub'],
        'git': {'commits_git': c['commits_git'], 'commits_arc': c['commits_arc'], 'pushes': c['pushes'],
                'prs_created': c['prs_created'], 'prs_linked': c['prs_linked']},
        'lines': {'added': c['lines_added'], 'removed': c['lines_removed']},
        'exts': top(agg.exts, 8),
        'prompts': {'count': c['prompts'], 'avg_chars': round(c['prompt_chars'] / c['prompts']) if c['prompts'] else 0,
                    'chars': c['prompt_chars'], 'longest': agg.longest_prompt,
                    'median_chars': sorted(agg.prompt_lens)[len(agg.prompt_lens) // 2] if agg.prompt_lens else 0, 'interrupts': c['interrupts'],
                    'swears': c['swears'], 'swear_prompts': c['swear_prompts'], 'thanks': c['thanks'],
                    'please': c['please'], 'images': c['images'], 'retries': c['retries'], 'bang': c['bang'],
                    'phrases': [p for p in top(agg.phrases, 40) if p[1] >= 3][:10]},
        'records': records,
        'api_errors': c['api_errors'],
    }


def main():
    ap = argparse.ArgumentParser(prog='wrapped.py', description='Vibecoding Wrapped: статистика из локальной истории Claude Code и Codex')
    ap.add_argument('--claude-dir', default=os.path.join(HOME, '.claude', 'projects'))
    ap.add_argument('--codex-dir', default=os.path.join(HOME, '.codex'))
    ap.add_argument('--since', help='с какой даты считать, YYYY-MM-DD')
    ap.add_argument('--until', help='по какую дату включительно, YYYY-MM-DD')
    ap.add_argument('--no-claude', action='store_true')
    ap.add_argument('--no-codex', action='store_true')
    ap.add_argument('--out', default='wrapped.html', help='куда писать страницу (по умолчанию ./wrapped.html)')
    ap.add_argument('--no-open', action='store_true', help='не открывать страницу в браузере')
    ap.add_argument('--json', help='дополнительно сохранить сырые цифры в JSON')
    ap.add_argument('--jobs', type=int, default=max(1, (os.cpu_count() or 2) - 1))
    args = ap.parse_args()

    t0 = time.time()
    data = build(args)
    blob = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    if args.json:
        with open(args.json, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    out = os.path.abspath(args.out)
    with open(out, 'w', encoding='utf-8') as f:
        f.write(TEMPLATE.replace('/*__DATA__*/null', blob.replace('</', '<\\/')))
    print(f'Готово за {time.time() - t0:.0f} с: {out}', file=sys.stderr)
    if not args.no_open:
        webbrowser.open('file://' + out)


TEMPLATE = r'''<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Vibecoding Wrapped</title>
<style>
  :root {
    --ink: #0b0b0f; --paper: #f4f1ea; --lime: #c6ff3d; --pink: #ff4fa3; --blue: #2b3bff;
    --orange: #ff6b2c; --yellow: #ffd23d; --violet: #7a3cff; --mint: #19d38a;
  }
  * { box-sizing: border-box; margin: 0; }
  html { scroll-snap-type: y mandatory; scroll-behavior: smooth; background: var(--ink); }
  body {
    font-family: "SF Pro Display", -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, sans-serif;
    color: var(--paper); -webkit-font-smoothing: antialiased; font-feature-settings: "tnum";
  }
  .slide {
    position: relative; min-height: 100svh; scroll-snap-align: start; overflow: hidden;
    display: flex; align-items: center; justify-content: center;
    padding: clamp(44px, 6vh, 96px) clamp(20px, 6vw, 80px) clamp(28px, 5vh, 72px);
    background: var(--bg); color: var(--fg);
  }
  .slide::before, .slide::after {
    content: ""; position: absolute; pointer-events: none; border-radius: 50%;
  }
  .slide::before {
    width: 70vmax; height: 70vmax; right: -28vmax; top: -30vmax;
    background: repeating-radial-gradient(circle, var(--ac) 0 2.2vmax, transparent 2.2vmax 4.4vmax); opacity: .16;
  }
  .slide::after {
    width: 34vmax; height: 34vmax; left: -14vmax; bottom: -16vmax; background: var(--ac); opacity: .18;
  }
  .slide:nth-child(even)::before { right: auto; left: -30vmax; top: auto; bottom: -34vmax; }
  .slide:nth-child(even)::after { left: auto; right: -12vmax; bottom: auto; top: -14vmax; }
  .in { position: relative; z-index: 1; width: 100%; max-width: 980px; }
  .in > * { transition: opacity .7s ease, transform .7s cubic-bezier(.2,.8,.2,1); }
  .slide:not(.on) .in > * { opacity: 0; transform: translateY(26px); }
  .slide.on .in > *:nth-child(2) { transition-delay: .08s; }
  .slide.on .in > *:nth-child(3) { transition-delay: .16s; }
  .slide.on .in > *:nth-child(4) { transition-delay: .24s; }
  .slide.on .in > *:nth-child(5) { transition-delay: .32s; }
  .slide.on .in > *:nth-child(n+6) { transition-delay: .4s; }

  .kicker { font-size: clamp(15px, 2.1vw, 22px); font-weight: 700; letter-spacing: .02em; text-transform: uppercase; opacity: .78; }
  .huge { font-size: clamp(64px, min(15vw, 21vh), 190px); font-weight: 900; line-height: .92; letter-spacing: -.05em; margin: .08em 0 .04em -.04em; }
  .big { font-size: clamp(40px, min(8.4vw, 13vh), 104px); font-weight: 900; line-height: .96; letter-spacing: -.04em; margin: .1em 0; overflow-wrap: anywhere; }
  .unit { font-size: clamp(24px, 4.4vw, 52px); font-weight: 800; letter-spacing: -.02em; }
  .lead { font-size: clamp(18px, 2.5vw, 28px); font-weight: 600; line-height: 1.3; max-width: 30em; margin-top: .9em; }
  .lead b, .note b { font-weight: 900; }
  .note { font-size: clamp(14px, 1.6vw, 17px); line-height: 1.45; opacity: .72; margin-top: 1.4em; max-width: 44em; }
  .mark { background: var(--ac); color: var(--on); padding: 0 .22em; border-radius: .18em; box-decoration-break: clone; -webkit-box-decoration-break: clone; }

  .bars { display: grid; gap: clamp(8px, 1.3vh, 14px); margin-top: clamp(20px, 3.4vh, 36px); }
  .bar { display: grid; grid-template-columns: minmax(90px, 30%) 1fr auto; gap: 14px; align-items: center; font-size: clamp(14px, 1.8vw, 19px); font-weight: 700; }
  .bar .name { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .bar .track { height: clamp(14px, 2.4vh, 24px); border-radius: 99px; background: color-mix(in srgb, var(--fg) 14%, transparent); overflow: hidden; }
  .bar .fill { height: 100%; width: 0; border-radius: 99px; background: var(--ac); transition: width 1.1s cubic-bezier(.2,.8,.2,1) .25s; }
  .bar:first-child .fill { background: var(--fg); }
  .slide.on .bar .fill { width: var(--w); }
  .bar .val { min-width: 5.2em; text-align: right; opacity: .85; }
  .bar .tag { font-size: .68em; font-weight: 800; padding: .1em .5em; border-radius: 99px; border: 1.5px solid currentColor; margin-left: .5em; opacity: .7; vertical-align: .1em; }

  .seg { display: flex; height: clamp(26px, 4.6vh, 44px); border-radius: 12px; overflow: hidden; margin-top: clamp(22px, 4vh, 40px); gap: 3px; }
  .seg i { display: block; min-width: 5px; flex: var(--f) 1 0; }
  .legend { display: flex; flex-wrap: wrap; gap: 8px 22px; margin-top: 12px; font-size: clamp(13px, 1.5vw, 16px); font-weight: 700; }
  .legend span::before { content: ""; display: inline-block; width: .8em; height: .8em; border-radius: 3px; background: var(--c); margin-right: .45em; vertical-align: -.05em; }

  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: clamp(10px, 1.6vw, 18px); margin-top: clamp(20px, 3.4vh, 36px); }
  .cell { border-radius: 20px; padding: clamp(14px, 2vw, 22px); background: color-mix(in srgb, var(--fg) 9%, transparent); }
  .cell .n { font-size: clamp(28px, 4.4vw, 50px); font-weight: 900; letter-spacing: -.03em; line-height: 1.05; overflow-wrap: break-word; }
  .cell .l { font-size: clamp(13px, 1.5vw, 16px); font-weight: 600; opacity: .78; margin-top: .5em; line-height: 1.3; }
  .cell.hot { background: var(--ac); color: var(--on); }

  .chips { display: flex; flex-wrap: wrap; gap: 8px; margin-top: clamp(16px, 2.6vh, 26px); }
  .chip { font-size: clamp(14px, 1.8vw, 19px); font-weight: 800; padding: .34em .8em; border-radius: 99px; border: 2px solid currentColor; }
  .chip small { font-weight: 700; opacity: .65; margin-left: .35em; font-size: .82em; }
  .chip:first-child { background: var(--fg); color: var(--bg); border-color: var(--fg); }
  .two { display: grid; grid-template-columns: 1fr 1fr; gap: 0 clamp(16px, 3vw, 36px); }
  .sub { font-size: clamp(13px, 1.5vw, 16px); font-weight: 800; text-transform: uppercase; letter-spacing: .06em; opacity: .7; margin-top: clamp(20px, 3.2vh, 34px); }

  .vs { display: grid; grid-template-columns: 1fr 1fr; gap: clamp(12px, 2.4vw, 28px); margin-top: clamp(18px, 3vh, 32px); }
  .vs > div { border-radius: 24px; padding: clamp(16px, 2.6vw, 30px); background: color-mix(in srgb, var(--fg) 10%, transparent); }
  .vs > div.win { background: var(--ac); color: var(--on); }
  .vs h3 { font-size: clamp(20px, 3vw, 34px); font-weight: 900; letter-spacing: -.02em; }
  .vs .pct { font-size: clamp(48px, 9vw, 112px); font-weight: 900; letter-spacing: -.05em; line-height: 1; margin: .1em 0; }
  .vs dl { display: grid; grid-template-columns: 1fr auto; gap: 6px 12px; font-size: clamp(13px, 1.6vw, 17px); font-weight: 700; margin-top: 10px; }
  .vs dt { opacity: .75; } .vs dd { text-align: right; font-weight: 900; }

  .clock { display: grid; grid-template-columns: repeat(24, 1fr); gap: clamp(2px, .5vw, 6px); align-items: end; height: clamp(110px, 22vh, 200px); margin-top: clamp(20px, 3.4vh, 36px); }
  .clock i { display: block; height: 0; border-radius: 6px 6px 2px 2px; background: color-mix(in srgb, var(--fg) 34%, transparent); transition: height .9s cubic-bezier(.2,.8,.2,1); transition-delay: calc(var(--i) * 18ms + .2s); }
  .clock i.peak { background: var(--ac); }
  .slide.on .clock i { height: var(--h); }
  .axis { display: grid; grid-template-columns: repeat(24, 1fr); gap: clamp(2px, .5vw, 6px); font-size: 12px; font-weight: 700; opacity: .65; margin-top: 6px; text-align: center; }
  .week { display: grid; grid-template-columns: repeat(7, 1fr); gap: 8px; margin-top: clamp(16px, 2.6vh, 26px); }
  .week div { text-align: center; font-size: clamp(12px, 1.5vw, 15px); font-weight: 800; }
  .week i { display: block; height: clamp(26px, 4.4vh, 42px); border-radius: 10px; background: var(--ac); opacity: var(--o); margin-bottom: 6px; }

  .cal { display: grid; grid-auto-flow: column; grid-template-rows: repeat(7, 1fr); gap: clamp(2px, .4vw, 5px); margin-top: clamp(18px, 3vh, 32px); width: 100%; max-width: 760px; }
  .cal i { display: block; aspect-ratio: 1; border-radius: 22%; background: var(--fg); opacity: var(--o); }
  .cal i.none { opacity: .07; }

  .records { display: grid; gap: clamp(12px, 2vh, 20px); margin-top: clamp(18px, 3vh, 30px); }
  .rec { border-left: 6px solid var(--ac); padding-left: clamp(14px, 2vw, 22px); }
  .rec .t { font-size: clamp(13px, 1.5vw, 16px); font-weight: 800; text-transform: uppercase; letter-spacing: .06em; opacity: .7; }
  .rec .v { font-size: clamp(26px, 4.6vw, 54px); font-weight: 900; letter-spacing: -.03em; line-height: 1.05; margin: .12em 0; }
  .rec .d { font-size: clamp(14px, 1.8vw, 19px); font-weight: 600; opacity: .85; }

  .card { border-radius: 32px; padding: clamp(22px, 4vw, 44px); background: linear-gradient(140deg, var(--violet), var(--blue) 45%, var(--pink) 110%); color: #fff; box-shadow: 0 30px 80px rgba(0,0,0,.5); }
  .card h2 { font-size: clamp(30px, 5.6vw, 64px); font-weight: 900; letter-spacing: -.04em; line-height: 1; }
  .card .who { font-size: clamp(15px, 2vw, 21px); font-weight: 700; opacity: .9; margin-top: .6em; }
  .card .grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .card .cell .n { font-size: clamp(20px, 2.9vw, 34px); }
  .card .cell { background: rgba(255,255,255,.14); }
  .card .foot { font-size: 13px; font-weight: 700; opacity: .75; margin-top: 18px; display: flex; justify-content: space-between; gap: 12px; flex-wrap: wrap; }

  .progress { position: fixed; z-index: 5; top: 12px; left: 12px; right: 12px; display: flex; gap: 4px; mix-blend-mode: difference; }
  .progress i { flex: 1; height: 4px; border-radius: 4px; background: #fff; opacity: .28; transition: opacity .3s; cursor: pointer; }
  .progress i.done { opacity: .95; }
  .hint { margin-top: clamp(28px, 6vh, 60px); font-size: 14px; font-weight: 700; opacity: .6; animation: bob 1.8s ease-in-out infinite; }
  @keyframes bob { 50% { transform: translateY(6px); } }
  @media (max-width: 560px) {
    .bar { grid-template-columns: minmax(70px, 34%) 1fr auto; gap: 8px; }
    .bar .val { min-width: 0; }
    html { scroll-snap-type: y proximity; }
    .vs, .two { grid-template-columns: 1fr; }
    .card .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .axis span:nth-child(odd) { visibility: hidden; }
  }
  @media (prefers-reduced-motion: reduce) {
    html { scroll-behavior: auto; }
    .in > *, .bar .fill, .clock i { transition: none !important; }
    .hint { animation: none; }
  }
</style>
</head>
<body>
<div class="progress" id="progress"></div>
<main id="deck"></main>
<script>
const D = /*__DATA__*/null;

const NB = '\u00a0', THIN = '\u202f';
const esc = s => String(s).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
const int = n => Math.round(n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, THIN);
const dec = (n, d = 1) => n.toFixed(n >= 100 ? 0 : d).replace('.', ',').replace(/,0$/, '');
const big = n => n >= 1e9 ? dec(n / 1e9) + NB + 'млрд' : n >= 1e6 ? dec(n / 1e6) + NB + 'млн' : n >= 1e4 ? dec(n / 1e3) + NB + 'тыс.' : int(n);
const usd = n => '$' + int(n);
const pct = (a, b) => b ? Math.round(a / b * 100) : 0;
const plural = (n, f) => { n = Math.abs(Math.round(n)) % 100; const k = n % 10; return n > 10 && n < 20 ? f[2] : k === 1 ? f[0] : k >= 2 && k <= 4 ? f[1] : f[2]; };
const cnt = (n, f) => int(n) + NB + plural(n, f);
const MONTHS = ['января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря'];
const day = s => { const [, m, d] = s.split('-').map(Number); return d + NB + MONTHS[m - 1]; };
const WD = ['пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс'];
const WDFULL = ['понедельник', 'вторник', 'среда', 'четверг', 'пятница', 'суббота', 'воскресенье'];

// <span data-n="123" data-f="big"> counts up when its slide appears
const num = (n, f = 'int') => `<span data-n="${n}" data-f="${f}">${FMT[f](n)}</span>`;
const FMT = {int, big, usd};

const bars = (rows, fmt, tag) => {
  const max = Math.max(...rows.map(r => r[1]), 1);
  return '<div class="bars">' + rows.map(r =>
    `<div class="bar"><div class="name">${esc(r[0])}${tag && tag(r) ? `<span class="tag">${tag(r)}</span>` : ''}</div>` +
    `<div class="track"><div class="fill" style="--w:${Math.max(1.5, r[1] / max * 100).toFixed(1)}%"></div></div>` +
    `<div class="val">${fmt(r)}</div></div>`).join('') + '</div>';
};
const chips = (rows, fmt) => '<div class="chips">' + rows.map(r => `<span class="chip">${esc(r[0])}<small>${fmt ? fmt(r) : '×' + int(r[1])}</small></span>`).join('') + '</div>';
const cell = (n, l, hot) => `<div class="cell${hot ? ' hot' : ''}"><div class="n">${n}</div><div class="l">${l}</div></div>`;

function archetype() {
  const prompts = D.prompts.count || 1, night = D.hours.slice(0, 5).reduce((a, b) => a + b, 0) / prompts;
  if (D.subagents >= 500) return ['Тимлид армии агентов', `Ты запустил ${cnt(D.subagents, ['сабагента', 'сабагентов', 'сабагентов'])}. Сам код уже давно никто не трогает руками.`];
  if (night > .25) return ['Ночной вайбкодер', `${Math.round(night * 100)}% промптов отправлено после полуночи.`];
  if (D.prompts.median_chars && D.prompts.median_chars < 50) return ['Мастер короткого промпта', `Типичный промпт: ${cnt(D.prompts.median_chars, ['символ', 'символа', 'символов'])}. Агент и так поймёт.`];
  if (D.git.commits_git + D.git.commits_arc > 500) return ['Коммит-машина', 'Агенты коммитят быстрее, чем ты успеваешь читать диффы.'];
  return ['Вайбкодер', 'Спокойно, уверенно, с агентами.'];
}

const slides = [];
const add = (theme, html, ok = true) => { if (ok) slides.push({theme, html}); };
const T = (bg, fg, ac, on) => `--bg:var(--${bg});--fg:var(--${fg});--ac:var(--${ac});--on:var(--${on || bg})`;

function build() {
  const tk = D.tokens, both = D.sources.claude && D.sources.codex;
  const hours = D.claude.agent_hours + D.codex.agent_hours;
  const commits = D.git.commits_git + D.git.commits_arc;
  const peak = D.hours.indexOf(Math.max(...D.hours));
  const [arch, archWhy] = archetype();

  add(T('ink', 'paper', 'lime'), `
    <div class="kicker">${day(D.period.from)} — ${day(D.period.to)} ${D.period.to.slice(0, 4)}</div>
    <h1 class="huge" style="line-height:1.02">Vibe<wbr>coding<br><span class="mark">Wrapped</span></h1>
    <p class="lead">${cnt(D.period.active_days, ['активный день', 'активных дня', 'активных дней'])} с ${[D.sources.claude && 'Claude Code', D.sources.codex && 'Codex'].filter(Boolean).join(' и ')}. Посчитано локально, из истории на твоём диске.</p>
    <div class="hint">листай ↓</div>`);

  const segs = [['Чтение кэша', tk.cache_read, 'var(--ink)'], ['Запись в кэш', tk.cache_write, 'var(--violet)'],
                ['Ответы и новый ввод', tk.output + tk.input, 'var(--pink)'], ['Codex, всё вместе', tk.codex, 'var(--blue)']].filter(s => s[1] > 0);
  add(T('lime', 'ink', 'ink', 'lime'), `
    <div class="kicker">Через твои сессии прошло</div>
    <div class="huge">${num(tk.total, 'big')}</div>
    <div class="unit">токенов</div>
    <div class="seg">${segs.map(s => `<i style="--f:${s[1]};background:${s[2]}"></i>`).join('')}</div>
    <div class="legend">${segs.map(s => `<span style="--c:${s[2]}">${s[0]} · ${big(s[1])}</span>`).join('')}</div>
    <p class="lead">${tk.cache_read ? `<b>${pct(tk.cache_read, tk.claude)}%</b> токенов Claude — это контекст, который агенты перечитывали из кэша. Сами модели написали <b>${big(tk.output)}</b>: примерно ${int(tk.output / 1.3e6)} «Войн и миров».` : ''}</p>
    ${tk.output_imputed ? `<p class="note">Около ${big(tk.output_imputed)} выходных токенов досчитаны по среднему: старые версии Claude Code не записывали их для сабагентов.</p>` : ''}`);

  const side = (name, share, rows, win) => `<div class="${win ? 'win' : ''}"><h3>${name}</h3><div class="pct">${share}%</div><dl>${rows.map(r => `<dt>${r[0]}</dt><dd>${r[1]}</dd>`).join('')}</dl></div>`;
  add(T('blue', 'paper', 'lime', 'ink'), `
    <div class="kicker">Кто сколько съел</div>
    <div class="vs">
      ${side('Claude Code', pct(tk.claude, tk.total), [['токены', big(tk.claude)], ['сессии', int(D.claude.sessions)], ['твои промпты', int(D.claude.prompts)], ['часы работы агентов', int(D.claude.agent_hours)]], tk.claude >= tk.codex)}
      ${side('Codex', 100 - pct(tk.claude, tk.total), [['токены', big(tk.codex)], ['треды', int(D.codex.threads)], ['твои промпты', int(D.codex.prompts)], ['часы работы агентов', int(D.codex.agent_hours)]], tk.codex > tk.claude)}
    </div>
    <p class="note">У Codex, кроме твоих тредов, ещё ${cnt(D.codex.subagents, ['сабагент', 'сабагента', 'сабагентов'])} и ${cnt(D.codex.guardians, ['авторевью', 'авторевью', 'авторевью'])} команд: их токены тоже в сумме.</p>`, both);

  const m0 = D.models[0];
  add(T('pink', 'ink', 'ink', 'pink'), `
    <div class="kicker">Модель года</div>
    <div class="big">${esc(m0[0])}</div>
    <p class="lead"><b>${pct(m0[1], tk.total)}%</b> всех токенов и ${cnt(m0[3], m0[4] === 'codex' ? ['тред', 'треда', 'тредов'] : ['ответ', 'ответа', 'ответов'])}.</p>
    ${bars(D.models.slice(0, 7), r => big(r[1]), r => both ? (r[4] === 'codex' ? 'Codex' : 'Claude') : '')}`);

  const p0 = D.projects[0];
  add(T('ink', 'paper', 'pink'), `
    <div class="kicker">Куда всё ушло</div>
    <div class="big"><span class="mark">${esc(p0[0])}</span></div>
    <p class="lead"><b>${pct(p0[1], tk.total)}%</b> токенов, ${cnt(p0[3], ['сессия', 'сессии', 'сессий'])}, ${cnt(p0[2], ['промпт', 'промпта', 'промптов'])}. Всего проектов: ${int(D.project_count)}.</p>
    ${bars(D.projects.slice(0, 7), r => big(r[1]))}`);

  const hmax = Math.max(...D.hours, 1), wmax = Math.max(...D.weekdays, 1);
  const night = D.hours.slice(0, 5).reduce((a, b) => a + b, 0);
  add(T('violet', 'paper', 'yellow', 'ink'), `
    <div class="kicker">Твой час</div>
    <div class="huge">${String(peak).padStart(2, '0')}:00</div>
    <p class="lead">В это время ты пишешь агентам чаще всего. ${night ? `А <b>${pct(night, D.prompts.count)}%</b> промптов ушло после полуночи.` : ''}</p>
    <div class="clock">${D.hours.map((h, i) => `<i class="${i === peak ? 'peak' : ''}" style="--h:${Math.max(2, h / hmax * 100).toFixed(1)}%;--i:${i}"></i>`).join('')}</div>
    <div class="axis">${D.hours.map((_, i) => `<span>${i % 3 === 0 ? i : ''}</span>`).join('')}</div>
    <div class="week">${D.weekdays.map((w, i) => `<div><i style="--o:${(.18 + .82 * w / wmax).toFixed(2)}"></i>${WD[i]}</div>`).join('')}</div>
    <p class="note">Любимый день недели: ${WDFULL[D.weekdays.indexOf(wmax)]}.</p>`, D.prompts.count > 0);

  // calendar: one column per week, Monday on top
  const days = D.days, from = new Date(D.period.from + 'T12:00'), to = new Date(D.period.to + 'T12:00');
  const start = new Date(from); start.setDate(start.getDate() - (start.getDay() + 6) % 7);
  const vals = Object.values(days).map(v => v[0] + v[1]), vmax = Math.log1p(Math.max(...vals, 1));
  let cal = '';
  for (const d = new Date(start); d <= to; d.setDate(d.getDate() + 1)) {
    const key = d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
    const v = days[key] ? days[key][0] + days[key][1] : 0;
    cal += d < from ? '<i style="visibility:hidden"></i>' : v ? `<i style="--o:${(.22 + .78 * Math.pow(Math.log1p(v) / vmax, 4)).toFixed(2)}" title="${day(key)}: ${big(v)}"></i>` : '<i class="none"></i>';
  }
  const alive = D.streak.to === D.period.to;
  add(T('orange', 'ink', 'ink', 'orange'), `
    <div class="kicker">Самая длинная серия</div>
    <div class="huge">${num(D.streak.days)}</div>
    <div class="unit">${plural(D.streak.days, ['день', 'дня', 'дней'])} подряд</div>
    <p class="lead">${D.streak.days ? `С ${day(D.streak.from)} по ${day(D.streak.to)} ты писал агентам каждый день.${alive ? ' И серия ещё не закончилась.' : ''}` : ''}</p>
    <div class="cal">${cal}</div>
    <p class="note">Самый тяжёлый день: <b>${day(D.busiest_day.date)}</b>, ${big(D.busiest_day.tokens)} токенов. Самый разговорчивый: <b>${day(D.chattiest_day.date)}</b>, ${cnt(D.chattiest_day.prompts, ['промпт', 'промпта', 'промптов'])}.</p>`);

  add(T('paper', 'ink', 'blue', 'paper'), `
    <div class="kicker">Агенты вызвали инструменты</div>
    <div class="huge">${num(D.tool_calls, 'big')}</div>
    <div class="unit">${plural(D.tool_calls, ['раз', 'раза', 'раз'])}</div>
    ${bars(D.tools.slice(0, 6), r => int(r[1]))}
    <div class="sub">Любимые команды в шелле</div>
    ${chips(D.bash.slice(0, 10), r => big(r[1]))}
    ${D.tool_errors ? `<p class="note">${cnt(D.tool_errors, ['вызов завершился', 'вызова завершились', 'вызовов завершились'])} ошибкой. Ничего, они переделали.</p>` : ''}`, D.tool_calls > 0);

  add(T('ink', 'paper', 'mint'), `
    <div class="kicker">Написано руками агентов</div>
    <div class="big"><span class="mark">+${num(D.lines.added)}</span> <span style="opacity:.6">−${num(D.lines.removed)}</span></div>
    <div class="unit">строк</div>
    <div class="grid">
      ${cell(num(commits), plural(commits, ['коммит', 'коммита', 'коммитов']) + (D.git.commits_arc ? `: ${int(D.git.commits_git)} git и ${int(D.git.commits_arc)} arc` : ''), true)}
      ${cell(num(D.git.pushes), plural(D.git.pushes, ['пуш', 'пуша', 'пушей']))}
      ${cell(num(D.git.prs_created), plural(D.git.prs_created, ['созданный PR', 'созданных PR', 'созданных PR']))}
    </div>
    <div class="sub">На чём писали</div>
    ${chips(D.exts.slice(0, 8).map(e => ['.' + e[0], e[1]]), r => big(r[1]))}
    <p class="note">Коммиты и пуши посчитаны по успешным командам агентов, строки по правкам файлов. То, что ты делал сам в терминале, сюда не попало.</p>`, D.lines.added + commits > 0);

  const P = D.prompts;
  add(T('yellow', 'ink', 'blue', 'paper'), `
    <div class="kicker">Ты написал</div>
    <div class="huge">${num(P.count)}</div>
    <div class="unit">${plural(P.count, ['промпт', 'промпта', 'промптов'])}</div>
    <p class="lead">Типичный промпт: <b>${cnt(P.median_chars, ['символ', 'символа', 'символов'])}</b>. Самый длинный: ${cnt(P.longest, ['символ', 'символа', 'символов'])}.</p>
    ${P.phrases.length ? '<div class="sub">Коронные фразы</div>' + chips(P.phrases.slice(0, 8).map(p => ['«' + p[0] + '»', p[1]])) : ''}
    <div class="grid">
      ${cell(num(P.interrupts), plural(P.interrupts, ['раз', 'раза', 'раз']) + ' ты прервал агента на полуслове')}
      ${P.swears ? cell(num(P.swears), plural(P.swears, ['мат', 'мата', 'матов']) + ` в ${cnt(P.swear_prompts, ['промпте', 'промптах', 'промптах'])}`, true) : ''}
      ${cell(num(P.thanks), plural(P.thanks, ['раз', 'раза', 'раз']) + ' сказал «спасибо»' + (P.thanks === 0 ? '. Ни разу.' : ''))}
      ${P.images ? cell(num(P.images), plural(P.images, ['картинка', 'картинки', 'картинок']) + ' в промптах') : ''}
    </div>`, P.count > 0);

  add(T('violet', 'paper', 'lime', 'ink'), `
    <div class="kicker">Агенты работали на тебя</div>
    <div class="huge">${num(hours)}</div>
    <div class="unit">${plural(hours, ['час', 'часа', 'часов'])}. Это ${dec(hours / 24)} суток</div>
    <div class="grid">
      ${cell(num(D.subagents), plural(D.subagents, ['сабагент запущен', 'сабагента запущено', 'сабагентов запущено']), true)}
      ${cell(num(D.claude.sub_messages, 'big'), 'ответов написали сабагенты Claude: ' + pct(D.claude.sub_messages, D.claude.messages) + '% всех')}
      ${D.api_errors ? cell(num(D.api_errors), plural(D.api_errors, ['ошибка', 'ошибки', 'ошибок']) + ' API пережито') : ''}
    </div>
    <div class="two">
      ${D.skills.length ? '<div><div class="sub">Скиллы</div>' + chips(D.skills.slice(0, 4)) + '</div>' : ''}
      ${D.mcp.length ? '<div><div class="sub">MCP-серверы</div>' + chips(D.mcp.filter(m => !m[0].startsWith('ccd_')).slice(0, 4), r => big(r[1])) + '</div>' : ''}
    </div>
    <p class="note">Часы суммируются по сессиям: когда параллельно работали пять агентов, час идёт за пять.</p>`, hours > 0);

  const R = D.records, recs = [];
  if (R.longest_session) recs.push(['Самая длинная сессия', dec(R.longest_session.hours) + NB + 'ч', `«${esc(R.longest_session.title)}» в ${esc(R.longest_session.project)}`]);
  if (R.biggest_session) recs.push(['Самая прожорливая сессия', big(R.biggest_session.tokens) + ' токенов', `«${esc(R.biggest_session.title)}»` + (R.priciest_session && R.priciest_session.title === R.biggest_session.title ? `, по ценам API это ${usd(R.priciest_session.usd)}` : '')]);
  recs.push(['Самый тяжёлый день', day(D.busiest_day.date), big(D.busiest_day.tokens) + ' токенов за сутки']);
  add(T('ink', 'paper', 'yellow'), `
    <div class="kicker">Рекорды</div>
    <div class="records">${recs.map(r => `<div class="rec"><div class="t">${r[0]}</div><div class="v">${r[1]}</div><div class="d">${r[2]}</div></div>`).join('')}</div>`);

  add(T('mint', 'ink', 'ink', 'mint'), `
    <div class="kicker">Если бы ты платил по ценам API</div>
    <div class="huge">${num(D.cost.usd, 'usd')}</div>
    <p class="lead">Это только Claude Code: примерно <b>${usd(D.cost.usd / D.period.active_days)}</b> за каждый активный день. Codex стоимость не записывает.</p>
    <p class="note">Оценка: токены из транскриптов, умноженные на тарифы, которые Claude Code сам записал в логах сессий. На подписке ты столько не платил.</p>`, D.cost.usd > 0);

  add(T('ink', 'paper', 'lime'), `
    <div class="card">
      <h2>${esc(arch)}</h2>
      <div class="who">${esc(archWhy)}</div>
      <div class="grid">
        ${cell(big(tk.total), 'токенов')}
        ${D.cost.usd ? cell(usd(D.cost.usd), 'по ценам API') : ''}
        ${cell(int(P.count), plural(P.count, ['промпт', 'промпта', 'промптов']))}
        ${cell(int(commits), plural(commits, ['коммит', 'коммита', 'коммитов']))}
        ${cell(int(D.streak.days), plural(D.streak.days, ['день', 'дня', 'дней']) + ' подряд')}
        ${cell(String(peak).padStart(2, '0') + ':00', 'любимый час')}
        ${cell(esc(m0[0]), 'модель года')}
        ${cell(esc(p0[0]), 'проект года')}
        ${hours ? cell(int(hours), plural(hours, ['час', 'часа', 'часов']) + ' работы агентов') : ''}
      </div>
      <div class="foot"><span>Vibecoding Wrapped</span><span>${day(D.period.from)} — ${day(D.period.to)} ${D.period.to.slice(0, 4)}</span></div>
    </div>`);
}

function mount() {
  const deck = document.getElementById('deck'), prog = document.getElementById('progress');
  if (!D) { deck.innerHTML = '<section class="slide on" style="--bg:var(--ink);--fg:var(--paper);--ac:var(--lime)"><div class="in"><p class="lead">Нет данных. Запусти <b>python3 wrapped.py</b>: он соберёт страницу заново.</p></div></section>'; return; }
  build();
  deck.innerHTML = slides.map(s => `<section class="slide" style="${s.theme}"><div class="in">${s.html}</div></section>`).join('');
  prog.innerHTML = slides.map(() => '<i></i>').join('');
  const els = [...deck.children], ticks = [...prog.children];
  const still = matchMedia('(prefers-reduced-motion: reduce)').matches;
  const countUp = el => {
    const end = +el.dataset.n, f = FMT[el.dataset.f];
    if (still || !end) return;
    const t0 = performance.now(), dur = 1300;
    const step = t => { const k = Math.min(1, (t - t0) / dur); el.textContent = f(end * (1 - Math.pow(1 - k, 4))); if (k < 1) requestAnimationFrame(step); };
    requestAnimationFrame(step);
  };
  let current = 0;
  // Plain scroll check instead of IntersectionObserver: nothing stays hidden if a callback is missed.
  const update = () => {
    const vh = innerHeight;
    let best = 0, bestVis = -1;
    els.forEach((el, i) => {
      const r = el.getBoundingClientRect(), vis = Math.min(r.bottom, vh) - Math.max(r.top, 0);
      if (vis > bestVis) { bestVis = vis; best = i; }
      if (vis > vh * .4 && !el.classList.contains('on')) { el.classList.add('on'); el.querySelectorAll('[data-n]').forEach(countUp); }
    });
    current = best;
    ticks.forEach((t, i) => t.classList.toggle('done', i <= current));
  };
  addEventListener('scroll', update, {passive: true});
  addEventListener('resize', update);
  update();
  const go = i => els[Math.max(0, Math.min(els.length - 1, i))].scrollIntoView();
  ticks.forEach((t, i) => t.addEventListener('click', () => go(i)));
  addEventListener('keydown', e => {
    if (['ArrowDown', 'ArrowRight', 'PageDown', ' '].includes(e.key)) { e.preventDefault(); go(current + 1); }
    else if (['ArrowUp', 'ArrowLeft', 'PageUp'].includes(e.key)) { e.preventDefault(); go(current - 1); }
  });
}
mount();
</script>
</body>
</html>
'''


if __name__ == '__main__':
    main()
