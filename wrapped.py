#!/usr/bin/env python3
"""Vibecoding Wrapped: local stats from Claude Code, Codex and Antigravity history.

Reads ~/.claude/projects (jsonl transcripts), ~/.codex (sqlite indexes, rollouts)
and ~/.gemini (Antigravity sqlite conversations), aggregates everything in memory, writes one self-contained HTML page into the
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
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.parse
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

# API prices, $ per million tokens: prefix -> (input, cached input, cache write, output).
PRICES = {
    'claude-opus-5': (5, .5, 6.25, 25), 'claude-opus-5-5': (4, .2, 5, 20),
    'claude-opus-4-8': (5, .5, 6.25, 25), 'claude-sonnet-5': (2, .2, 2.5, 10),
    'claude-sonnet-5-5': (2, .1, 2.5, 10), 'claude-haiku-5-5': (.1, .01, .125, .5),
    'claude-fable-5-2': (8, .2, 10, 40),
    'gpt-5.5': (5, .5, 0, 30), 'gpt-5.6-sol': (5, .5, 6.25, 30), 'gpt-5.6-terra': (2, .2, 2.5, 12),
    'gpt-6.1-sol': (2, .1, 2.5, 10), 'gpt-6.1-terra': (1, .05, 1.25, 5),
    'gpt-6.2-sol': (2, .1, 2.5, 10), 'gpt-6.2-astra': (8, .4, 10, 40),
    'gpt-6-astra': (10, 1, 12.5, 50), 'gpt-6-luna': (.1, .01, .125, .5),
    'gpt-5.3-codex': (1.75, .175, 0, 14),
    'gemini-4-neon': (3, .15, 0, 15), 'gemini-4-hydrogen': (1.5, .075, 0, 7.5),
    'gemini-4-carbon': (4, .2, 0, 20), 'gemini-4-argon': (4, .2, 0, 20),
    'gemini-3.8-flash': (.75, .075, 0, 3.75),
}
RE_MODEL_DATE = re.compile(r'-20\d{6}$')
RE_MODEL_TAIL = re.compile(r'-tiered.*$|-(?:trial|low|high)$')


def norm_model(m):
    m = re.sub(r'^\[[^\]]*\]\s*', '', m.lower())
    m = RE_MODEL_TAIL.sub('', RE_MODEL_DATE.sub('', m))
    return RE_MODEL_TAIL.sub('', m)


def price_of(model):
    m = norm_model(model)
    keys = [k for k in PRICES if m == k or m.startswith(k + '-')]
    return PRICES[max(keys, key=len)] if keys else None


def cost_usd(price, inp, cached, cw, out):
    """inp is the uncached input; price per million tokens."""
    return (inp * price[0] + cached * price[1] + cw * price[2] + out * price[3]) / 1e6


def claude_usd(tokens, records):
    """Raw model id -> [inp, out, cw, cr]. Models with cost-state records use their implied rate
    per weighted token (forked sessions inherit running totals, so records can't be summed);
    others fall back to PRICES, cache writes at 2x input (1h cache). -> (usd, unpriced tokens)."""
    num, den = collections.Counter(), collections.Counter()
    for r in records.values():
        for model, (i, o, cw, cr, usd) in r['models'].items():
            num[model] += usd
            den[model] += i + 5 * o + 2 * cw + 0.1 * cr
    usd = unpriced = 0
    for model, (inp, out, cw, cr) in tokens.items():
        p = price_of(model)
        if den[model] > 0:
            usd += (inp + 5 * out + 2 * cw + 0.1 * cr) * num[model] / den[model]
        elif p:
            usd += cost_usd(p[:2] + (2 * p[0],) + p[3:], inp, cr, cw, out)
        else:
            unpriced += inp + out + cw + cr
    return usd, unpriced


def parse_ts(s):
    try:
        return datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()
    except Exception:
        return None


def pb_decode(buf):
    """One protobuf level -> [(field, wiretype, value)], or None if it doesn't parse."""
    out, i, n = [], 0, len(buf)

    def varint(i):
        v = shift = 0
        while i < n:
            b = buf[i]; i += 1
            v |= (b & 0x7f) << shift
            if not b & 0x80:
                return v, i
            shift += 7
            if shift > 63:
                break
        return None, i

    while i < n:
        tag, i = varint(i)
        if tag is None:
            return None
        field, wt = tag >> 3, tag & 7
        if field == 0:
            return None
        if wt == 0:
            v, i = varint(i)
            if v is None:
                return None
        elif wt in (1, 5):
            w = 8 if wt == 1 else 4
            if i + w > n:
                return None
            v, i = int.from_bytes(buf[i:i + w], 'little'), i + w
        elif wt == 2:
            ln, i = varint(i)
            if ln is None or i + ln > n:
                return None
            v, i = bytes(buf[i:i + ln]), i + ln
        else:
            return None
        out.append((field, wt, v))
    return out


def pb_get(buf, *path):
    """First occurrence of each field along path, descending into bytes; None if absent/undecodable."""
    cur = buf
    for f in path:
        if not isinstance(cur, (bytes, bytearray)):
            return None
        msg = pb_decode(cur)
        if msg is None:
            return None
        cur = next((v for fn, _, v in msg if fn == f), None)
        if cur is None:
            return None
    return cur


def pb_all(buf, field):
    """All top-level values of a (repeated) field."""
    msg = pb_decode(buf) if isinstance(buf, (bytes, bytearray)) else None
    return [v for fn, _, v in msg if fn == field] if msg else []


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
    m = re.match(re.escape(HOME) + r'/(?:proj|projects|code|src|dev|work|IdeaProjects|Documents|Desktop|Downloads|Developer|Development|repos|git|workspace)/([^/]+)', p, re.I)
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
        self.days = collections.defaultdict(lambda: [0, 0, 0, 0])       # claude tok, codex tok, prompts, antigravity tok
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
        self.cost = collections.Counter()         # usd per source, estimated, unpriced_tokens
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
    tok_by_model = collections.defaultdict(lambda: [0, 0, 0, 0])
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
        t = tok_by_model[model]
        t[0] += inp; t[1] += out; t[2] += cw; t[3] += cr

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

    # Cost at API prices (see claude_usd).
    usd, unpriced = claude_usd(tok_by_model, cost)
    agg.cost['claude'] += usd
    agg.cost['unpriced_tokens'] += unpriced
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


try:
    from compression import zstd as _zstd
except ImportError:
    _zstd = None


def open_rollout(path):
    """Lines of a Codex rollout (.jsonl or .jsonl.zst); None if unreadable."""
    try:
        if path.endswith('.zst'):
            if _zstd:
                with open(path, 'rb') as f:
                    data = _zstd.decompress(f.read())
            elif shutil.which('zstd'):
                r = subprocess.run(['zstd', '-dc', path], capture_output=True, check=True)
                data = r.stdout
            else:
                return None
            return data.decode('utf-8', 'replace').splitlines()
        with open(path, encoding='utf-8', errors='replace') as f:
            return f.read().splitlines()
    except Exception:
        return None


def _records(lines):
    for ln in lines:
        try:
            o = json.loads(ln)
        except Exception:
            continue
        if isinstance(o, dict) and isinstance(o.get('payload'), dict):
            yield o, o['payload']


def rollout_usage(lines, default_model):
    """Own requests of a rollout: [(ts, model, input incl. cached, cached, output)].

    token_usage_record entries are per request and deduplicated by response_id.
    Otherwise increments of the cumulative token_count totals, so the base a
    forked session inherits is not counted again."""
    recs = list(_records(lines))
    fields = ('input_tokens', 'cached_input_tokens', 'output_tokens')
    use_records = any(o.get('type') == 'token_usage_record' for o, _ in recs)
    model, out, seen, prev = default_model, [], set(), None
    for o, p in recs:
        t = o.get('type')
        if t == 'turn_context':
            model = p.get('model') or model
            continue
        ts = parse_ts(o.get('timestamp') or '') or 0.0
        if use_records:
            u = p.get('usage')
            if t != 'token_usage_record' or not isinstance(u, dict):
                continue
            rid = p.get('response_id')
            if rid is not None:
                if rid in seen:
                    continue
                seen.add(rid)
            d = [u.get(k) or 0 for k in fields]
        elif t == 'event_msg' and p.get('type') == 'token_count' and p.get('info'):
            tot = p['info'].get('total_token_usage') or {}
            last = p['info'].get('last_token_usage') or {}
            cur = [tot.get(k) or 0 for k in fields]
            lst = [last.get(k) or 0 for k in fields]
            if prev is None:
                prev = [c - l for c, l in zip(cur, lst)]
            if cur[0] + cur[2] < prev[0] + prev[2]:   # total went down: counter reset
                d = lst
            else:
                d = [c - q for c, q in zip(cur, prev)]
            prev = cur
        else:
            continue
        if any(d):
            out.append((ts, model, d[0], d[1], d[2]))
    return out


def rollout_meta(lines):
    """{'id', 'cwd', 'ts'} from the session_meta record."""
    for o, p in _records(lines):
        if o.get('type') == 'session_meta':
            return {'id': p.get('id'), 'cwd': p.get('cwd') or '', 'ts': parse_ts(p.get('timestamp') or '')}
    return {'id': None, 'cwd': '', 'ts': None}


def find_rollouts(root):
    """thread id (last 36 chars of the file name) -> rollout path; .jsonl wins over .jsonl.zst."""
    found = {}
    for sub in ('sessions', 'archived_sessions'):
        for ext in ('.jsonl', '.jsonl.zst'):
            for path in glob.glob(os.path.join(root, sub, '**', '*' + ext), recursive=True):
                found.setdefault(os.path.basename(path)[:-len(ext)][-36:], path)
    return found


def _scan_rollout(path):
    """(thread id, meta, usage); meta and usage are None when the file could not be read."""
    name = os.path.basename(path)
    tid = name[:-4 if name.endswith('.zst') else None][:-6][-36:]
    lines = open_rollout(path)
    if lines is None:
        return tid, None, None
    return tid, rollout_meta(lines), rollout_usage(lines, '?')


def collect_codex(agg, root, jobs):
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
                if ts and not agg.ok(ts) or not ts and (agg.since is not None or agg.until is not None):
                    continue
                agg.c['agent_minutes_codex'] += (dur or 0) / 60000
                agg.c['interrupts'] += 1 if status == 'interrupted' else 0
        db.close()

    rates, tot_usd, tot_tok = {}, 0.0, 0     # model -> [usd, tokens] over priced rollout requests
    usage, skipped = {}, 0
    paths = find_rollouts(root)
    for tid, meta, use in pool_map(_scan_rollout, list(paths.values()), jobs):
        if use is None:
            skipped += 1 if paths.get(tid, '').endswith('.zst') else 0
            continue
        if tid not in threads:    # file without a database row: a subagent
            ts = (use[0][0] if use else 0) or meta['ts'] or 0
            threads[tid] = {'ts': ts, 'kind': 'sub', 'cwd': meta['cwd'], 'tokens': 0,
                            'model': '?', 'days': collections.Counter()}
        if use:
            usage[tid] = use
    agg.c['codex_archives_skipped'] += skipped

    for tid, use in usage.items():
        th, n, pr = threads[tid], 0, None
        for ts, model, inp, cached, out in use:
            ts = ts or th['ts']
            if not ts:
                continue
            model = th['model'] if model == '?' else model
            price = price_of(model)
            if price:    # rates cover every readable request, whatever the period
                usd = cost_usd(price, inp - cached, cached, 0, out)
                r = rates.setdefault(model, [0.0, 0])
                r[0] += usd; r[1] += inp + out
                tot_usd += usd; tot_tok += inp + out
            if not agg.ok(ts):
                continue
            if pr is None:
                pr = agg.projects[project_name(th['cwd'])]
            agg.days[day_of(ts)[0]][1] += inp + out
            agg.tok['codex'] += inp + out
            mm = agg.models[model]
            mm[0] += inp + out; mm[1] += out; mm[2] += 1; mm[3] = 'codex'
            pr[0] += inp + out
            n += 1
            if price:
                agg.cost['codex'] += usd
            else:
                agg.cost['unpriced_tokens'] += inp + out
        if n:
            agg.c['codex_measured'] += 1
            agg.c['threads_codex_' + th['kind']] += 1
            if th['kind'] == 'user':
                pr[2].add(tid)

    for tid, th in threads.items():
        if tid in usage:
            continue
        if th['kind'] == 'sub':
            if th['ts'] and agg.ok(th['ts']):
                agg.c['codex_subagents_unmeasured'] += 1
                agg.c['threads_codex_sub'] += 1
            continue
        # No rollout: tokens are stored per thread; spread them over the days the thread was active.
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
        agg.c['codex_estimated'] += 1
        agg.c['threads_codex_' + th['kind']] += 1
        agg.tok['codex'] += counted
        mm = agg.models[th['model']]
        mm[0] += counted; mm[2] += 1; mm[3] = 'codex'
        pr = agg.projects[project_name(th['cwd'])]
        pr[0] += counted
        if th['kind'] == 'user':
            pr[2].add(tid)
        r = rates.get(th['model']) or ([tot_usd, tot_tok] if tot_tok else None)
        if price_of(th['model']) and r and r[1]:
            usd = counted * r[0] / r[1]
            agg.cost['codex'] += usd
            agg.cost['estimated'] += usd
        else:
            agg.cost['unpriced_tokens'] += counted
    return True


def _pb_time(buf):
    """{1: seconds, 2: nanos} message -> float seconds, or None."""
    sec = pb_get(buf, 1)
    if not isinstance(sec, int):
        return None
    nanos = pb_get(buf, 2)
    return sec + (nanos / 1e9 if isinstance(nanos, int) else 0)


def _pb_usage(u):
    """usage message -> (1, 2, 3, 5, 9, 10) integers (0 when absent)."""
    m = pb_decode(u) if isinstance(u, (bytes, bytearray)) else None
    d = {f: v for f, _, v in m or () if isinstance(v, int)}
    return tuple(d.get(f, 0) for f in (1, 2, 3, 5, 9, 10))


def _pb_text(b):
    return b.decode('utf-8', 'replace') if isinstance(b, (bytes, bytearray)) else ''


def scan_antigravity_db(path):
    """One conversation database -> {'cid', 'cwd', 'created', 'gens', 'steps'}, or None if unreadable."""
    cid = os.path.basename(path)[:-3]
    try:
        db = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
        try:
            gen_rows = db.execute('select data from gen_metadata order by idx').fetchall()
            step_rows = db.execute('select step_type, metadata, step_payload from steps order by idx').fetchall()
            try:
                blob = db.execute('select data from trajectory_metadata_blob limit 1').fetchone()
            except sqlite3.Error:
                blob = None
        finally:
            db.close()
    except sqlite3.Error:
        return None
    cwd = _pb_text(pb_get(blob[0], 1, 1)) if blob else ''
    if cwd.startswith('file://'):
        cwd = urllib.parse.unquote(cwd[7:])
    created = (blob and _pb_time(pb_get(blob[0], 2))) or 0

    steps, step_time = [], {}
    for typ, meta, pay in step_rows:
        ts = _pb_time(pb_get(meta, 1)) or 0
        sid = _pb_text(pb_get(meta, 35)) or None
        text, calls = None, []
        if typ == 14:
            body = pb_get(pay, 19)
            parts = [_pb_text(pb_get(pay, 19, 2))]
            parts += [_pb_text(pb_get(it, 1)) for it in pb_all(body, 3)]
            text = RE_REMINDER.sub('', '\n'.join(p for p in parts if p)).strip()
        elif typ == 15:
            step_time.setdefault(_pb_usage(pb_get(meta, 9)), ts)
            for it in pb_all(pb_get(pay, 20), 7):
                calls.append((_pb_text(pb_get(it, 2)), _pb_text(pb_get(it, 3))))
        steps.append((sid, ts, typ, text, calls))

    gens, prev = [], created
    for (data,) in gen_rows:
        use = _pb_usage(pb_get(data, 1, 4))
        rid = None
        for kv in pb_all(pb_get(data, 1), 20):
            if _pb_text(pb_get(kv, 1)) == 'request_id':
                rid = _pb_text(pb_get(kv, 2)) or None
        ts = step_time.get(use) or prev
        prev = ts
        gens.append((rid, ts, _pb_text(pb_get(data, 1, 19)) or '?', use[1], use[3], use[2], use[4]))
    return {'cid': cid, 'cwd': cwd, 'created': created, 'gens': gens, 'steps': steps}


def collect_antigravity(agg, root):
    paths = sorted(glob.glob(os.path.join(root, 'antigravity*', 'conversations', '*.db')))
    if not paths:
        return False
    best = {}
    # Serial on purpose: on macOS Python 3.9 a forked child that opens sqlite after the parent did crashes and hangs the pool.
    for conv in map(scan_antigravity_db, paths):
        if conv and (conv['cid'] not in best or len(conv['gens']) > len(best[conv['cid']]['gens'])):
            best[conv['cid']] = conv
    seen_req, seen_step = set(), set()
    for conv in sorted(best.values(), key=lambda c: (c['created'], c['cid'])):
        cid, pr = conv['cid'], None
        mins, active = set(), False
        for rid, ts, model, inp, cached, out, think in conv['gens']:
            if rid is not None:
                if rid in seen_req:
                    continue
                seen_req.add(rid)
            ts = ts or conv['created']
            if not ts or not agg.ok(ts):
                continue
            model, n = norm_model(model), inp + cached + out
            if pr is None:
                pr = agg.projects[project_name(conv['cwd'])]
            agg.days[day_of(ts)[0]][3] += n
            agg.tok['antigravity'] += n
            agg.tok['thinking'] += think
            mm = agg.models[model]
            mm[0] += n; mm[1] += out; mm[2] += 1; mm[3] = 'antigravity'
            pr[0] += n
            price = price_of(model)
            if price:
                agg.cost['antigravity'] += cost_usd(price, inp, cached, 0, out)
            else:
                agg.cost['unpriced_tokens'] += n
            mins.add(int(ts // 60)); active = True
        for sid, ts, typ, text, calls in conv['steps']:
            if sid is not None:
                if sid in seen_step:
                    continue
                seen_step.add(sid)
            ts = ts or conv['created']
            if not ts or not agg.ok(ts):
                continue
            mins.add(int(ts // 60))
            if typ == 14 and text:
                short = text.lower().strip(' .!?') if len(text) <= 32 else None
                agg.prompt(ts, len(text), prompt_flags(text), 0, conv['cwd'], short, 'antigravity')
                active = True
            for name, args in calls:
                agg.tools[name + ' (Antigravity)'] += 1
                agg.c['tool_calls'] += 1
                if name == 'run_command':
                    try:
                        cmd = json.loads(args).get('CommandLine')
                    except (ValueError, AttributeError):
                        cmd = None
                    if isinstance(cmd, str):
                        agg.shell(cmd, True)
        if active:
            agg.c['sessions_antigravity'] += 1
            agg.projects[project_name(conv['cwd'])][2].add(cid)
        agg.c['agent_minutes_antigravity'] += active_minutes(mins) if mins else 0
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
    records, has_claude, has_codex, has_ag = {}, False, False, False
    if not args.no_claude and os.path.isdir(args.claude_dir):
        records = collect_claude(agg, args.claude_dir, args.jobs)
        has_claude = agg.tok['claude'] > 0
    if not args.no_codex and os.path.isdir(args.codex_dir):
        print('  Codex: читаю sqlite', file=sys.stderr)
        has_codex = collect_codex(agg, args.codex_dir, args.jobs) and agg.tok['codex'] > 0
    if not args.no_antigravity and os.path.isdir(args.antigravity_dir):
        print('  Antigravity: читаю sqlite', file=sys.stderr)
        has_ag = collect_antigravity(agg, args.antigravity_dir) and agg.tok['antigravity'] > 0

    days = {d: v for d, v in sorted(agg.days.items()) if any(v)}
    if not days:
        sys.exit('Данных не нашлось: проверь --claude-dir / --codex-dir / --antigravity-dir и период.')
    busiest = max(days, key=lambda d: days[d][0] + days[d][1] + days[d][3])
    chatty = max(days, key=lambda d: days[d][2])
    top = lambda counter, n: [[k, v] for k, v in counter.most_common(n)]
    c = agg.c
    return {
        'generated': datetime.now().isoformat(timespec='minutes'),
        'period': {'from': min(days), 'to': max(days), 'active_days': len(days)},
        'sources': {'claude': has_claude, 'codex': has_codex, 'antigravity': has_ag},
        'tokens': {'total': agg.tok['claude'] + agg.tok['codex'] + agg.tok['antigravity'], 'claude': agg.tok['claude'],
                   'codex': agg.tok['codex'], 'antigravity': agg.tok['antigravity'], 'input': agg.tok['input'], 'output': agg.tok['output'],
                   'cache_write': agg.tok['cache_write'], 'cache_read': agg.tok['cache_read'],
                   'thinking': agg.tok['thinking'], 'output_imputed': agg.tok['output_imputed']},
        'claude': {'sessions': c['sessions_claude'], 'messages': c['messages_claude'],
                   'sub_messages': c['sub_messages'], 'prompts': c['prompts_claude'],
                   'agent_hours': round(c['agent_minutes_claude'] / 60, 1)},
        'codex': {'threads': c['threads_codex_user'], 'subagents': c['threads_codex_sub'],
                  'guardians': c['threads_codex_guardian'], 'prompts': c['prompts_codex'],
                  'agent_hours': round(c['agent_minutes_codex'] / 60, 1),
                  'measured_threads': c['codex_measured'], 'estimated_threads': c['codex_estimated'],
                  'subagents_unmeasured': c['codex_subagents_unmeasured'],
                  'archives_skipped': c['codex_archives_skipped']},
        'antigravity': {'sessions': c['sessions_antigravity'], 'prompts': c['prompts_antigravity'],
                        'agent_hours': round(c['agent_minutes_antigravity'] / 60, 1)},
        'cost': {'usd': round(sum(agg.cost[k] for k in ('claude', 'codex', 'antigravity')), 2),
                 'by_source': {k: round(agg.cost[k], 2) for k in ('claude', 'codex', 'antigravity')},
                 'estimated_usd': round(agg.cost['estimated'], 2),
                 'unpriced_tokens': agg.cost['unpriced_tokens']},
        'models': sorted(([k, v[0], v[1], v[2], v[3]] for k, v in agg.models.items()), key=lambda x: -x[1])[:8],
        'projects': sorted(([k, v[0], v[1], len(v[2])] for k, v in agg.projects.items()), key=lambda x: -x[1])[:8],
        'project_count': len(agg.projects),
        'model_count': len(agg.models),
        'exts_total': sum(agg.exts.values()),
        'days': {d: v for d, v in days.items()},
        'hours': agg.hours, 'weekdays': agg.weekdays,
        'streak': streak(d for d, v in days.items() if v[2]),
        'busiest_day': {'date': busiest, 'tokens': days[busiest][0] + days[busiest][1] + days[busiest][3]},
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
    ap = argparse.ArgumentParser(prog='wrapped.py', description='Vibecoding Wrapped: статистика из локальной истории Claude Code, Codex и Antigravity')
    ap.add_argument('--claude-dir', default=os.path.join(HOME, '.claude', 'projects'))
    ap.add_argument('--codex-dir', default=os.path.join(HOME, '.codex'))
    ap.add_argument('--antigravity-dir', default=os.path.join(HOME, '.gemini'))
    ap.add_argument('--since', help='с какой даты считать, YYYY-MM-DD')
    ap.add_argument('--until', help='по какую дату включительно, YYYY-MM-DD')
    ap.add_argument('--no-claude', action='store_true')
    ap.add_argument('--no-codex', action='store_true')
    ap.add_argument('--no-antigravity', action='store_true')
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
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Vibecoding Wrapped</title>
<style>
  :root {
    --ink: #0b0b0f; --paper: #f4f1ea; --lime: #c6ff3d; --pink: #ff4fa3; --blue: #2b3bff;
    --orange: #ff6b2c; --yellow: #ffd23d; --violet: #7a3cff; --mint: #19d38a;
  }
  * { box-sizing: border-box; margin: 0; }
  html, body { height: 100%; overflow: hidden; background: #050507; }
  body {
    display: grid; place-items: center;
    font-family: "SF Pro Display", -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, sans-serif;
    -webkit-font-smoothing: antialiased; font-feature-settings: "tnum";
  }
  .backdrop { position: fixed; inset: -20%; background: var(--bg, #0b0b0f); filter: blur(90px); opacity: .32; transition: background 1s; }

  /* The stage is a 9:16 story or the whole window. Every length inside is a multiple of --u, so a slide scales as one piece. */
  .stage {
    position: relative; width: min(100vw, calc(100svh * 9 / 16)); height: 100svh; container-type: size;
    overflow: hidden; background: var(--ink); color: var(--fg, var(--paper)); --u: 1cqw;
    user-select: none; -webkit-user-select: none; touch-action: manipulation; cursor: pointer;
  }
  @media (min-width: 700px) {
    .stage { height: min(calc(100svh - 32px), 980px); width: calc(min(calc(100svh - 32px), 980px) * 9 / 16); border-radius: 28px; box-shadow: 0 40px 120px rgba(0,0,0,.6); }
  }

  .stage.wide { width: 100vw; height: 100svh; border-radius: 0; box-shadow: none; --u: min(.505cqw, .9cqh); }
  .slide {
    position: absolute; inset: 0; display: none; flex-direction: column; justify-content: center;
    padding: calc(15 * var(--u)) calc(8 * var(--u)) calc(13 * var(--u)); background: var(--bg); color: var(--fg); overflow: hidden;
  }
  .slide.active, .slide.leaving { display: flex; }
  .slide.active { z-index: 2; animation: .75s cubic-bezier(.2,.8,.2,1) both; }
  .slide.leaving { z-index: 1; }
  .slide.e-up.active { animation-name: e-up; }
  .slide.e-left.active { animation-name: e-left; }
  .slide.e-circle.active { animation-name: e-circle; }
  .slide.e-zoom.active { animation-name: e-zoom; }
  .slide.e-back.active { animation-name: e-back; }
  @keyframes e-up { from { transform: translateY(100%); } }
  @keyframes e-left { from { transform: translateX(100%); } }
  @keyframes e-back { from { transform: translateX(-100%); } }
  @keyframes e-circle { from { clip-path: circle(0% at 82% 88%); } to { clip-path: circle(160% at 82% 88%); } }
  @keyframes e-zoom { from { transform: scale(1.3); opacity: 0; } }
  .in { position: relative; z-index: 1; }
  .slide.mid .in { text-align: center; }

  .hd, .bd { display: contents; }
  .wide .slide { padding: calc(11 * var(--u)) calc(12 * var(--u)) calc(10 * var(--u)); }
  .wide .in { width: 100%; margin: 0 auto; }
  .wide .in.cols { display: grid; grid-template-columns: repeat(2, minmax(0, calc(84 * var(--u)))); gap: 0 calc(14 * var(--u)); justify-content: center; align-items: center; }
  .wide .hd, .wide .bd { display: block; min-width: 0; }
  .wide .bd > :first-child { margin-top: 0; }
  .wide .in.solo { max-width: calc(124 * var(--u)); }
  .wide .tease { font-size: calc(12 * var(--u)); }
  .wide .recs { grid-template-columns: 1fr 1fr; gap: calc(8 * var(--u)) calc(10 * var(--u)); }
  .wide .bd .sub { margin-top: calc(4 * var(--u)); }
  .wide .fin .in.cols { grid-template-columns: minmax(0, calc(122 * var(--u))) minmax(0, calc(42 * var(--u))); gap: 0 calc(8 * var(--u)); }
  .wide .fin .card .stats { grid-template-columns: repeat(4, minmax(0, 1fr)); }
  .wide .fin .card .stat .n { font-size: calc(4.6 * var(--u)); }
  .wide .fin .card .sky { height: calc(9 * var(--u)); }
  .wide .fin .card .foot { font-size: calc(2.9 * var(--u)); }
  .wide .fin .btns { flex-direction: column; }
  .wide .slide.bleed { flex-direction: row; padding: 0; }
  .wide .half, .wide .tease + .half, .wide .half:last-child { padding: 0 calc(12 * var(--u)); }

  /* entrance animations for pieces of a slide; --d is the delay */
  .a { animation: .7s cubic-bezier(.2,.8,.2,1) both; animation-delay: var(--d, 0s); }
  .rise { animation-name: rise; }
  .pop { animation-name: pop; animation-timing-function: cubic-bezier(.3,1.7,.5,1); }
  .slam { animation-name: slam; animation-duration: .55s; }
  .wipe { animation-name: wipe; animation-duration: .9s; }
  @keyframes rise { from { opacity: 0; transform: translateY(calc(7 * var(--u))); } }
  @keyframes pop { from { opacity: 0; transform: scale(.4); } }
  @keyframes slam { from { opacity: 0; transform: scale(2.6); filter: blur(calc(2 * var(--u))); } 60% { opacity: 1; } }
  @keyframes wipe { from { clip-path: inset(0 100% 0 0); } to { clip-path: inset(0 0 0 0); } }
  .tease {
    position: absolute; inset: 0; z-index: 3; display: grid; place-items: center; padding: calc(10 * var(--u)); text-align: center;
    font-size: calc(9.4 * var(--u)); font-weight: 900; letter-spacing: -.035em; line-height: 1.06; pointer-events: none;
    animation: tease 2.1s cubic-bezier(.2,.8,.2,1) both;
  }
  @keyframes tease { 0% { opacity: 0; transform: scale(.8); } 16% { opacity: 1; transform: none; } 78% { opacity: 1; transform: none; } 100% { opacity: 0; transform: scale(1.12) translateY(calc(-8 * var(--u))); } }
  .paused *, .paused *::before, .paused *::after { animation-play-state: paused !important; }

  /* typography */
  .kicker { font-size: calc(4.2 * var(--u)); font-weight: 800; text-transform: uppercase; letter-spacing: .04em; opacity: .8; }
  .num { font-size: calc(var(--fs) * calc(1 * var(--u))); font-weight: 900; letter-spacing: -.055em; line-height: .92; margin: calc(2 * var(--u)) 0 calc(1 * var(--u)); white-space: nowrap; }
  .unit { font-size: calc(7.6 * var(--u)); font-weight: 900; letter-spacing: -.03em; line-height: 1.02; }
  .name { font-size: calc(var(--fs) * calc(1 * var(--u))); font-weight: 900; letter-spacing: -.045em; line-height: .98; margin: calc(2 * var(--u)) 0; overflow-wrap: anywhere; }
  .title { font-size: calc(21 * var(--u)); font-weight: 900; letter-spacing: -.055em; line-height: .96; margin: calc(3 * var(--u)) 0 0 calc(-.6 * var(--u)); }
  .title span { display: inline-block; }
  .lead { font-size: calc(5.4 * var(--u)); font-weight: 700; line-height: 1.24; margin-top: calc(5 * var(--u)); }
  .lead b { font-weight: 900; }
  .note { font-size: calc(3.5 * var(--u)); font-weight: 600; line-height: 1.4; opacity: .72; margin-top: calc(4 * var(--u)); }
  .hl { background: var(--ac); color: var(--on); padding: 0 calc(1.6 * var(--u)); border-radius: calc(2 * var(--u)); display: inline-block; }
  .sub { font-size: calc(3.4 * var(--u)); font-weight: 800; text-transform: uppercase; letter-spacing: .06em; opacity: .7; margin-top: calc(5.5 * var(--u)); }

  /* ranked list, revealed from the bottom up */
  .rows { display: grid; gap: calc(2.2 * var(--u)); margin-top: calc(6 * var(--u)); }
  .row { position: relative; overflow: hidden; display: grid; grid-template-columns: calc(6 * var(--u)) 1fr auto; align-items: center; gap: calc(3 * var(--u));
         font-size: calc(4.6 * var(--u)); font-weight: 800; padding: calc(2.8 * var(--u)) calc(3.6 * var(--u)); border-radius: calc(4 * var(--u)); background: color-mix(in srgb, var(--fg) 10%, transparent); }
  .row > * { position: relative; }
  .row .rk { opacity: .55; font-size: calc(3.8 * var(--u)); }
  .row .nm { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .row .nm small { font-size: .62em; font-weight: 800; padding: .1em .55em; border-radius: 99px; border: calc(.4 * var(--u)) solid currentColor; margin-left: .6em; opacity: .7; vertical-align: .15em; }
  .row .vl { opacity: .85; }
  .row .bar { position: absolute; inset: 0; width: var(--w); background: color-mix(in srgb, var(--fg) 16%, transparent); transform-origin: left;
              animation: growx 1s cubic-bezier(.2,.8,.2,1) both; animation-delay: calc(var(--d) + .25s); }
  .row.top { background: var(--ac); color: var(--on); }
  .row.top .bar { background: color-mix(in srgb, var(--on) 18%, transparent); }
  @keyframes growx { from { transform: scaleX(0); } }

  .chips { display: flex; flex-wrap: wrap; gap: calc(2 * var(--u)); margin-top: calc(3 * var(--u)); }
  .mid .chips { justify-content: center; }
  .chip { font-size: calc(4 * var(--u)); font-weight: 800; padding: calc(1.3 * var(--u)) calc(3.2 * var(--u)); border-radius: 99px; border: calc(.5 * var(--u)) solid currentColor; white-space: nowrap; max-width: 100%; overflow: hidden; text-overflow: ellipsis; }
  .chip small { font-weight: 700; opacity: .65; margin-left: calc(1.2 * var(--u)); font-size: .82em; }
  .chip.hot { background: var(--fg); color: var(--bg); border-color: var(--fg); }

  .stats { display: grid; grid-template-columns: 1fr 1fr; gap: calc(2.6 * var(--u)); margin-top: calc(5 * var(--u)); }
  .stat { border-radius: calc(5 * var(--u)); padding: calc(4 * var(--u)); background: color-mix(in srgb, var(--fg) 10%, transparent); }
  .stat .n { font-size: calc(9 * var(--u)); font-weight: 900; letter-spacing: -.035em; line-height: 1; white-space: nowrap; }
  .stat .l { font-size: calc(3.5 * var(--u)); font-weight: 700; opacity: .82; margin-top: calc(1.6 * var(--u)); line-height: 1.25; }
  .stat.hot { background: var(--ac); color: var(--on); }
  .stat.wide { grid-column: 1 / -1; }

  .seg { display: flex; height: calc(7 * var(--u)); border-radius: calc(2.4 * var(--u)); overflow: hidden; gap: calc(.6 * var(--u)); margin-top: calc(5 * var(--u)); }
  .seg i { display: block; flex: var(--f) 1 0; min-width: calc(1.2 * var(--u)); }
  .legend { display: flex; flex-wrap: wrap; gap: calc(1 * var(--u)) calc(4 * var(--u)); margin-top: calc(2.4 * var(--u)); font-size: calc(3.3 * var(--u)); font-weight: 700; }
  .legend span::before { content: ""; display: inline-block; width: .8em; height: .8em; border-radius: 25%; background: var(--c); margin-right: .45em; vertical-align: -.05em; }

  .cal { display: grid; grid-auto-flow: column; grid-template-rows: repeat(7, auto); gap: var(--g); margin-top: calc(6 * var(--u)); justify-content: start; }
  .cal i { display: block; width: var(--c); height: var(--c); border-radius: 24%; background: var(--fg); opacity: var(--o);
           animation: calpop .45s cubic-bezier(.3,1.6,.5,1) both; animation-delay: calc(var(--d0) + var(--i) * 7ms); }
  .cal i.none { opacity: .08; }
  @keyframes calpop { from { transform: scale(0); } }

  .dial { position: relative; width: calc(74 * var(--u)); height: calc(74 * var(--u)); margin: calc(7 * var(--u)) auto 0; }
  .dial i { position: absolute; left: 50%; bottom: 50%; width: calc(3.6 * var(--u)); margin-left: calc(-1.8 * var(--u)); border-radius: calc(2 * var(--u));
            height: calc(calc(2.5 * var(--u)) + var(--h) * calc(19 * var(--u))); background: color-mix(in srgb, var(--fg) 34%, transparent);
            transform-origin: bottom center; transform: rotate(calc(var(--i) * 15deg)) translateY(calc(-15 * var(--u)));
            animation: dialgrow .8s cubic-bezier(.2,.8,.2,1) both; animation-delay: calc(var(--d0) + var(--i) * 35ms); }
  .dial i.peak { background: var(--ac); }
  @keyframes dialgrow { from { height: 0; } }
  .dial .c { position: absolute; inset: 0; display: grid; place-items: center; font-size: calc(8 * var(--u)); font-weight: 900; letter-spacing: -.04em; }
  .dial u { position: absolute; font-size: calc(3.2 * var(--u)); font-weight: 800; opacity: .6; text-decoration: none; animation: appear .5s var(--d0, 0s) both; }
  @keyframes appear { from { opacity: 0; } }
  .dial u:nth-of-type(1) { top: calc(-4.5 * var(--u)); left: 50%; transform: translateX(-50%); }
  .dial u:nth-of-type(2) { right: calc(-4.5 * var(--u)); top: 50%; transform: translateY(-50%); }
  .dial u:nth-of-type(3) { bottom: calc(-4.5 * var(--u)); left: 50%; transform: translateX(-50%); }
  .dial u:nth-of-type(4) { left: calc(-5.5 * var(--u)); top: 50%; transform: translateY(-50%); }

  /* two sources fighting for the screen */
  .slide.bleed { padding: 0; justify-content: stretch; }
  .half { flex: 1 1 0; min-height: 0; padding: calc(3 * var(--u)) calc(8 * var(--u)); display: flex; flex-direction: column; justify-content: center; overflow: hidden;
          animation: halfgrow 1.5s cubic-bezier(.3,.9,.2,1) both; animation-delay: 2.6s; }
  .tease + .half { padding-top: calc(14 * var(--u)); } /* clear the progress bar and layout switch */
  .half:last-child { padding-bottom: calc(12 * var(--u)); } /* clear the repo badge */
  .stage:not(.wide) .half { min-height: min-content; } /* stacked: a small share still keeps room for its text */
  .half.win { background: var(--ac); color: var(--on); }
  @keyframes halfgrow { from { flex-grow: 1; } to { flex-grow: var(--grow); } }
  .half .pc { font-size: calc(22 * var(--u)); font-weight: 900; letter-spacing: -.06em; line-height: .9; }
  .half .who { font-size: calc(6 * var(--u)); font-weight: 900; letter-spacing: -.02em; }
  .half .more { font-size: calc(3.6 * var(--u)); font-weight: 700; opacity: .8; margin-top: calc(1.6 * var(--u)); line-height: 1.35; }

  .duo { display: flex; align-items: flex-end; justify-content: center; gap: calc(5 * var(--u)); margin-top: calc(7 * var(--u)); min-height: calc(46 * var(--u)); }
  .orb { text-align: center; font-size: calc(3.8 * var(--u)); font-weight: 800; }
  .orb i { display: grid; place-items: center; width: var(--s); height: var(--s); border-radius: 50%; margin: 0 auto calc(2.4 * var(--u));
           font-style: normal; font-size: calc(var(--s) * .34); font-weight: 900; letter-spacing: -.04em; background: var(--fg); color: var(--bg); }
  .orb.hot i { background: var(--ac); color: var(--on); }

  .pm { font-size: calc(var(--fs) * calc(1 * var(--u))); font-weight: 900; letter-spacing: -.05em; line-height: .95; white-space: nowrap; }
  .pm.minus { opacity: .55; }
  .recs { display: grid; gap: calc(6 * var(--u)); margin-top: calc(7 * var(--u)); }
  .rec { border-left: calc(1.4 * var(--u)) solid var(--ac); padding-left: calc(4 * var(--u)); }
  .rec .t { font-size: calc(3.4 * var(--u)); font-weight: 800; text-transform: uppercase; letter-spacing: .06em; opacity: .7; }
  .rec .v { font-size: calc(11 * var(--u)); font-weight: 900; letter-spacing: -.04em; line-height: 1.02; margin: calc(1 * var(--u)) 0; }
  .rec .d { font-size: calc(4 * var(--u)); font-weight: 700; opacity: .85; line-height: 1.25; overflow-wrap: break-word; }

  /* the card to keep: one flat colour, ink type, rules instead of tiles */
  .card { padding: calc(5 * var(--u)) calc(6 * var(--u)); border-radius: calc(4 * var(--u)); background: var(--cb, var(--lime)); color: var(--ink); }
  .card .top { display: flex; justify-content: space-between; gap: calc(2 * var(--u)); font-size: calc(3.2 * var(--u)); font-weight: 800; text-transform: uppercase; letter-spacing: .06em;
               padding-bottom: calc(2.2 * var(--u)); border-bottom: calc(.7 * var(--u)) solid currentColor; }
  .card h2 { font-size: calc(9.4 * var(--u)); font-weight: 900; letter-spacing: -.045em; line-height: .96; margin-top: calc(3.5 * var(--u)); }
  .card .tags { display: flex; flex-wrap: wrap; gap: calc(1.2 * var(--u)); margin-top: calc(3 * var(--u)); }
  .card .tags span { font-size: calc(2.9 * var(--u)); font-weight: 800; padding: calc(.8 * var(--u)) calc(2.2 * var(--u)); border-radius: 99px; background: var(--ink); color: var(--cb, var(--lime)); white-space: nowrap; }
  .card .stats { gap: 0 calc(4 * var(--u)); margin-top: calc(3.5 * var(--u)); }
  .card .stat { background: none; border-radius: 0; padding: calc(1.8 * var(--u)) 0 calc(1.9 * var(--u)); border-top: calc(.35 * var(--u)) solid currentColor; }
  .card .stat .n { font-size: calc(6.2 * var(--u)); white-space: normal; overflow-wrap: break-word; }
  .card .stat .l { font-size: calc(3 * var(--u)); margin-top: calc(.4 * var(--u)); opacity: .75; }
  .card .sky { display: block; width: 100%; height: calc(10 * var(--u)); box-sizing: border-box; padding-top: calc(2 * var(--u)); fill: currentColor;
               border-top: calc(.35 * var(--u)) solid currentColor; border-bottom: calc(.7 * var(--u)) solid currentColor; }
  .card .foot { font-size: calc(2.5 * var(--u)); font-weight: 800; text-transform: uppercase; letter-spacing: .03em; margin-top: calc(2.2 * var(--u)); display: flex; flex-wrap: wrap; justify-content: space-between; gap: calc(.6 * var(--u)) calc(2 * var(--u)); }
  .card .foot span { white-space: nowrap; }
  .btns { display: flex; gap: calc(2.4 * var(--u)); margin-top: calc(5 * var(--u)); }
  .btn { flex: 1; font: inherit; font-size: calc(4 * var(--u)); font-weight: 800; padding: calc(3.2 * var(--u)) calc(2 * var(--u)); border-radius: 99px; border: calc(.5 * var(--u)) solid var(--fg); background: var(--fg); color: var(--bg); cursor: pointer; }
  .btn.ghost { background: transparent; color: var(--fg); }

  .confetti { position: absolute; left: 50%; top: 42%; z-index: 4; pointer-events: none; }
  .confetti i { position: absolute; width: calc(2.4 * var(--u)); height: calc(3.6 * var(--u)); border-radius: calc(.6 * var(--u)); background: var(--c); opacity: 0;
                animation: conf 1.9s cubic-bezier(.12,.7,.3,1) both; animation-delay: var(--d); }
  @keyframes conf { 0% { opacity: 0; transform: translate(0,0) rotate(0); } 6% { opacity: 1; } 70% { opacity: 1; } 100% { opacity: 0; transform: translate(var(--x), var(--y)) rotate(var(--r)); } }

  /* moving backgrounds */
  .bg { position: absolute; inset: 0; z-index: 0; overflow: hidden; pointer-events: none; }
  .bg::before, .bg::after, .bg span { position: absolute; }
  .m-rings::before { content: ""; width: calc(170 * var(--u)); height: calc(170 * var(--u)); right: calc(-80 * var(--u)); top: calc(-70 * var(--u)); border-radius: 50%; opacity: .16;
                     background: repeating-radial-gradient(circle, var(--ac) 0 calc(4 * var(--u)), transparent calc(4 * var(--u)) calc(8 * var(--u))); animation: breathe 7s ease-in-out infinite alternate; }
  .m-rings::after { content: ""; width: calc(70 * var(--u)); height: calc(70 * var(--u)); left: calc(-30 * var(--u)); bottom: calc(-26 * var(--u)); border-radius: 50%; background: var(--ac); opacity: .18; animation: bob 9s ease-in-out infinite alternate; }
  .m-burst::before { content: ""; width: calc(300 * var(--u)); height: calc(300 * var(--u)); left: calc(-100 * var(--u)); bottom: calc(-210 * var(--u)); border-radius: 50%; opacity: .12;
                     background: repeating-conic-gradient(var(--ac) 0 6deg, transparent 6deg 12deg); animation: spin 70s linear infinite; }
  .m-blobs span { width: calc(80 * var(--u)); height: calc(80 * var(--u)); border-radius: 50%; background: var(--ac); opacity: .2; filter: blur(calc(8 * var(--u))); animation: bob 11s ease-in-out infinite alternate; }
  .m-blobs span:nth-child(1) { left: calc(-30 * var(--u)); top: calc(-20 * var(--u)); }
  .m-blobs span:nth-child(2) { right: calc(-40 * var(--u)); top: 40%; animation-duration: 14s; animation-direction: alternate-reverse; }
  .m-blobs span:nth-child(3) { left: calc(10 * var(--u)); bottom: calc(-45 * var(--u)); animation-duration: 9s; }
  .m-marquee span { left: 0; white-space: nowrap; font-size: calc(34 * var(--u)); font-weight: 900; letter-spacing: .05em; font-kerning: none; line-height: 1;
                    /* outline only: the stroke goes under a fill of the slide colour, which hides the contours overlapping inside glyphs */
                    color: var(--bg); -webkit-text-stroke: calc(1 * var(--u)) var(--ac); paint-order: stroke fill; stroke-linejoin: round;
                    opacity: .16; animation: marq 26s linear infinite; }
  .m-marquee span:nth-child(1) { top: 7%; }
  .m-marquee span:nth-child(2) { bottom: 4%; animation-direction: reverse; animation-duration: 34s; }
  .m-grid::before { content: ""; inset: -20%; opacity: .2; background-image: radial-gradient(var(--ac) calc(1.1 * var(--u)), transparent calc(1.2 * var(--u))); background-size: calc(9 * var(--u)) calc(9 * var(--u)); animation: drift 6s linear infinite; }
  .m-stripes::before { content: ""; inset: -60%; opacity: .1; background: repeating-linear-gradient(45deg, var(--ac) 0 calc(5 * var(--u)), transparent calc(5 * var(--u)) calc(14 * var(--u))); animation: slidex 5s linear infinite; }
  .m-eq { display: flex; align-items: flex-end; gap: calc(2 * var(--u)); padding: 0 calc(4 * var(--u)); }
  .m-eq span { position: static; flex: 1; height: 34%; border-radius: calc(2 * var(--u)) calc(2 * var(--u)) 0 0; background: var(--ac); opacity: .16; transform-origin: bottom; animation: eq var(--t) ease-in-out infinite alternate; }
  @keyframes breathe { from { transform: scale(1); } to { transform: scale(1.22) rotate(12deg); } }
  @keyframes bob { from { transform: translate(0, 0) scale(1); } to { transform: translate(calc(12 * var(--u)), calc(-9 * var(--u))) scale(1.15); } }
  @keyframes spin { to { transform: rotate(360deg); } }
  @keyframes marq { to { transform: translateX(-50%); } }
  @keyframes drift { to { transform: translate(calc(9 * var(--u)), calc(9 * var(--u))); } }
  @keyframes slidex { to { transform: translateX(calc(19.8 * var(--u))); } }
  @keyframes eq { from { transform: scaleY(.18); } to { transform: scaleY(1); } }

  /* chrome */
  .progress { position: absolute; z-index: 10; top: calc(3 * var(--u)); left: calc(3 * var(--u)); right: calc(3 * var(--u)); display: flex; gap: calc(1 * var(--u)); pointer-events: none; }
  .progress i { flex: 1; height: calc(.9 * var(--u)); border-radius: calc(1 * var(--u)); background: color-mix(in srgb, var(--fg, #fff) 28%, transparent); overflow: hidden; }
  .progress b { display: block; height: 100%; width: 0; background: var(--fg, #fff); }
  .progress .done b { width: 100%; }
  .progress .cur b { animation: fill var(--dur) linear forwards; }
  @keyframes fill { to { width: 100%; } }
  .hud { position: absolute; z-index: 10; top: calc(6 * var(--u)); right: calc(3 * var(--u)); font: inherit; font-size: 13px; font-weight: 900; width: 34px; height: 34px; border-radius: 50%;
         border: 0; background: color-mix(in srgb, var(--fg, #fff) 16%, transparent); color: var(--fg, #fff); cursor: pointer; }
  .mode { position: absolute; z-index: 10; top: calc(6 * var(--u)); left: calc(3 * var(--u)); display: flex; padding: 3px; gap: 2px; border-radius: 99px;
          background: color-mix(in srgb, var(--fg, #fff) 16%, transparent); }
  .mode[hidden] { display: none; }
  .mode button { display: grid; place-items: center; width: 34px; height: 28px; border: 0; border-radius: 99px; background: transparent; color: var(--fg, #fff); cursor: pointer; }
  .mode button.on { background: var(--fg, #fff); color: var(--bgc, #000); }
  .mode i { display: block; border: 2px solid currentColor; border-radius: 3px; }
  .mode i.p { width: 9px; height: 15px; }
  .mode i.l { width: 17px; height: 11px; }

  .brand { position: absolute; z-index: 10; left: 50%; bottom: calc(3 * var(--u)); transform: translateX(-50%); white-space: nowrap; text-decoration: none;
           font-size: calc(2.9 * var(--u)); font-weight: 800; letter-spacing: .01em; padding: calc(1 * var(--u)) calc(3 * var(--u)); border-radius: 99px;
           background: var(--fg, #fff); color: var(--bgc, #000); opacity: .88; transition: background .6s, color .6s; }

  .still .a, .still .slide.active, .still .bg *, .still .bg::before, .still .bg::after, .still .row .bar, .still .cal i, .still .dial i, .still .dial u, .still .half, .still .confetti i { animation: none !important; }
  .still .tease, .still .confetti { display: none; }
</style>
</head>
<body>
<div class="backdrop" id="backdrop"></div>
<div class="stage" id="stage">
  <div class="progress" id="progress"></div>
  <div class="mode" id="mode" data-ui>
    <button data-m="story" aria-label="Сторис" title="Сторис"><i class="p"></i></button>
    <button data-m="wide" aria-label="Широкий экран" title="Широкий экран"><i class="l"></i></button>
  </div>
  <button class="hud" id="hud" data-ui aria-label="Пауза">II</button>
  <a class="brand" data-ui href="https://github.com/alllexey-dev/vibecoding-wrapped" target="_blank" rel="noopener">github.com/alllexey-dev/vibecoding-wrapped</a>
</div>
<script>
const D = /*__DATA__*/null;

const NB = '\u00a0', NNB = '\u202f';
const esc = s => String(s).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
const int = n => Math.round(n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, NNB);
const dec = (n, d = 1) => n.toFixed(n >= 100 ? 0 : d).replace('.', ',').replace(/,0$/, '');
const big = n => n >= 1e9 ? dec(n / 1e9) + NB + 'млрд' : n >= 1e6 ? dec(n / 1e6) + NB + 'млн' : n >= 1e4 ? dec(n / 1e3) + NB + 'тыс.' : int(n);
const usd = n => '$' + (n < 100 ? dec(n, n < 10 ? 2 : 1) : int(n));
const share = (a, b) => b ? a / b : 0;
const pct = (a, b) => Math.round(share(a, b) * 100);
const plural = (n, f) => { n = Math.abs(Math.round(n)) % 100; const k = n % 10; return n > 10 && n < 20 ? f[2] : k === 1 ? f[0] : k >= 2 && k <= 4 ? f[1] : f[2]; };
const cnt = (n, f) => int(n) + NB + plural(n, f);
const MONTHS = ['января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря'];
const day = s => { const [, m, d] = s.split('-').map(Number); return d + NB + MONTHS[m - 1]; };
const WDFULL = ['понедельник', 'вторник', 'среда', 'четверг', 'пятница', 'суббота', 'воскресенье'];
const sum = a => a.reduce((x, y) => x + y, 0);
const hh = h => String(h).padStart(2, '0') + ':00';

// Seeded randomness: the same data always gives the same deck, different data gives a different one.
let seed = 1;
const rnd = () => { seed = seed + 0x6D2B79F5 | 0; let t = Math.imul(seed ^ seed >>> 15, 1 | seed); t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t; return ((t ^ t >>> 14) >>> 0) / 4294967296; };
const any = a => a[Math.floor(rnd() * a.length)];
const shuffle = a => { a = a.slice(); for (let i = a.length - 1; i > 0; i--) { const j = Math.floor(rnd() * (i + 1)); [a[i], a[j]] = [a[j], a[i]]; } return a; };
// first entry whose limit is above the value: tier(v, [[10, 'a'], [100, 'b'], [Infinity, 'c']])
const tier = (v, table) => (table.find(t => v < t[0]) || table[table.length - 1])[1];

const THEMES = {
  ink: ['ink', 'paper', 'lime', 'ink'], night: ['ink', 'paper', 'pink', 'ink'], coal: ['ink', 'paper', 'yellow', 'ink'],
  lime: ['lime', 'ink', 'ink', 'lime'], pink: ['pink', 'ink', 'ink', 'pink'], blue: ['blue', 'paper', 'lime', 'ink'],
  violet: ['violet', 'paper', 'yellow', 'ink'], orange: ['orange', 'ink', 'ink', 'orange'], paper: ['paper', 'ink', 'blue', 'paper'],
  mint: ['mint', 'ink', 'ink', 'mint'], yellow: ['yellow', 'ink', 'blue', 'paper'],
};
const MOTIFS = ['rings', 'burst', 'blobs', 'marquee', 'grid', 'stripes', 'eq'];
const ENTERS = ['e-up', 'e-left', 'e-circle', 'e-zoom'];

// building blocks
const A = (cls, d, html, extra = '') => `<div class="a ${cls} ${extra}" style="--d:${d}s">${html}</div>`;
const tease = t => `<div class="tease">${t}</div>`;
const fsFor = (len, cap = 36, k = 150) => Math.min(cap, k / Math.max(1, len)).toFixed(1);
const scale = n => n >= 1e9 ? [n / 1e9, 1, 'млрд'] : n >= 1e6 ? [n / 1e6, 1, 'млн'] : n >= 1e4 ? [n / 1e3, 1, 'тыс.'] : [n, 0, ''];
const fmtv = (v, dp, pre = '') => pre + (dp ? dec(v) : int(v));
const up = (v, d, dp = 0, pre = '') => `<span data-n="${v}" data-dp="${dp}" data-pre="${pre}" data-delay="${Math.round(d * 1000)}">${fmtv(v, dp, pre)}</span>`;
// giant count-up number; returns [html, unit word]
function huge(n, d, pre = '', raw = false) {
  const [v, dp, unit] = raw ? [n, 0, ''] : scale(n);
  return [`<div class="a slam num" style="--d:${d}s;--fs:${fsFor(fmtv(v, dp, pre).length)}">${up(v, d, dp, pre)}</div>`, unit];
}
const nameBig = (text, d, cls = 'pop') => `<div class="a ${cls} name" style="--d:${d}s;--fs:${Math.max(8.5, fsFor(String(text).length, 19, 118))}">${esc(text)}</div>`;
const chips = (rows, d, fmt) => '<div class="chips">' + rows.map((r, i) =>
  `<span class="a pop chip${i === 0 ? ' hot' : ''}" style="--d:${(d + i * .09).toFixed(2)}s">${esc(r[0])}${r[1] != null ? `<small>${fmt ? fmt(r) : '×' + int(r[1])}</small>` : ''}</span>`).join('') + '</div>';
const stat = (n, l, d, cls = '') => `<div class="a rise stat ${cls}" style="--d:${d}s"><div class="n">${n}</div><div class="l">${l}</div></div>`;
// ranked list that counts down to the first place
function ranked(rows, d, fmt, tag) {
  const max = Math.max(...rows.map(r => r[1]), 1), n = rows.length;
  return '<div class="rows">' + rows.map((r, i) => {
    const dd = (d + (n - 1 - i) * .42 + (i === 0 ? .25 : 0)).toFixed(2);
    return `<div class="a ${i === 0 ? 'pop' : 'rise'} row${i === 0 ? ' top' : ''}" style="--d:${dd}s;--w:${Math.max(3, r[1] / max * 100).toFixed(1)}%">` +
      `<div class="bar"></div><div class="rk">${i + 1}</div><div class="nm">${esc(r[0])}${tag && tag(r) ? `<small>${tag(r)}</small>` : ''}</div><div class="vl">${fmt(r)}</div></div>`;
  }).join('') + '</div>';
}

const SRC = [['claude', 'Claude Code'], ['codex', 'Codex'], ['antigravity', 'Antigravity']];

// everything the branches look at, computed once
function metrics() {
  const P = D.prompts, tk = D.tokens, h = D.hours, n = P.count || 0, M = {};
  M.span = Math.round((new Date(D.period.to + 'T12:00') - new Date(D.period.from + 'T12:00')) / 864e5) + 1;
  M.activeShare = share(D.period.active_days, M.span);
  M.peak = h.indexOf(Math.max(...h));
  M.night = share(sum(h.slice(0, 5)), n);
  M.late = share(h[22] + h[23] + sum(h.slice(0, 5)), n);
  M.early = share(sum(h.slice(5, 9)), n);
  M.weekend = share(D.weekdays[5] + D.weekdays[6], sum(D.weekdays));
  M.topModel = share(D.models[0] ? D.models[0][1] : 0, tk.total);
  M.strongModels = D.models.filter(m => share(m[1], tk.total) >= .1).length;
  M.topProject = share(D.projects[0] ? D.projects[0][1] : 0, tk.total);
  M.cache = share(tk.cache_read, tk.claude);
  M.codex = share(tk.codex, tk.total);
  M.both = D.sources.claude && D.sources.codex && M.codex >= .03 && M.codex <= .97;
  M.commits = D.git.commits_git + D.git.commits_arc;
  M.commitsPerDay = share(M.commits, D.period.active_days);
  M.hours = D.claude.agent_hours + D.codex.agent_hours + D.antigravity.agent_hours;
  M.sessions = D.claude.sessions + D.codex.threads + D.antigravity.sessions;
  M.swearRate = share(P.swear_prompts, n);
  M.thanksRate = share(P.thanks, n);
  M.stopRate = share(P.interrupts, n);
  M.subShare = share(D.claude.sub_messages, D.claude.messages);
  M.toolErr = share(D.tool_errors, D.tool_calls);
  M.langs = D.exts.filter(e => share(e[1], D.exts_total) >= .1).length;
  M.orchestrator = D.subagents >= Math.max(20, .3 * M.sessions) || M.subShare >= .4;
  M.laconic = P.median_chars > 0 && P.median_chars < 90;
  M.nocturnal = n > 0 && (M.late >= .3 || M.peak >= 22 || M.peak <= 4);
  M.chrono = !n ? null : M.night >= .25 || M.peak <= 4 ? 'night' : M.peak <= 9 ? 'morning' : M.peak >= 18 ? 'evening' : 'day';
  return M;
}

function archetype(M) {
  const key = (M.orchestrator ? 'o' : 's') + (M.laconic ? 'l' : 'd') + (M.nocturnal ? 'n' : 'd');
  return {
    oln: ['Ночной дирижёр', 'Короткая команда в темноте, и оркестр агентов играет до утра.'],
    old: ['Тимлид армии агентов', 'Пара слов от тебя, и десятки агентов расходятся по задачам.'],
    odn: ['Полуночный архитектор', 'Подробные планы пишутся ночью, а строят их сабагенты.'],
    odd: ['Главный по ТЗ', 'Задачи расписаны до запятой, исполнители уже в работе.'],
    sln: ['Ночной снайпер', 'Один агент, один короткий промпт, глубокая ночь.'],
    sld: ['Мастер короткого промпта', 'Минимум слов, максимум смысла. Агент и так поймёт.'],
    sdn: ['Полуночный рассказчик', 'Длинные вдумчивые промпты, когда все уже спят.'],
    sdd: ['Вдумчивый напарник', 'С агентом ты разговариваешь обстоятельно и по делу.'],
  }[key];
}
const ALL_TYPES = ['Ночной дирижёр', 'Тимлид армии агентов', 'Полуночный архитектор', 'Главный по ТЗ', 'Ночной снайпер', 'Мастер короткого промпта', 'Полуночный рассказчик', 'Вдумчивый напарник'];

function badges(M) {
  const P = D.prompts, top = D.tools[0], out = [];
  const add = (ok, name) => { if (ok) out.push(name); };
  add(D.streak.days >= 30, 'Марафонец');
  add(M.weekend >= .3, 'Без выходных');
  add(M.early >= .2, 'Жаворонок');
  add(M.night >= .2, 'Сова');
  add(M.topModel >= .85 && D.model_count > 1, 'Однолюб');
  add(M.strongModels >= 3, 'Коллекционер моделей');
  add(M.both && M.codex >= .25 && M.codex <= .75, 'На два стула');
  add(M.commitsPerDay >= 5, 'Коммит-машина');
  add(D.lines.removed > D.lines.added && D.lines.removed > 100, 'Чистильщик');
  add(M.langs >= 4, 'Полиглот');
  add(M.thanksRate >= .03, 'Сама вежливость');
  add(P.thanks === 0 && P.count >= 100, 'Без «спасибо»');
  add(M.swearRate >= .03, 'Острый язык');
  add(M.stopRate >= .07, 'Кнопка «стоп»');
  add(top && /^(Bash|exec)/.test(top[0]) && share(top[1], D.tool_calls) >= .6, 'Терминальщик');
  add(D.tokens.cache_read >= 1e10, 'Кэш-магнат');
  add(D.cost.usd >= 10000, 'Крупный клиент');
  add(share(P.images, P.count) >= .05, 'Скриншотер');
  return out;
}

function build() {
  const S = [], M = metrics(), tk = D.tokens, P = D.prompts, yr = D.period.to.slice(0, 4);
  const [arch, archWhy] = archetype(M), bdg = badges(M);
  const push = s => { if (s) S.push(s); };
  const srcNames = SRC.filter(s => D.sources[s[0]]).map(s => s[1]).join(', ').replace(/, ([^,]*)$/, ' и $1');

  push({theme: 'ink', motif: 'rings', dur: 7, html: `
    ${A('rise', .2, `${day(D.period.from)} — ${day(D.period.to)} ${yr}`, 'kicker')}
    <h1 class="title">${[...'Vibe'].map((c, i) => `<span class="a rise" style="--d:${.5 + i * .06}s">${c}</span>`).join('')}<br>${[...'coding'].map((c, i) => `<span class="a rise" style="--d:${.8 + i * .06}s">${c}</span>`).join('')}<br><span class="a pop hl" style="--d:1.6s">Wrapped</span></h1>
    ${A('rise', 2.3, `${any(['Посмотрим, что вы с агентами натворили.', 'Время подвести итоги с агентами.', 'Вспомним, как это было.'])} ${srcNames}, всё посчитано на твоём компьютере.`, 'lead')}
    ${A('rise', 3.1, 'Тап справа — дальше, слева — назад. Удержи, чтобы поставить на паузу.', 'note')}`});

  // rhythm: active days, calendar, streak
  {
    const from = new Date(D.period.from + 'T12:00'), to = new Date(D.period.to + 'T12:00');
    let start = new Date(from); start.setDate(start.getDate() - (start.getDay() + 6) % 7);
    let weeks = Math.ceil((to - start) / 6048e5 + .01);
    if (weeks > 53) { start = new Date(to); start.setDate(start.getDate() - (start.getDay() + 6) % 7 - 52 * 7); weeks = 53; }
    const gap = weeks > 30 ? .5 : .9, cellSize = Math.min(4.4, (84 - (weeks - 1) * gap) / weeks);
    const vmax = Math.log1p(Math.max(...Object.values(D.days).map(v => v[0] + v[1] + (v[3] || 0)), 1));
    let cal = '', i = 0;
    for (const d = new Date(start); d <= to; d.setDate(d.getDate() + 1), i++) {
      const key = d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
      const v = D.days[key] ? D.days[key][0] + D.days[key][1] + (D.days[key][3] || 0) : 0;
      cal += d < from ? '<i style="visibility:hidden"></i>' : v ? `<i style="--i:${i};--o:${(.22 + .78 * Math.pow(Math.log1p(v) / vmax, 4)).toFixed(2)}"></i>` : `<i class="none" style="--i:${i}"></i>`;
    }
    const st = D.streak, alive = st.to === D.period.to;
    const streakLine = st.days >= 30 && alive ? `Серия <b>${cnt(st.days, ['день', 'дня', 'дней'])} подряд</b> идёт прямо сейчас. Не сломай.`
      : st.days >= 30 ? `Рекордная серия: <b>${cnt(st.days, ['день', 'дня', 'дней'])} подряд</b>, с ${day(st.from)} по ${day(st.to)}.`
      : st.days >= 7 ? `Лучшая серия: <b>${cnt(st.days, ['день', 'дня', 'дней'])} подряд</b>${alive ? ', и она ещё идёт' : ''}.`
      : st.days >= 2 ? `Самая длинная серия: ${cnt(st.days, ['день', 'дня', 'дней'])} подряд. Есть куда расти.` : '';
    const [n, ] = huge(D.period.active_days, 2.1, '', true);
    push({word: 'DAYS', html: `
      ${tease(M.span < 14 ? 'Короткий забег. Но всё посчитано.' : tier(M.activeShare, [[.2, 'Редко, но метко.'], [.5, 'Ты заходишь к агентам набегами.'], [.85, 'Агенты видят тебя чаще, чем спортзал.'], [Infinity, 'Выходные? Отпуск? Не в этот раз.']]))}
      ${A('rise', 2, plural(D.period.active_days, ['Активный день', 'Активных дня', 'Активных дней']), 'kicker')}
      ${n}
      ${A('rise', 2.3, `из ${int(M.span)}`, 'unit')}
      ${streakLine ? A('rise', 2.9, streakLine, 'lead') : ''}
      <!--split-->
      <div class="cal" style="--g:calc(${gap} * var(--u));--c:calc(${cellSize.toFixed(2)} * var(--u));--d0:3.2s">${cal}</div>
      ${D.chattiest_day.prompts > 1 ? A('rise', 4.1, `Самый разговорчивый день: ${day(D.chattiest_day.date)}, ${cnt(D.chattiest_day.prompts, ['промпт', 'промпта', 'промптов'])}.`, 'note') : ''}`});
  }

  // tokens
  {
    const [n, unit] = huge(tk.total, 2.1);
    const shade = p => `color-mix(in srgb, var(--fg) ${p}%, transparent)`;
    const segs = [['Чтение кэша', tk.cache_read, shade(100)], ['Запись в кэш', tk.cache_write, shade(62)],
                  ['Ответы и ввод', tk.output + tk.input, shade(38)], ['Codex', tk.codex, shade(20)], ['Antigravity', tk.antigravity, shade(10)]].filter(s => s[1] > 0);
    const books = tk.output / 1.3e6;
    const wrote = !tk.output ? '' : books >= 1.5 ? `Сами модели написали <b>${big(tk.output)}</b>: это примерно ${cnt(books, ['«Война и мир»', '«Войны и мира»', '«Войн и миров»'])}.`
      : `Сами модели написали <b>${big(tk.output)}</b>: это примерно ${cnt(Math.max(1, tk.output / 700), ['страница', 'страницы', 'страниц'])} текста.`;
    const um = D.codex.subagents_unmeasured, sk = D.codex.archives_skipped;
    const gaps = [um ? `Не учтены сабагенты Codex без записей: ${int(um)}.` : '',
                  sk ? `${cnt(sk, ['архив Codex', 'архива Codex', 'архивов Codex'])} не удалось прочитать: поставь zstd (brew install zstd) или запусти на Python 3.14+.` : ''].filter(Boolean).join(' ');
    push({word: 'TOKENS', dur: 10, html: `
      ${tease(tier(tk.total, [[1e7, 'Ты только разогреваешься.'], [1e9, 'Агенты не скучали.'], [1e10, 'Счётчик токенов просил пощады.'], [Infinity, 'Где-то вздохнул один дата-центр.']]))}
      ${A('rise', 2, 'Через твои сессии прошло', 'kicker')}
      ${n}
      ${A('rise', 2.3, (unit ? unit + ' ' : '') + plural(tk.total >= 1e4 ? 5 : tk.total, ['токен', 'токена', 'токенов']), 'unit')}
      ${M.cache >= .5 ? A('rise', 2.9, `<b>${Math.round(M.cache * 100)}%</b> токенов Claude — это агенты перечитывали контекст из кэша.`, 'lead') : ''}
      <!--split-->
      ${segs.length > 1 ? `<div class="a wipe seg" style="--d:3.4s">${segs.map(s => `<i style="--f:${s[1]};background:${s[2]}"></i>`).join('')}</div>
      <div class="a rise legend" style="--d:3.7s">${segs.map(s => `<span style="--c:${s[2]}">${s[0]} · ${big(s[1])}</span>`).join('')}</div>` : ''}
      ${wrote ? A('rise', 4.2, wrote, M.cache >= .5 ? 'note' : 'lead') : ''}
      ${gaps ? A('rise', 4.6, gaps, 'note') : ''}`});
  }

  // who took the screen: every source with a real share gets a column
  {
    const info = {claude: [D.claude.sessions, ['сессия', 'сессии', 'сессий'], D.claude.prompts], codex: [D.codex.threads, ['тред', 'треда', 'тредов'], D.codex.prompts],
                  antigravity: [D.antigravity.sessions, ['сессия', 'сессии', 'сессий'], D.antigravity.prompts]};
    const all = SRC.filter(s => D.sources[s[0]]).map(s => ({k: s[0], name: s[1], tok: tk[s[0]], sh: share(tk[s[0]], tk.total)}));
    const cols = all.filter(c => c.sh >= .03), small = all.filter(c => c.tok > 0 && c.sh < .03);
    if (cols.length >= 2 && cols.every(c => c.sh <= .97)) {
      const top = Math.max(...cols.map(c => c.sh)), balanced = cols.length === 2 && Math.min(cols[0].sh, cols[1].sh) >= .35;
      const grow = s => Math.min(.62, Math.max(.3, s)).toFixed(2);
      const half = (c, rows, extra) => `<div class="half${c.sh === top ? ' win' : ''}" style="--grow:${grow(c.sh)}">
        ${A('rise', 2.1, c.name, 'who')}<div class="a slam pc" style="--d:2.3s">${up(Math.round(c.sh * 100), 2.3)}%</div>${A('rise', 2.9, rows.join('<br>'), 'more')}${extra || ''}</div>`;
      const rowsOf = c => [`${big(c.tok)} токенов`, `${cnt(info[c.k][0], info[c.k][1])}, ${cnt(info[c.k][2], ['промпт', 'промпта', 'промптов'])}`];
      const loser = cols.find(c => c.sh !== top);
      const remark = cols.length > 2 ? 'Три агента, и все при деле.' : balanced ? 'Сидишь на двух стульях, и на обоих удобно.' : `${loser.name} на подхвате.`;
      const tail = small.length ? A('rise', 3.3, `Ещё ${small.map(c => `${c.name}: ${big(c.tok)} токенов`).join(', ')}, но это меньше 3%.`, 'note') : '';
      push({word: 'VERSUS', cls: 'bleed', motif: 'none', dur: 9, html: `
        ${tease(cols.length > 2 ? 'Агентов у тебя больше одного.' : balanced ? 'Один агент хорошо. А два?' : 'У тебя есть любимчик.')}
        ${cols.map((c, i) => half(c, i === cols.length - 1 ? rowsOf(c).concat(remark) : rowsOf(c), i === cols.length - 1 ? tail : '')).join('')}`});
    }
  }

  // models
  if (D.models.length) {
    const m0 = D.models[0], loyal = M.topModel >= .8, rows = D.models.slice(0, 5);
    push({word: 'MODELS', html: `
      ${tease(D.model_count === 1 ? 'Одна модель на все случаи.' : loyal ? 'В моделях ты из однолюбов.' : M.strongModels >= 3 ? 'Модели у тебя меняются как перчатки.' : 'У тебя есть фаворит.')}
      ${A('rise', 2, 'Твоя модель номер один', 'kicker')}
      ${nameBig(m0[0], 2 + rows.length * .42 + .3)}
      ${A('rise', 2.6 + rows.length * .42, `<b>${pct(m0[1], tk.total)}%</b> всех токенов. ${D.model_count > 1 ? `Всего моделей: ${int(D.model_count)}.` : ''}`, 'lead')}
      <!--split-->
      ${rows.length > 1 ? ranked(rows, 2.2, r => pct(r[1], tk.total) + '%', r => (SRC.filter(s => D.sources[s[0]]).length > 1 ? (SRC.find(s => s[0] === r[4]) || ['', ''])[1] : '')) : A('rise', 3.4, 'Другим моделям шанса не дали.', 'note')}`});
  }

  // projects
  if (D.projects.length) {
    const p0 = D.projects[0], rows = D.projects.slice(0, 5);
    push({word: 'PROJECTS', html: `
      ${tease(D.project_count === 1 ? 'Один проект, и только он.' : M.topProject >= .6 ? 'Один проект забрал почти всё.' : D.project_count >= 15 && M.topProject < .35 ? `${cnt(D.project_count, ['проект', 'проекта', 'проектов'])}. Фокус — это не про тебя.` : 'Вот куда всё ушло.')}
      ${A('rise', 2, 'Проект номер один', 'kicker')}
      ${nameBig(p0[0], 2 + rows.length * .42 + .3)}
      ${A('rise', 2.6 + rows.length * .42, `<b>${pct(p0[1], tk.total)}%</b> токенов${p0[2] ? ` и ${cnt(p0[2], ['промпт', 'промпта', 'промптов'])}` : ''}. ${D.project_count > 1 ? `Всего проектов: ${int(D.project_count)}.` : ''}`, 'lead')}
      <!--split-->
      ${rows.length > 1 ? ranked(rows, 2.2, r => big(r[1])) : A('rise', 3.4, 'Зато какой.', 'note')}`});
  }

  // clock
  if (M.chrono) {
    const hmax = Math.max(...D.hours, 1), wmax = Math.max(...D.weekdays);
    const [title, why] = {
      night: ['Сова', `${Math.round(M.night * 100)}% промптов уходит после полуночи. Агенты не спят, ты тоже.`],
      morning: ['Жаворонок', 'Пока остальные просыпаются, ты уже раздаёшь задачи.'],
      evening: ['Вечерняя смена', 'День для всего остального, вечер для агентов.'],
      day: ['Офисный режим', 'Пик приходится на рабочие часы. Дисциплина.'],
    }[M.chrono];
    const wk = M.weekend >= .3 ? `Выходные у тебя тоже рабочие: ${Math.round(M.weekend * 100)}% промптов.`
      : M.weekend <= .1 ? `Зато выходные святы: всего ${Math.round(M.weekend * 100)}% промптов.` : `Любимый день недели: ${WDFULL[D.weekdays.indexOf(wmax)]}.`;
    push({word: hh(M.peak), cls: 'mid', html: `
      ${tease('Агенты знают твой режим дня.')}
      ${A('rise', 2, 'Твой хронотип', 'kicker')}
      ${nameBig(title, 2.2, 'slam')}
      ${A('rise', 2.8, why, 'lead')}
      ${A('rise', 3.2, wk, 'note')}
      <!--split-->
      <div class="dial" style="--d0:3.4s">${D.hours.map((h, i) => `<i class="${i === M.peak ? 'peak' : ''}" style="--i:${i};--h:${(h / hmax).toFixed(3)}"></i>`).join('')}
        <div class="a pop c" style="--d:4.4s">${hh(M.peak)}</div><u>0</u><u>6</u><u>12</u><u>18</u></div>`});
  }

  // tools
  if (D.tool_calls > 0 && D.tools.length) {
    const fam = n => /^(Bash|exec)/.test(n) ? 'sh' : /^(Read|Grep|Glob|LS)/.test(n) ? 'read' : /^(Edit|Write|MultiEdit|NotebookEdit|apply_patch)/.test(n) ? 'edit' : /browser|chrome|cua|playwright/i.test(n) ? 'web' : 'other';
    const [n, unit] = huge(D.tool_calls, 2.1);
    const err = M.toolErr >= .05 ? `Каждый ${Math.round(1 / M.toolErr)}-й вызов падал с ошибкой. Они старались.` : D.tool_errors ? `С ошибкой закончилось всего ${dec(M.toolErr * 100)}% вызовов.` : '';
    push({word: 'TOOLS', dur: 10, html: `
      ${tease({sh: 'Твои агенты живут в терминале.', read: 'Твои агенты больше читают, чем пишут.', edit: 'Твои агенты не церемонятся: сразу правят.', web: 'Твои агенты не вылезают из браузера.', other: 'У твоих агентов свои привычки.'}[fam(D.tools[0][0])])}
      ${A('rise', 2, 'Вызовов инструментов', 'kicker')}
      ${n}${unit ? A('rise', 2.3, unit, 'unit') : ''}
      ${err ? A('rise', 2.9, err, 'note') : ''}
      <!--split-->
      ${ranked(D.tools.slice(0, 3), 3.1, r => big(r[1]))}
      ${D.bash.length ? A('rise', 4.8, 'Любимые команды в шелле', 'sub') + chips(D.bash.slice(0, 4), 5, r => big(r[1])) : ''}`});
  }

  // code
  if (D.lines.added + D.lines.removed + M.commits > 0) {
    const a = D.lines.added, r = D.lines.removed, e0 = D.exts[0];
    const style = r > a ? ['Чистильщик', 'Удалено больше, чем написано. Лучший код — тот, которого нет.'] : r >= a * .5 ? ['Рефакторинг', 'Агенты переписывают почти столько же, сколько пишут.'] : ['Стройка', 'Агенты в основном строят новое.'];
    const lang = !e0 ? '' : share(e0[1], D.exts_total) >= .5 ? `Больше половины правок в <b>.${esc(e0[0])}</b>.` : M.langs >= 4 ? `Полиглот: ${M.langs} языков с заметной долей.` : `Чаще всего правился <b>.${esc(e0[0])}</b>.`;
    const st = [[M.commits, ['коммит', 'коммита', 'коммитов']], [D.git.pushes, ['пуш', 'пуша', 'пушей']], [D.git.prs_created, ['PR создан', 'PR создано', 'PR создано']]].filter(x => x[0] > 0);
    const len = Math.max(int(a).length, int(r).length) + 1;
    push({word: 'CODE', dur: 10, html: `
      ${tease(M.commitsPerDay >= 5 ? 'Агенты коммитят быстрее, чем ты читаешь диффы.' : a + r > 0 ? 'Клавиатура в этом сезоне отдыхала.' : 'А ещё были коммиты.')}
      ${A('rise', 2, 'Написано руками агентов', 'kicker')}
      ${a + r > 0 ? `<div class="a slam pm" style="--d:2.2s;--fs:${fsFor(len, 26, 140)}"><span class="hl">+${up(a, 2.2)}</span></div>
      <div class="a slam pm minus" style="--d:2.6s;--fs:${fsFor(len, 26, 140)}">−${up(r, 2.6)}</div>
      ${A('rise', 2.9, 'строк. ' + style[0] + '.', 'unit')}${A('rise', 3.3, style[1], 'note')}` : ''}
      <!--split-->
      ${st.length ? `<div class="stats">${st.map((x, i) => stat(up(x[0], 3.6 + i * .15), plural(x[0], x[1]), 3.6 + i * .15, i === 0 ? 'hot' : '')).join('')}</div>` : ''}
      ${lang ? A('rise', 4.4, lang, 'lead') : ''}
      ${D.exts.length > 1 ? chips(D.exts.slice(0, 6).map(e => ['.' + e[0], null]), 4.7) : ''}`});
  }

  // prompts
  if (P.count > 0) {
    const [n, ] = huge(P.count, 2.1, '', true), med = P.median_chars;
    const pages = P.chars / 1800;
    push({word: 'PROMPTS', dur: 10, html: `
      ${tease(tier(med, [[60, 'Ты не из болтливых.'], [400, 'Ты знаешь, что сказать агенту.'], [Infinity, 'Ты пишешь агентам письма.']]))}
      ${A('rise', 2, 'От тебя ушло', 'kicker')}
      ${n}
      ${A('rise', 2.3, plural(P.count, ['промпт', 'промпта', 'промптов']), 'unit')}
      ${A('rise', 2.9, `Типичный промпт: <b>${cnt(med, ['символ', 'символа', 'символов'])}</b>. ${tier(med, [[60, 'Короче твита. Агент сам догадается.'], [400, 'Коротко и по делу.'], [Infinity, 'Это уже ТЗ, а не промпт.']])}`, 'lead')}
      <!--split-->
      ${P.phrases.length ? A('rise', 3.6, 'Коронные фразы', 'sub') + chips(P.phrases.slice(0, 6).map(p => ['«' + p[0] + '»', p[1]]), 3.8) : ''}
      ${A('rise', 5, [pages >= 3 ? `Вместе со вставленными логами это ${cnt(pages, ['страница', 'страницы', 'страниц'])} текста.` : '', P.images ? `К промптам приложено ${cnt(P.images, ['картинка', 'картинки', 'картинок'])}.` : ''].filter(Boolean).join(' '), 'note')}`});
  }

  // manners: thanks vs swearing, interruptions
  if (P.count >= 30 && P.thanks + P.swears + P.interrupts > 0) {
    const t = P.thanks, s = P.swears, mx = Math.max(t, s, 1), size = v => `calc(${(20 + 26 * Math.sqrt(v / mx)).toFixed(1)} * var(--u))`;
    const verdict = t === 0 && s === 0 ? 'Ни «спасибо», ни мата. Только по делу.' : s === 0 ? 'Ни одного мата. Агентам с тобой спокойно.'
      : t === 0 ? `Ни одного «спасибо». Зато ${cnt(s, ['мат', 'мата', 'матов'])}.` : t >= s ? 'Пряник побеждает кнут. Агенты это запомнят.' : 'Кнут побеждает пряник.';
    const stop = M.stopRate >= .07 ? `И ещё ${cnt(P.interrupts, ['раз', 'раза', 'раз'])} агент был прерван на полуслове. Терпение — не твоя сильная сторона.`
      : P.interrupts ? `Прерываний на полуслове: ${int(P.interrupts)}.` : 'И ни одного прерывания на полуслове.';
    push({word: 'MANNERS', cls: 'mid', html: `
      ${tease(any(['А как ты с ними разговариваешь?', 'Теперь о манерах.']))}
      ${A('rise', 2, 'Кнут и пряник', 'kicker')}
      <div class="duo">
        <div class="a pop orb" style="--d:2.4s"><i style="--s:${size(t)}">${up(t, 2.4)}</i>«спасибо»</div>
        <div class="a pop orb hot" style="--d:2.8s"><i style="--s:${size(s)}">${up(s, 2.8)}</i>${plural(s, ['мат', 'мата', 'матов'])}</div>
      </div>
      <!--split-->
      ${A('rise', 3.5, verdict, 'lead')}
      ${A('rise', 4.2, stop + (P.please ? ` «Пожалуйста» прозвучало ${cnt(P.please, ['раз', 'раза', 'раз'])}.` : ''), 'note')}`});
  }

  // agents at work
  if (M.hours >= 1) {
    const [n, ] = huge(M.hours, 2.1, '', true);
    const cmp = M.hours >= 320 ? `Это ${dec(M.hours / 160)} месяца работы фулл-тайм.` : M.hours >= 48 ? `Это ${dec(M.hours / 24)} суток без перерыва.` : 'И ни одной жалобы на переработки.';
    const st = [[D.subagents, ['сабагент запущен', 'сабагента запущено', 'сабагентов запущено'], 'hot'], [D.api_errors, ['ошибка API пережита', 'ошибки API пережито', 'ошибок API пережито'], '']].filter(x => x[0] > 0);
    const mcp = D.mcp.filter(m => !m[0].startsWith('ccd_'));
    push({word: 'AGENTS', dur: 10, html: `
      ${tease(tier(D.subagents, [[20, 'Агенты работали, пока у тебя были другие дела.'], [500, 'Одного агента тебе мало.'], [Infinity, 'Ты уже не кодишь. Ты руководишь.']]))}
      ${A('rise', 2, 'Агенты отработали на тебя', 'kicker')}
      ${n}
      ${A('rise', 2.3, plural(M.hours, ['час', 'часа', 'часов']), 'unit')}
      ${A('rise', 2.9, cmp, 'lead')}
      ${A('rise', 3.2, 'Часы суммируются по сессиям: пять агентов за час дают пять часов.', 'note')}
      <!--split-->
      ${st.length ? `<div class="stats">${st.map((x, i) => stat(up(x[0], 3.4 + i * .15), plural(x[0], x[1]), 3.4 + i * .15, x[2])).join('')}</div>` : ''}
      ${D.skills.length ? A('rise', 4, 'Скиллы', 'sub') + chips(D.skills.slice(0, 3), 4.2) : ''}
      ${mcp.length ? A('rise', 4.6, 'MCP-серверы', 'sub') + chips(mcp.slice(0, 3), 4.8, r => big(r[1])) : ''}`});
  }

  // records
  {
    const R = D.records || {}, recs = [];
    if (R.longest_session) recs.push(['Самая длинная сессия', dec(R.longest_session.hours) + NB + 'ч', `«${esc(R.longest_session.title)}»`]);
    if (R.biggest_session && (!R.longest_session || R.biggest_session.title !== R.longest_session.title)) recs.push(['Самая прожорливая сессия', big(R.biggest_session.tokens), `токенов, «${esc(R.biggest_session.title)}»`]);
    recs.push(['Самый тяжёлый день', day(D.busiest_day.date), big(D.busiest_day.tokens) + ' токенов за сутки']);
    if (P.longest >= 2000) recs.push(['Самый длинный промпт', big(P.longest), plural(P.longest >= 1e4 ? 5 : P.longest, ['символ', 'символа', 'символов']) + '. Кто-то вставил лог целиком.']);
    push({word: 'RECORDS', html: `
      ${tease('Немного рекордов.')}
      ${A('rise', 2, 'Рекорды', 'kicker')}
      <div class="recs">${recs.slice(0, 4).map((r, i) => `<div class="a slam rec" style="--d:${2.3 + i * .6}s"><div class="t">${r[0]}</div><div class="v">${r[1]}</div><div class="d">${r[2]}</div></div>`).join('')}</div>`});
  }

  // money
  if (D.cost.usd >= 1) {
    const c = D.cost.usd, [n, ] = huge(c, 2.1, '$', true);
    const lines = [`Примерно <b>${usd(c / D.period.active_days)}</b> за каждый активный день.`];
    if (D.prompts.count) lines.push(`Один твой промпт в среднем тянул на <b>${usd(c / D.prompts.count)}</b>.`);
    const parts = SRC.filter(s => D.cost.by_source[s[0]] >= 1).map(s => `${s[1]} ${usd(D.cost.by_source[s[0]])}`);
    const est = D.cost.estimated_usd, unp = D.cost.unpriced_tokens;
    const caveats = [est >= 1 && pct(est, c) >= 1 ? `Около ${pct(est, c)}% суммы прикинуто по общим итогам тредов` : '', unp >= 1e6 ? `${big(unp)} токенов у моделей без известной цены в сумму не вошли` : ''].filter(Boolean);
    push({word: 'MONEY', html: `
      ${tease(tier(c, [[100, 'Счёт вышел скромный.'], [2000, 'А теперь о деньгах.'], [20000, 'Сядь, если стоишь.'], [Infinity, 'Финдиректору это лучше не показывать.']]))}
      ${A('rise', 2, 'По ценам API это стоило бы', 'kicker')}
      ${n}
      ${A('rise', 2.8, lines.join(' '), 'lead')}
      ${c >= 400 ? A('rise', 3.4, `Или ${cnt(c / 200, ['месяц', 'месяца', 'месяцев'])} подписки за $200.`, 'lead') : ''}
      ${parts.length > 1 ? A('rise', 3.7, parts.join(' · '), 'note') : ''}
      ${A('rise', 4, `${caveats.length ? caveats.join('. ') + '. ' : ''}Это оценка по токенам и тарифам, на подписке столько не платят.`, 'note')}`});
  }

  // the reveal
  {
    const colors = ['var(--lime)', 'var(--pink)', 'var(--yellow)', 'var(--mint)', 'var(--paper)', 'var(--orange)'];
    const conf = Array.from({length: 44}, (_, i) => { const ang = rnd() * 6.283, dist = 30 + rnd() * 70;
      return `<i style="--c:${colors[i % colors.length]};--x:calc(${(Math.cos(ang) * dist).toFixed(1)} * var(--u));--y:calc(${(Math.sin(ang) * dist * 1.3 - 20).toFixed(1)} * var(--u));--r:${Math.round(rnd() * 900 - 450)}deg;--d:${(4.1 + rnd() * .25).toFixed(2)}s"></i>`; }).join('');
    push({theme: 'violet', motif: 'burst', word: 'YOU', cls: 'mid', dur: 11, html: `
      ${tease('А теперь главное.')}
      <div class="confetti">${conf}</div>
      ${A('rise', 2, 'Твой тип вайбкодера', 'kicker')}
      <div class="a pop name" id="arch" style="--d:2.3s;--fs:11.5;height:3.1em;display:grid;place-items:center" data-final="${esc(arch)}">${esc(arch)}</div>
      ${A('rise', 4.4, archWhy, 'lead')}
      ${bdg.length ? chips(bdg.slice(0, 6).map(b => [b, null]), 5) : ''}`,
      onShow(el, later) {
        const node = el.querySelector('#arch'), final = node.dataset.final, pool = ALL_TYPES.filter(t => t !== final);
        let k = 0;
        const spin = () => { if (k++ < 14) { node.textContent = pool[k % pool.length]; later(spin, 70 + k * 9); } else node.textContent = final; };
        later(spin, 2300);
      }});
  }

  // the card to keep
  const cardBg = any(['lime', 'pink', 'orange', 'mint', 'yellow']), sky = skyline();
  push({theme: 'ink', motif: 'none', cls: 'fin', last: true, html: `
    <div class="a pop card" style="--d:.3s;--cb:var(--${cardBg})">
      <div class="top"><span>Vibecoding Wrapped</span><span>${yr}</span></div>
      <h2>${esc(arch)}</h2>
      ${bdg.length ? `<div class="tags">${bdg.slice(0, 4).map(b => `<span>${esc(b)}</span>`).join('')}</div>` : ''}
      <div class="stats">${summary(M).map(s => `<div class="stat"><div class="n">${esc(s[0]).replace(/\u00a0(?=\D)/g, ' ')}</div><div class="l">${esc(s[1])}</div></div>`).join('')}</div>
      <svg class="sky" viewBox="0 0 ${sky.length} 1" preserveAspectRatio="none" aria-hidden="true"><path d="M0 1${sky.map((h, i) => `V${(1 - h).toFixed(3)}H${i + 1}`).join('')}V1Z"/></svg>
      <div class="foot"><span>${day(D.period.from)} — ${day(D.period.to)}</span><span>${srcNames}</span></div>
    </div>
    <!--split-->
    <div class="a rise btns" style="--d:1s"><button class="btn" data-ui id="save">Сохранить картинку</button><button class="btn ghost" data-ui id="again">Ещё раз</button></div>
    ${A('rise', 1.2, 'Собрать свой можно одной командой, адрес внизу.', 'note')}`});

  // colours, backgrounds and transitions: shuffled by the data, never two alike in a row
  const themes = shuffle(['lime', 'pink', 'blue', 'violet', 'orange', 'paper', 'mint', 'yellow', 'night', 'coal']);
  const motifs = shuffle(MOTIFS), enters = shuffle(ENTERS);
  S.forEach((s, i) => {
    if (!s.theme) {
      const near = [S[i - 1] && S[i - 1].theme, S[i + 1] && S[i + 1].theme].filter(Boolean).map(t => THEMES[t][0]);
      const k = themes.findIndex(t => !near.includes(THEMES[t][0]));
      s.theme = themes.splice(k < 0 ? 0 : k, 1)[0];
      themes.push(s.theme);
    }
    s.motif = s.motif || motifs[i % motifs.length];
    s.enter = i ? enters[i % enters.length] : 'e-zoom';
    s.dur = s.dur || 9;
  });
  return {S, M, arch, bdg, cardBg, sky, srcNames};
}

// the eight numbers for the final card and the saved picture
function summary(M) {
  const out = [[big(D.tokens.total), 'токенов']];
  if (D.cost.usd >= 1) out.push([usd(D.cost.usd), 'по ценам API']);
  if (D.prompts.count) out.push([int(D.prompts.count), plural(D.prompts.count, ['промпт', 'промпта', 'промптов'])]);
  if (M.commits) out.push([int(M.commits), plural(M.commits, ['коммит', 'коммита', 'коммитов'])]);
  out.push([int(D.period.active_days), plural(D.period.active_days, ['активный день', 'активных дня', 'активных дней'])]);
  if (D.streak.days >= 2) out.push([int(D.streak.days), plural(D.streak.days, ['день', 'дня', 'дней']) + ' подряд']);
  if (M.hours >= 1) out.push([int(M.hours), plural(M.hours, ['час', 'часа', 'часов']) + ' работы агентов']);
  if (M.chrono) out.push([hh(M.peak), 'любимый час']);
  if (D.models[0]) out.push([D.models[0][0], 'модель номер один']);
  if (D.projects[0]) out.push([D.projects[0][0], 'проект номер один']);
  return out.slice(0, 8);
}

function bgHtml(s) {
  if (s.motif === 'none') return '';
  if (s.motif === 'marquee') { const w = ((s.word || 'WRAPPED') + ' ').repeat(8); return `<div class="bg m-marquee"><span>${w}</span><span>${w}</span></div>`; }
  if (s.motif === 'blobs') return '<div class="bg m-blobs"><span></span><span></span><span></span></div>';
  if (s.motif === 'eq') return '<div class="bg m-eq">' + Array.from({length: 12}, () => `<span style="--t:${(.5 + rnd() * .9).toFixed(2)}s"></span>`).join('') + '</div>';
  return `<div class="bg m-${s.motif}"></div>`;
}

// one bar per day of the period (the last year at most), as tall as that day's share of the busiest one
function skyline() {
  const to = new Date(D.period.to + 'T12:00'), d = new Date(D.period.from + 'T12:00'), out = [];
  if ((to - d) / 864e5 > 365) { d.setTime(to.getTime()); d.setDate(d.getDate() - 365); }
  const mx = Math.max(...Object.values(D.days).map(v => v[0] + v[1] + (v[3] || 0)), 1);
  for (; d <= to; d.setDate(d.getDate() + 1)) {
    const v = D.days[d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0')];
    const t = v ? v[0] + v[1] + (v[3] || 0) : 0;
    out.push(t ? Math.max(.1, Math.sqrt(t / mx)) : 0);
  }
  return out;
}

// 1080x1920 picture of the final card, drawn by hand so the page stays dependency-free
function drawCard(deck) {
  const W = 1080, H = 1920, P = 84, c = document.createElement('canvas'), x = c.getContext('2d'), F = 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif';
  const css = getComputedStyle(document.documentElement), bg = css.getPropertyValue('--' + deck.cardBg).trim() || '#c6ff3d', ink = css.getPropertyValue('--ink').trim() || '#0b0b0f';
  c.width = W; c.height = H;
  x.fillStyle = bg; x.fillRect(0, 0, W, H);
  x.fillStyle = ink; x.textBaseline = 'top';
  const wrap = (text, px, weight, left, top, width, lh) => {
    x.font = `${weight} ${px}px ${F}`;
    let line = '', y = top;
    for (const w of String(text).split(' ')) { if (line && x.measureText(line + ' ' + w).width > width) { x.fillText(line, left, y); y += px * lh; line = w; } else line = line ? line + ' ' + w : w; }
    x.fillText(line, left, y); return y + px * lh;
  };
  const right = (text, y) => x.fillText(text, W - P - x.measureText(text).width, y);
  // header
  x.font = `800 38px ${F}`; x.fillText('VIBECODING WRAPPED', P, 92); right(D.period.to.slice(0, 4), 92);
  x.fillRect(P, 156, W - 2 * P, 10);
  let y = wrap(deck.arch, 128, 900, P, 204, W - 2 * P, .98) + 22;
  // badges: ink pills
  let bx = P;
  x.font = `800 36px ${F}`;
  for (const b of deck.bdg.slice(0, 5)) {
    const w = x.measureText(b).width + 52;
    if (bx + w > W - P) { bx = P; y += 80; }
    x.fillStyle = ink; x.beginPath(); x.roundRect(bx, y, w, 66, 33); x.fill();
    x.fillStyle = bg; x.fillText(b, bx + 26, y + 14); bx += w + 14;
  }
  x.fillStyle = ink;
  y += deck.bdg.length ? 110 : 10;
  // from the bottom up: the address bar, the dates, the activity skyline
  const barH = 128, base = H - barH - 104, skyH = 150, skyTop = base - skyH;
  // numbers: two columns, a rule over each
  const cells = summary(deck.M), gap = 48, cw = (W - 2 * P - gap) / 2, rows = Math.ceil(cells.length / 2), rh = Math.min(214, (skyTop - 36 - y) / rows);
  cells.forEach((s, i) => {
    const cx = P + (i % 2) * (cw + gap), cy = y + Math.floor(i / 2) * rh;
    x.fillRect(cx, cy, cw, 5);
    let px = Math.min(88, rh - 84); x.font = `900 ${px}px ${F}`;
    while (px > 40 && x.measureText(s[0]).width > cw) { px -= 4; x.font = `900 ${px}px ${F}`; }
    x.fillText(s[0], cx, cy + 24);
    x.globalAlpha = .75; x.font = `700 34px ${F}`; x.fillText(s[1], cx, cy + 30 + px, cw); x.globalAlpha = 1;
  });
  x.fillRect(P, skyTop - 36, W - 2 * P, 5);
  const bw = (W - 2 * P) / deck.sky.length;
  deck.sky.forEach((h, i) => { if (h) x.fillRect(P + i * bw, base - h * skyH, bw + .6, h * skyH); });
  x.fillRect(P, base, W - 2 * P, 10);
  x.font = `800 32px ${F}`;
  x.fillText(`${day(D.period.from)} — ${day(D.period.to)}`.toUpperCase(), P, base + 34); right(deck.srcNames.toUpperCase(), base + 34);
  x.fillRect(0, H - barH, W, barH);
  x.fillStyle = bg;
  let px = 40; x.font = `800 ${px}px ${F}`;
  const repo = 'github.com/alllexey-dev/vibecoding-wrapped';
  while (px > 24 && x.measureText(repo).width > W - 2 * P) { px -= 2; x.font = `800 ${px}px ${F}`; }
  x.fillText(repo, P, H - barH + (barH - px) / 2 - 2);
  return c;
}
function savePicture(deck) {
  drawCard(deck).toBlob(blob => { const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = 'vibecoding-wrapped.png'; a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 2000); });
}

function mount() {
  const stage = document.getElementById('stage'), prog = document.getElementById('progress'), hud = document.getElementById('hud'), backdrop = document.getElementById('backdrop');
  if (!D) { stage.insertAdjacentHTML('beforeend', '<section class="slide active" style="--bg:var(--ink);--fg:var(--paper)"><div class="in"><p class="lead">Нет данных. Запусти <b>python3 wrapped.py</b>, он соберёт страницу заново.</p></div></section>'); return; }
  seed = (Math.round(D.tokens.total % 2147483647) ^ D.prompts.count * 7919 ^ D.period.active_days * 104729) | 0;
  const deck = build(), S = deck.S;
  const still = matchMedia('(prefers-reduced-motion: reduce)').matches;
  stage.classList.toggle('still', still);
  // head and body of a slide: stacked in a story, side by side on a wide screen
  const inner = html => { const [hd, bd] = html.split('<!--split-->');
    return bd && bd.trim() ? `<div class="in cols"><div class="hd">${hd}</div><div class="bd">${bd}</div></div>` : `<div class="in solo">${hd}${bd || ''}</div>`; };
  S.forEach(s => {
    const [bg, fg, ac, on] = THEMES[s.theme];
    stage.insertAdjacentHTML('beforeend', `<section class="slide ${s.cls || ''}" style="--bg:var(--${bg});--fg:var(--${fg});--ac:var(--${ac});--on:var(--${on})">${bgHtml(s)}${s.cls === 'bleed' ? s.html : inner(s.html)}</section>`);
  });
  prog.innerHTML = S.map(() => '<i><b></b></i>').join('');
  const els = [...stage.querySelectorAll('.slide')], ticks = [...prog.children];
  let cur = -1, timers = [], userPaused = false, holding = false;
  const later = (fn, ms) => timers.push(setTimeout(fn, ms));
  const setPaused = () => { const p = userPaused || holding || document.hidden; stage.classList.toggle('paused', p); hud.textContent = userPaused ? '▶' : 'II'; };

  function countUp(el) {
    const end = +el.dataset.n, dp = +el.dataset.dp, pre = el.dataset.pre || '';
    if (still || !end) return;
    el.textContent = fmtv(0, dp, pre);
    later(() => {
      const t0 = performance.now(), dur = 1400;
      const step = t => { const k = Math.min(1, (t - t0) / dur); el.textContent = fmtv(end * (1 - Math.pow(1 - k, 4)), dp, pre); if (k < 1 && el.isConnected && els[cur].contains(el)) requestAnimationFrame(step); else el.textContent = fmtv(end, dp, pre); };
      requestAnimationFrame(step);
    }, +el.dataset.delay || 0);
  }

  // safety net: a slide that is too tall for the stage is scaled down to fit
  function fit(el) {
    const box = el && el.querySelector(':scope > .in');
    if (!box) return;
    box.style.transform = '';
    const cs = getComputedStyle(el), room = el.clientHeight - parseFloat(cs.paddingTop) - parseFloat(cs.paddingBottom);
    if (box.offsetHeight > room) box.style.transform = `scale(${(room / box.offsetHeight).toFixed(3)})`;
  }

  // story (9:16) or wide layout; wide is the default on a landscape screen, the choice is remembered
  const modeBox = document.getElementById('mode'), canWide = () => innerWidth >= 760 && innerWidth / innerHeight >= 1.25;
  let layout = null;
  try { layout = localStorage.getItem('vw-layout'); } catch (e) {}
  function applyLayout() {
    const wide = canWide() && (layout || 'wide') === 'wide';
    stage.classList.toggle('wide', wide);
    modeBox.hidden = !canWide();
    modeBox.querySelectorAll('button').forEach(b => b.classList.toggle('on', (b.dataset.m === 'wide') === wide));
    if (cur >= 0) fit(els[cur]);
  }
  modeBox.addEventListener('click', e => {
    const b = e.target.closest('button'); if (!b) return;
    layout = b.dataset.m;
    try { localStorage.setItem('vw-layout', layout); } catch (e) {}
    applyLayout();
  });
  addEventListener('resize', applyLayout);

  function show(i, back) {
    i = Math.max(0, Math.min(S.length - 1, i));
    if (i === cur) return;
    timers.forEach(clearTimeout); timers = [];
    els.forEach(e => e.classList.remove('leaving', 'e-back', ...ENTERS));
    if (cur >= 0) { els[cur].classList.remove('active'); els[cur].classList.add('leaving'); const old = els[cur]; later(() => old.classList.remove('leaving'), 800); }
    const el = els[i], s = S[i], [bg, fg] = THEMES[s.theme];
    el.classList.add(back ? 'e-back' : s.enter, 'active');
    stage.style.setProperty('--fg', `var(--${fg})`);
    stage.style.setProperty('--bgc', `var(--${bg})`);
    backdrop.style.setProperty('--bg', `var(--${bg})`);
    ticks.forEach((t, k) => { t.classList.toggle('done', k < i); t.classList.remove('cur'); });
    void ticks[i].offsetWidth;
    ticks[i].style.setProperty('--dur', s.dur + 's');
    if (!s.last && !still) ticks[i].classList.add('cur'); else if (s.last) ticks[i].classList.add('done');
    cur = i;
    fit(el);
    el.querySelectorAll('[data-n]').forEach(countUp);
    if (s.onShow && !still) s.onShow(el, later);
  }
  prog.addEventListener('animationend', e => { if (e.animationName === 'fill') show(cur + 1); });

  // tap right to go on, left to go back, hold to pause
  let downAt = 0, holdTimer = 0;
  stage.addEventListener('pointerdown', e => {
    if (e.target.closest('[data-ui]')) return;
    downAt = performance.now();
    holdTimer = setTimeout(() => { holding = true; setPaused(); }, 220);
  });
  const release = e => {
    clearTimeout(holdTimer);
    if (!downAt) return;
    const wasHold = holding; holding = false; downAt = 0; setPaused();
    if (wasHold || e.type !== 'pointerup') return;
    const r = stage.getBoundingClientRect();
    if ((e.clientX - r.left) / r.width < .3) show(cur - 1, true); else show(cur + 1);
  };
  stage.addEventListener('pointerup', release);
  stage.addEventListener('pointercancel', release);
  stage.addEventListener('pointerleave', release);
  hud.addEventListener('click', () => { userPaused = !userPaused; setPaused(); });
  addEventListener('keydown', e => {
    if (['ArrowRight', 'ArrowDown', 'PageDown'].includes(e.key)) { e.preventDefault(); show(cur + 1); }
    else if (['ArrowLeft', 'ArrowUp', 'PageUp'].includes(e.key)) { e.preventDefault(); show(cur - 1, true); }
    else if (e.key === ' ') { e.preventDefault(); userPaused = !userPaused; setPaused(); }
  });
  document.addEventListener('visibilitychange', setPaused);
  stage.querySelector('#again').addEventListener('click', () => { userPaused = false; setPaused(); show(0, true); });
  stage.querySelector('#save').addEventListener('click', () => savePicture(deck));
  window.wrapped = {show, count: S.length, deck, drawCard};   // handy in the console
  applyLayout();
  show(0);
}
mount();
</script>
</body>
</html>
'''


if __name__ == '__main__':
    main()
