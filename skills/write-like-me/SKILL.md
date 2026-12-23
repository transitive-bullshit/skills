---
name: write-like-me
description: Build a "write like <name>" skill from someone's own writing. Takes a folder of their pieces, writes a baseline style guide the normal way, builds a blind eval that checks drafts against their real writing, then runs autoresearch to tune the guide for a specific writing model (Claude, Codex/GPT or Antigravity/Gemini). Installs the result as a write-like-<name> skill. Use when someone says "write like me", "make a skill of my writing style", "clone my voice", "build my voice profile from my posts", or "tune a style guide for <model>".
disable-model-invocation: true
---

# Write like me

You turn a writer's corpus into a tested, model-specific style skill. All the work runs through `write_like_me.py`, which sits next to this file. It calls models through the headless CLIs the person already has (`claude`, `codex`, `agy`), on their own subscription, and caches every call in the work folder, so any step can be re-run to resume.

## Why it works this way

Asking a model to "read my posts and write a style guide" gives a guide that sounds right but barely changes the output. In the original experiment, a one-shot guide was no better than no guide at all, while guides tuned against a blind judge beat it on 75-97% of held-out posts. Tuning also turned out to be model-specific: a guide tuned for one model is not the best guide for another. So the script:

1. **Briefs.** Extracts a style-free brief from every piece: topic, audience, thesis, outline, facts, the author's experiences. The substance, none of the style.
2. **Baseline.** Has a model read the learning pieces and write the guide in one shot. This is the normal way, and it becomes the bar to beat.
3. **Eval metric.** For a tuning piece, the writing model drafts it from its brief twice, once with each guide. A blind judge sees the real piece and both drafts (labelled only A and B, in both orders to cancel position bias) and picks the one closer to how the author actually wrote it. Score = how often the candidate guide wins.
4. **Autoresearch.** A keep-or-revert loop: each round the optimizer reads the experiment log, the judge's notes on where drafts drift from the real writing, and two real pieces; states one hypothesis; rewrites the guide. Better scores are kept, the rest reverted.
5. **Held-out test.** The final guide against the baseline on pieces nothing was tuned on. This is the number to trust.

## Before you start, gather

Ask only for what you can't find out yourself:

- **The corpus:** a folder of the person's writing, one piece per `.md` or `.txt` file (subfolders are fine). Aim for 20-40 pieces of 600+ words; 8 is the minimum. Optional frontmatter (`title`, `date`, `publication`) is used if present. If their writing lives elsewhere (a blog, Substack export, Google Docs), help them get it into a folder first. Only use writing they wrote themselves, and leave out heavily co-written or ghostwritten pieces.
- **Their name** as it should appear in the skill (`write-like-jane-doe`).
- **The writing model** the skill is for: the model they'll actually draft with. Check which CLIs are installed and logged in (`claude --version`, `codex --version`, `agy --version`) and suggest one. Model specs look like `claude:claude-opus-5-5`, `codex:gpt-6.1-sol`, `agy:default` (default = that CLI's default model).
- **Judge and optimizer:** default to `claude:claude-opus-5-5`. If they don't have Claude Code, use the strongest model their CLI offers for both. Use the same judge for every run you want to compare.

Tell them the cost up front: everything runs on their subscriptions, nothing is billed per token by the script, but a full run is a few hundred model calls and takes roughly 1-3 hours. Calls run in parallel batches (`--workers`, default 4); raise it if the writer's plan allows more concurrent requests. A usage limit stops a step cleanly; re-running it resumes.

## Run it

Use the script in this skill's folder (written below as `$SKILL_DIR`) and a work folder outside the corpus, e.g. `~/write-like-me/<slug>`. Run the long steps (`briefs`, `optimize`, `evaluate`) in the background and report progress as rounds finish, rather than blocking.

```bash
python3 "$SKILL_DIR/write_like_me.py" prepare ~/my-writing --work ~/write-like-me/jane --name "Jane Doe"
python3 "$SKILL_DIR/write_like_me.py" briefs   --work ~/write-like-me/jane
python3 "$SKILL_DIR/write_like_me.py" baseline --work ~/write-like-me/jane
python3 "$SKILL_DIR/write_like_me.py" optimize --work ~/write-like-me/jane --writer claude:claude-opus-5-5
python3 "$SKILL_DIR/write_like_me.py" evaluate --work ~/write-like-me/jane --writer claude:claude-opus-5-5
python3 "$SKILL_DIR/write_like_me.py" export   --work ~/write-like-me/jane --writer claude:claude-opus-5-5 --install
```

Useful options: `prepare --judge/--optimizer/--brief-model/--workers/--test/--tune`, `optimize --rounds 10 --patience 4`, `evaluate --vs-none`, `export --force`. `status --work ...` shows where things stand.

Between steps, check the work rather than just running the next command:

- **After `prepare`:** confirm the piece count and split look right. If many files were skipped for length, ask whether the word limits should change.
- **After `briefs`:** open two or three files in `briefs/` and check they carry the substance without the author's phrasing. A brief that copies whole sentences leaks style and makes the eval too easy.
- **After `baseline`:** skim `baseline_skill.md` so you can tell the person what changed later.
- **During `optimize`:** each round prints the score and the hypothesis. Scores are against the baseline, so 0.5 means "no better". `runs/<writer>/results.tsv` is the log.
- **After `evaluate`:** this is the real result. Above 60% against the baseline on 8+ pieces is a clear win. Near 50% means tuning didn't generalise: suggest more pieces, more rounds, or a different writing model, and say so plainly rather than overselling.

For another writing model, run `optimize`, `evaluate` and `export` again with a different `--writer`. Briefs and the baseline are shared. Each model gets its own run folder; the installed skill is whichever one was exported last.

## What it produces

- `out/write-like-<slug>/SKILL.md`: the tuned guide wrapped as a skill. `--install` copies it to `~/.claude/skills/` (Claude Code), `~/.agents/skills/` (Codex and other agents that read the shared folder) and, if Antigravity is set up, `~/.gemini/antigravity/skills/`.
- `runs/<writer>/`: every round's guide, the log, and `eval.json` with the held-out results per piece.

## When you report back

Give the held-out result first (tuned guide vs. baseline, wins/losses/splits on N pieces) and which model it was tuned for. Then two or three of the biggest differences between the baseline and the tuned guide, quoted briefly. Then where the skill was installed and how to use it ("ask for a draft and mention write-like-<slug>, or just say 'write this like me'"). Mention that it is tuned for one model: it will still help with others, but re-running `optimize` for the model they actually use gives a better result.
