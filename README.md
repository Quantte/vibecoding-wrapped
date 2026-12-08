# Vibecoding Wrapped

A Spotify-Wrapped-style story about your work with coding agents. One script reads the local history of Claude Code, Codex and Antigravity and builds a single HTML page: animated slides that play one after another, with tokens, models, projects, your hours, streaks, tools, commits, prompts, an API-price estimate and your vibecoder type at the end.

```bash
curl -fsSL https://raw.githubusercontent.com/alllexey-dev/vibecoding-wrapped/main/wrapped.py | python3
```

The page is written to `./wrapped.html` and opened in the browser. Slides advance on their own; tap or click the right side to go on, the left side to go back, hold to pause. Arrow keys and space work too.

On a landscape screen the slides fill the whole window, two columns side by side. The switch in the top left corner turns the page into a 9:16 story, like on a phone, and back; the choice is remembered. On a phone the page is always a story.

## Everyone gets a different story

The deck is assembled from the data, so two people do not see the same thing:

- Slides appear only when there is something to show: the split between agents needs at least two with a real share, the money slide needs any priced tokens, manners need enough prompts.
- Each slide has several versions. A night owl and an early bird get different clock slides, a one-model loyalist and a model hopper get different model slides, a builder and a cleaner get different code slides, and so on.
- The finale picks one of eight vibecoder types from three traits (delegating to subagents or working solo, short or long prompts, day or night) and adds badges such as "Marathon runner" or "Commit machine" from a list of eighteen.
- Colours, backgrounds and transitions are shuffled by a seed taken from the numbers, so the same history always gives the same deck.

The last slide has a card with the main numbers and a button that saves it as a picture. Every slide carries the repository address, so a screenshot always says where it came from.

Everything is computed on your machine. The script makes no network requests and has no dependencies beyond Python 3.9+. The page itself is in Russian.

Compressed Codex history (`.jsonl.zst` archives) needs Python 3.14+ or the `zstd` command (`brew install zstd` / `apt install zstd`); without either those archives are skipped and the page says so.

## What it reads

| Source | Where | What is taken |
| --- | --- | --- |
| Claude Code | `~/.claude/projects/**/*.jsonl` | token usage per reply, models, tool calls, shell commands, file edits, your prompts, per-session cost records |
| Codex | `~/.codex/state_*.sqlite`, `~/.codex/thread_history_*.sqlite`, rollout files `~/.codex/sessions/**` and `~/.codex/archived_sessions/**` (including `.jsonl.zst`) | tokens per request, models, commands, patches, MCP calls, your prompts, turn durations |
| Antigravity | `~/.gemini/antigravity*/conversations/*.db` | token usage, models, tool calls, your prompts, session times |

All three are optional: the page is built from whichever are present.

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
| `--no-claude`, `--no-codex`, `--no-antigravity` | skip one source |
| `--claude-dir`, `--codex-dir`, `--antigravity-dir` | non-default history locations |
| `--out` | output path, default `./wrapped.html` |
| `--json` | also save the raw numbers |
| `--no-open` | do not open the browser |
| `--jobs` | worker processes for parsing |

## How the numbers are made

- **Tokens.** Claude replies are deduplicated by message id, so resumed and forked sessions are not counted twice. Codex rollout files are read request by request, so forks and subagents that inherit their parent's history are not counted twice; a thread without a rollout is estimated from its thread total, spread over the days it was active, and a subagent without a rollout is not counted (the page says how many). Antigravity forked conversations copy their parent's steps; the copies are deduplicated.
- **Output tokens.** Older Claude Code versions logged subagent replies before the final usage arrived. For those replies the output is filled in with the per-model average, and the page says how much was filled in.
- **Cost.** A built-in price table is applied to the tokens of all three sources. For Claude the price per token implied by the cost records Claude Code keeps in its own logs is used when they exist; summing those records directly would double count forked sessions. The money slide shows the split by source, what share was estimated from thread totals, and how many tokens belong to models with no known price (Antigravity's internal models, for one) and are left out of the sum.
- **Commits, pushes, PRs, lines.** Counted from successful agent commands (`git commit`, `arc commit`, `git push`, `gh pr create`) and from file edits. What you did by hand in a terminal is not included.
- **Agent hours.** Summed per session, so five agents working in parallel for an hour count as five hours.
- **Swearing and thanks.** Regular expressions for Russian and English, so expect a few misses either way.

`wrapped.html` contains your project names and session titles. Look at it before sharing.
