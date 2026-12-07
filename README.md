# Vibecoding Wrapped

A year-in-review page for your work with coding agents. One script reads the local history of Claude Code and Codex and builds a single HTML page with slides: tokens, models, projects, hours, streaks, tools, commits, prompts and an API-price estimate.

```bash
curl -fsSL https://raw.githubusercontent.com/alllexey-dev/vibecoding-wrapped/main/wrapped.py | python3
```

The page is written to `./wrapped.html` and opened in the browser. Scroll or use the arrow keys.

Everything is computed on your machine. The script makes no network requests and has no dependencies beyond Python 3.9+. The page itself is in Russian.

## What it reads

| Source | Where | What is taken |
| --- | --- | --- |
| Claude Code | `~/.claude/projects/**/*.jsonl` | token usage per reply, models, tool calls, shell commands, file edits, your prompts, per-session cost records |
| Codex | `~/.codex/state_*.sqlite`, `~/.codex/thread_history_*.sqlite` | tokens per thread, models, commands, patches, MCP calls, your prompts, turn durations |

Both are optional: with only one of them present the page is built from that one.

## Options

Pass options after `python3 -` when piping, or run the file directly:

```bash
curl -fsSL https://raw.githubusercontent.com/alllexey-dev/vibecoding-wrapped/main/wrapped.py | python3 - --since 2026-01-01
```

```bash
python3 wrapped.py --since 2026-01-01 --until 2026-12-31 --json stats.json
```

| Option | Meaning |
| --- | --- |
| `--since`, `--until` | limit the period, `YYYY-MM-DD` |
| `--no-claude`, `--no-codex` | skip one source |
| `--claude-dir`, `--codex-dir` | non-default history locations |
| `--out` | output path, default `./wrapped.html` |
| `--json` | also save the raw numbers |
| `--no-open` | do not open the browser |
| `--jobs` | worker processes for parsing |

## How the numbers are made

- **Tokens.** Claude replies are deduplicated by message id, so resumed and forked sessions are not counted twice. Codex stores one total per thread; it is spread over the days the thread was active.
- **Output tokens.** Older Claude Code versions logged subagent replies before the final usage arrived. For those replies the output is filled in with the per-model average, and the page says how much was filled in.
- **Cost.** Claude only. Tokens are multiplied by the price per token implied by the cost records Claude Code keeps in its own logs. Summing those records directly would double count forked sessions. Codex does not record cost.
- **Commits, pushes, PRs, lines.** Counted from successful agent commands (`git commit`, `arc commit`, `git push`, `gh pr create`) and from file edits. What you did by hand in a terminal is not included.
- **Agent hours.** Summed per session, so five agents working in parallel for an hour count as five hours.
- **Swearing and thanks.** Regular expressions for Russian and English, so expect a few misses either way.

`wrapped.html` contains your project names and session titles. Look at it before sharing.
