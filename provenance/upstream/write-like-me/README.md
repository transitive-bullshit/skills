# write-like-me

Turn your own writing into a tested "write like me" skill, tuned for the model you actually write with.

It's the process from Mike Taylor's skill-optimization experiment, packaged as a skill. A style guide that a model writes in one shot after reading your posts sounds right but barely changes the output; in the experiment it did no better than no guide. Guides tuned against a blind judge, which compares each draft with what you really wrote, beat it on 75-97% of held-out posts. The tuning is also model-specific, so you choose the model to tune for.

**What you get:**

- a `write-like-<your-name>` skill installed for Claude Code, Codex and Antigravity
- a held-out score, so you know whether it actually worked

## Install

You need Python 3.9+ and at least one of these CLIs, logged in: `claude` (Claude Code), `codex` (Codex) or `agy` (Antigravity).

Clone this gist into your skills folder:

```bash
gh gist clone 200d26db9beebc42b6c81486c48cd4a1 ~/.claude/skills/write-like-me
```

For Codex or Antigravity, clone it into `~/.agents/skills/write-like-me` instead (or as well).

## Use

Put your writing in a folder, one piece per `.md` or `.txt` file. 20-40 pieces of 600+ words is ideal; 8 is the minimum. Then ask your agent:

> Use write-like-me on ~/my-writing. My name is Jane Doe and I write with Claude Opus 5.5.

It will check your setup, run each step, check the results between steps, and install the skill. A full run is a few hundred model calls on your own subscription and takes roughly 1-3 hours. If you hit a usage limit, re-run and it picks up where it stopped.

You can also run the script yourself:

```bash
python3 write_like_me.py prepare ~/my-writing --work ~/write-like-me/jane --name "Jane Doe"
python3 write_like_me.py briefs   --work ~/write-like-me/jane
python3 write_like_me.py baseline --work ~/write-like-me/jane
python3 write_like_me.py optimize --work ~/write-like-me/jane --writer claude:claude-opus-5-5
python3 write_like_me.py evaluate --work ~/write-like-me/jane --writer claude:claude-opus-5-5
python3 write_like_me.py export   --work ~/write-like-me/jane --writer claude:claude-opus-5-5 --install
```

Models are named `<cli>:<model>`: `claude:claude-opus-5-5`, `codex:gpt-6.1-sol`, `agy:default`. The judge and optimizer default to Claude Opus 5.5; pass `--judge` and `--optimizer` to `prepare` to use something else.

## How it works

1. **Split** your pieces into learn, tune and test sets.
2. **Briefs:** extract the substance of each piece (topic, thesis, outline, facts, your experiences) with none of the style.
3. **Baseline:** a model reads the learn set and writes a style guide in one shot. This is the bar to beat.
4. **Eval:** the writing model drafts a tuning piece from its brief with each guide. A blind judge sees your real piece and both drafts, in both orders, and picks the one closer to how you actually wrote it.
5. **Autoresearch:** each round, an optimizer reads the log and the judge's notes, makes one hypothesis, and rewrites the guide. Improvements are kept, everything else is reverted.
6. **Test:** the tuned guide against the baseline on pieces nothing was tuned on.

Feedback welcome. This is an early version that will be folded into [Compound Writing](https://github.com/EveryInc/compound-writing).
