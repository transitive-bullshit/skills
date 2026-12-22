#!/usr/bin/env python3
"""write-like-me: build a "write like <name>" skill from a writing corpus.

The method from Mike Taylor's skill-optimization experiment, packaged:

  1. prepare   load the corpus and split it into learn / tune / test posts
  2. briefs    extract a style-free brief from every post (the substance, none of the style)
  3. baseline  a model reads the learn posts and writes the skill in one shot (the normal way)
  4. optimize  autoresearch: a keep-or-revert loop that rewrites the skill, scored by a blind
               judge that sees the real post plus two drafts written from its brief and picks
               the draft closer to the real post (the eval metric)
  5. evaluate  the tuned skill against the baseline on held-out test posts nobody tuned on
  6. export    write the write-like-<name> skill and install it for Claude Code, Codex and
               Antigravity

Every model call goes through a headless CLI on your own subscription: `claude`, `codex` or
`agy`. A model is named "<cli>:<model>", e.g. claude:claude-opus-5-5, codex:gpt-6.1-sol,
agy:default ("default" uses the CLI's default model; "@high" after a Claude model sets effort).

Every call is cached in <work>/cache, so re-running any step after an interruption or a usage
limit picks up where it stopped. Python 3.9+, standard library only.
"""

import argparse
import concurrent.futures as cf
import datetime as dt
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

# ---------------------------------------------------------------- prompts

BRIEF_SPEC = """# Brief extraction spec

A brief is everything a competent writer would need to reconstruct the **substance** of a post,
with none of its **style**. Given the same brief, a skill should make a model write like the
author, so the brief must carry every idea, fact, example and structural beat, and nothing about
how the author phrases or frames them.

Write one JSON object, exactly these keys:

{
  "topic": "One neutral sentence: what the post is about.",
  "audience": "Who the post is for, in a few words.",
  "thesis": "The core claim or takeaway, stated flatly in one or two sentences.",
  "outline": ["Ordered beats of the post, one string per section or major move, each listing the substantive points made in it as terse neutral notes."],
  "facts": ["Every specific fact, number, study, product, tool, company, person or source the post cites, with enough detail to reuse it accurately."],
  "author_experiences": ["First-person facts the author draws on (jobs, companies, projects, anecdotes, results), stated as plain facts."],
  "artifacts": ["Any prompts, code, tables, templates, charts or images the post includes, described by what they contain."],
  "format": {"approx_words": 0, "uses_headings": true, "uses_lists": false, "includes_code_or_prompts": false}
}

Rules:
1. Substance, completely. Someone holding only the brief should be able to make every point the
   post makes, in the same order, with the same evidence. Err toward more facts, not fewer.
2. No style. Do not copy phrasing: no verbatim run longer than five words, except proper names,
   titles, numbers and technical terms. Do not describe tone, voice, humor or rhythm.
3. No rhetorical devices. Leave out the hook, jokes, asides, metaphors, coined phrases, rhetorical
   questions and the closing flourish. If an anecdote or analogy is part of the argument, keep it
   as a neutral fact in outline or author_experiences, not as a line of prose.
4. Neutral register. Flat, telegraphic notes, not sentences that sound like the author.
5. No title. Headlines are style; topic describes the subject.
6. Ignore leftover boilerplate (newsletter plugs, calls to action, image captions) unless the post
   is about that thing."""

SKILL_CONTRACT = """The skill is a writing guide used as the system prompt for a language model.
The model then receives a brief (publication, date, target length, topic, audience, thesis, an
ordered outline, facts, the author's experiences, and artifacts) and must write the complete
piece described by the brief. The brief carries the substance but deliberately none of the style,
so the skill must supply everything about *how* {name} writes: voice, structure, openings,
pacing, sentence and paragraph habits, formatting, how evidence and personal experience are
introduced, and how this shifts across publications and formats. The goal is a piece that reads
as if {name} wrote it."""

BASELINE_PROMPT = """Below are {n} pieces written by {name}. Study them and write a skill that makes a
language model write like {name}.

How the skill will be used:
{contract}

Here is an example of the kind of brief the model will receive (for a different piece):

{example_brief}

Write the complete skill now: a single Markdown document, addressed to the model, that will be
used verbatim as its system prompt. Output only the skill.

{posts}"""

WRITE_INSTRUCTION = ("Write the complete piece described in the brief below. "
                     "Output only the body in Markdown, with no title and no commentary.\n\n")

JUDGE_CRITERIA = """Decide which draft is closer to the reference post, meaning it reads more like the
same author wrote it. Both drafts were written from the same content brief, so do not reward a
draft for covering more facts. Compare authorship: voice and tone, how the piece opens and closes,
structure and pacing, paragraph and sentence habits, word choice, formatting (headings, lists,
bold, code), how evidence, sources and personal experience are introduced, and how much the draft
sounds like generic AI prose versus this particular writer."""

JUDGE_PROMPT = """You are judging writing style against a reference.

{criteria}

<reference_post>
{gold}
</reference_post>

<draft_A>
{a}
</draft_A>

<draft_B>
{b}
</draft_B>

Reply with only a JSON object. In the two notes, refer to the draft as "this draft", never by its
letter, and quote the reference where it helps:
{{"A_vs_reference": "the most important ways draft A differs from the reference's style",
  "B_vs_reference": "the most important ways draft B differs from the reference's style",
  "closer": "A" or "B"}}"""

PROGRAM = """You are an autonomous researcher improving a writing skill. You run one experiment per
turn: form a hypothesis about what would make the writing model sound more like {name}, edit the
skill to test it, and the harness evaluates it. If the score beats the current best it is kept;
otherwise it is reverted. Aim for the highest score you can.

About the skill:
{contract}

About the writing model: the skill will be used by {writer}. Tune the skill for how this
particular model writes: correct its defaults, not a generic model's.

About the score: each tuning brief is written with your skill, and a blind judge compares the
draft with the real piece {name} wrote and with a fixed comparison draft. The score is the
fraction of briefs where your draft is judged closer to the real piece (0.5 on a split decision).
The judge's notes say how your drafts differ from the real pieces. Use them, but look for general
patterns rather than patching individual pieces.

Guidelines: change one idea at a time when you can, so the log teaches you something.
Simplifications that keep the score are good. If recent experiments failed, try a different
direction rather than small variations."""

TURN = """## Experiment log (results.tsv)
{log}

## Current best skill (score {best_score:.3f})
<skill>
{best_skill}
</skill>

## Judge notes on the current best skill's drafts (lowest-scoring first)
{notes}
{last_attempt}
## Real pieces from the learning set, for study
{study}

Propose the next experiment. Reply in exactly this format:
<hypothesis>one or two sentences</hypothesis>
<skill>
the complete new skill
</skill>"""

# ---------------------------------------------------------------- model calls

CALLS = {"live": 0, "cached": 0}
_lock = threading.Lock()


class UsageLimit(RuntimeError):
    pass


class Models:
    """Headless claude / codex / agy calls with a disk cache."""

    def __init__(self, work):
        self.cache = work / "cache"
        self.cache.mkdir(parents=True, exist_ok=True)
        self.sandbox = work / "sandbox"  # empty cwd, so no project files, skills or memory leak in
        self.sandbox.mkdir(parents=True, exist_ok=True)

    def chat(self, spec, user, system="", sample=0):
        key = hashlib.sha256(json.dumps([spec, system, user, sample]).encode()).hexdigest()[:32]
        path = self.cache / f"{key}.json"
        if path.exists():
            with _lock:
                CALLS["cached"] += 1
            return json.loads(path.read_text())["text"]
        backend, _, model = spec.partition(":")
        fn = {"claude": self._claude, "codex": self._codex, "agy": self._agy}.get(backend)
        if not fn:
            sys.exit(f"Unknown model {spec!r}: use claude:<model>, codex:<model> or agy:<model>")
        text = fn(model, system, user)
        path.write_text(json.dumps({"spec": spec, "text": text}))
        with _lock:
            CALLS["live"] += 1
        return text

    def _claude(self, model, system, user, attempts=5):
        model, _, effort = model.partition("@")
        cmd = ["claude", "-p", "--system-prompt", system or "You are a careful writer and editor.",
               "--tools", "", "--setting-sources", "", "--strict-mcp-config", "--output-format", "json"]
        if model and model != "default":
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", effort]
        last = ""
        for i in range(attempts):
            try:
                r = subprocess.run(cmd, input=user, capture_output=True, text=True, cwd=self.sandbox, timeout=3600)
            except subprocess.TimeoutExpired:
                last = "timed out"
                continue
            try:
                d = json.loads(r.stdout)
            except json.JSONDecodeError:
                d = {"is_error": True, "result": (r.stdout or r.stderr)[-400:]}
            if not d.get("is_error") and d.get("result"):
                return d["result"]
            last = str(d.get("result", ""))[:400]
            if re.search(r"usage limit|limit reached|out of extra usage|session limit|hit your .*limit", last, re.I):
                raise UsageLimit(f"Claude usage limit: {last}")
            time.sleep(min(120, 2 ** i * 10))
        raise RuntimeError(f"claude -p failed: {last}")

    def _codex_home(self):
        # A clean CODEX_HOME: no AGENTS.md, memories or skills, just a link to the login.
        home = self.sandbox / "codex_home"
        with _lock:  # parallel workers share one home; set it up once
            home.mkdir(exist_ok=True)
            auth = home / "auth.json"
            real = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "auth.json"
            if not auth.is_symlink() and real.exists():
                auth.symlink_to(real)
            if not (home / "config.toml").exists():
                (home / "config.toml").write_text("notify = []\n")
        return home

    def _codex(self, model, system, user, attempts=4):
        prompt = ((f"Follow this guide exactly:\n\n<guide>\n{system}\n</guide>\n\n" if system else "")
                  + user + "\n\nDo not run any commands or read any files. Reply with the answer only.")
        cmd = ["codex", "exec", "--skip-git-repo-check", "-s", "read-only", "--ephemeral", "-c", "notify=[]"]
        if model and model != "default":
            cmd += ["-m", model]
        last = ""
        for i in range(attempts):
            with tempfile.NamedTemporaryFile("r", suffix=".txt", dir=self.sandbox) as out:
                r = subprocess.run(cmd + ["-o", out.name, "-"], input=prompt, capture_output=True, text=True,
                                   cwd=self.sandbox, timeout=1800, env={**os.environ, "CODEX_HOME": str(self._codex_home())})
                text = out.read().strip()
            if text:
                return text
            last = (r.stdout + r.stderr)[-400:]
            if re.search(r"usage limit|rate limit", last, re.I):
                raise UsageLimit(f"Codex usage limit: {last}")
            time.sleep(min(120, 2 ** i * 10))
        raise RuntimeError(f"codex exec failed: {last}")

    def _agy(self, model, system, user, attempts=4):
        prompt = ((f"Follow this guide exactly:\n\n<guide>\n{system}\n</guide>\n\n" if system else "")
                  + user + "\n\nDo not use any tools or read any files. Reply with the answer only.")
        cmd = ["agy", "-p", prompt, "--output-format", "json", "--disable-slash-commands"]
        if model and model != "default":
            cmd += ["--model", model]
        last = ""
        for i in range(attempts):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, cwd=self.sandbox, timeout=3600)
                out = json.loads(r.stdout)
                if out.get("status") == "SUCCESS" and out.get("response", "").strip():
                    return out["response"].strip()
                last = str(out)[:400]
            except subprocess.TimeoutExpired:
                last = "timed out"
            except (json.JSONDecodeError, ValueError):
                last = (r.stdout + r.stderr)[-400:]
            if re.search(r"quota|rate limit|resource exhausted|limit reached", last, re.I) and i == attempts - 1:
                raise UsageLimit(f"Antigravity usage limit: {last}")
            time.sleep(min(120, 2 ** i * 10))
        raise RuntimeError(f"agy failed: {last}")


def pmap(fn, items, workers):
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(fn, items))


def workers_for(cfg, *specs):
    return cfg["workers"]


# ---------------------------------------------------------------- work dir

def slugify(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "writer"


def load_cfg(work):
    p = work / "config.json"
    if not p.exists():
        sys.exit(f"{work} has no config.json: run `prepare` first.")
    return json.loads(p.read_text())


def save_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=1))


def posts(work, split=None, need_brief=True):
    out = []
    for row in json.loads((work / "manifest.json").read_text()):
        if split and row["split"] != split:
            continue
        bp = work / "briefs" / f"{row['id']}.json"
        if need_brief and not bp.exists():
            continue
        out.append({**row, "gold": (work / "posts" / f"{row['id']}.md").read_text(),
                    "brief": json.loads(bp.read_text()) if bp.exists() else None})
    return out


def render_brief(p):
    b, fmt = p["brief"], p["brief"].get("format", {})

    def bullets(items):
        return "\n".join(f"- {x}" for x in items) if items else "- (none)"

    head = ""
    if p.get("publication"):
        head += f"**Publication:** {p['publication']}\n"
    if p.get("date"):
        head += f"**Date:** {p['date']}\n"
    return f"""# Brief

{head}**Target length:** about {fmt.get('approx_words', p['words'])} words
**Format:** {'uses section headings' if fmt.get('uses_headings') else 'no section headings'}; {'uses lists' if fmt.get('uses_lists') else 'mostly prose'}; {'includes code or prompts' if fmt.get('includes_code_or_prompts') else 'no code'}

**Topic:** {b.get('topic', '')}
**Audience:** {b.get('audience', '')}
**Thesis:** {b.get('thesis', '')}

## Outline (in order)
{bullets(b.get('outline', []))}

## Facts, sources and examples to use
{bullets(b.get('facts', []))}

## Author's own experience to draw on
{bullets(b.get('author_experiences', []))}

## Artifacts to include (prompts, code, tables, images)
{bullets(b.get('artifacts', []))}
"""


def write(models, skill, p, writer, sample=0):
    return models.chat(writer, WRITE_INSTRUCTION + render_brief(p), system=skill, sample=sample)


# ---------------------------------------------------------------- judge (the eval metric)

def _parse_judge(text):
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError(f"judge returned no JSON: {text[:200]}")
    try:
        out = {k.strip(): v for k, v in json.loads(m.group(0)).items()}
    except json.JSONDecodeError:
        body = m.group(0)  # notes quote the reference and sometimes break the JSON
        closer = re.search(r'"\s*closer\s*"\s*:\s*"?([AB])', body)
        out = {"closer": closer.group(1) if closer else ""}
        for key, nxt in (("A_vs_reference", "B_vs_reference"), ("B_vs_reference", "closer")):
            n = re.search(rf'"\s*{key}\s*"\s*:\s*"(.*?)"\s*,\s*"\s*{nxt}\s*"', body, re.S)
            out[key] = n.group(1) if n else ""
    closer = str(out.get("closer", "")).strip().upper()[:1]
    if closer not in ("A", "B"):
        raise ValueError(f"judge gave no verdict: {text[:200]}")
    return closer, out.get("A_vs_reference", ""), out.get("B_vs_reference", "")


def compare(models, judge, gold, a, b):
    prompt = JUDGE_PROMPT.format(criteria=JUDGE_CRITERIA, gold=gold, a=a, b=b)
    for attempt in range(3):
        try:
            return _parse_judge(models.chat(judge, prompt, sample=attempt))
        except ValueError:
            continue
    return "A" if random.random() < 0.5 else "B", "", ""


def triad(models, judge, gold, candidate, opponent):
    """Judge both orderings to cancel position bias. Returns score in [0, 1] and notes."""
    c1, na, _ = compare(models, judge, gold, candidate, opponent)
    c2, _, nb = compare(models, judge, gold, opponent, candidate)
    votes = [c1 == "A", c2 == "B"]
    score = sum(votes) / 2
    verdict = {1.0: "closer to the real piece than the comparison draft",
               0.0: "further from the real piece than the comparison draft",
               0.5: "split: the two orderings disagreed"}[score]
    notes = " ".join(n for n in (na, nb) if n)
    return score, f"Judged {verdict}." + (f" How this draft differs from the real piece: {notes}" if notes else "")


def score_skill(models, cfg, skill, opponent_skill, items, writer):
    """Write each item with both skills and judge them. Opponent drafts are cached, so a fixed
    opponent costs nothing after the first round."""
    def one(p):
        mine = write(models, skill, p, writer)
        theirs = write(models, opponent_skill, p, writer)
        s, fb = triad(models, cfg["judge"], p["gold"], mine, theirs)
        return {"id": p["id"], "score": s, "feedback": fb}
    return pmap(one, items, workers_for(cfg, writer, cfg["judge"]))


def mean(results):
    return sum(r["score"] for r in results) / len(results) if results else 0.0


# ---------------------------------------------------------------- steps

def read_corpus(path):
    files = [path] if path.is_file() else sorted(
        f for f in path.rglob("*") if f.suffix.lower() in (".md", ".markdown", ".txt") and f.is_file())
    out = []
    for f in files:
        text = f.read_text(errors="ignore")
        meta = {}
        fm = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
        if fm:
            for line in fm.group(1).splitlines():
                k, _, v = line.partition(":")
                if v.strip():
                    meta[k.strip().lower()] = v.strip().strip("'\"")
            text = text[fm.end():]
        text = text.strip()
        out.append({"file": str(f), "text": text, "meta": meta, "words": len(text.split())})
    return out


def cmd_prepare(a):
    work = Path(a.work).expanduser()
    corpus = read_corpus(Path(a.corpus).expanduser())
    kept = [c for c in corpus if a.min_words <= c["words"] <= a.max_words]
    print(f"Found {len(corpus)} files; {len(kept)} are {a.min_words}-{a.max_words} words.")
    if len(kept) < 8:
        sys.exit("Need at least 8 pieces of writing (ideally 20+) to tune and test fairly.")
    n = len(kept)
    test = a.test if a.test is not None else min(10, max(3, round(n * 0.3)))
    tune = a.tune if a.tune is not None else min(8, max(3, round(n * 0.25)))
    if n - test - tune < 2:
        sys.exit(f"{n} pieces is too few for {test} test + {tune} tune; pass smaller --test/--tune.")
    rng = random.Random(a.seed)
    rng.shuffle(kept)
    (work / "posts").mkdir(parents=True, exist_ok=True)
    manifest, seen = [], set()
    for i, c in enumerate(kept):
        base = slugify(c["meta"].get("title") or Path(c["file"]).stem)[:60]
        pid = base if base not in seen else f"{base}-{i}"
        seen.add(pid)
        split = "test" if i < test else "tune" if i < test + tune else "learn"
        (work / "posts" / f"{pid}.md").write_text(c["text"])
        manifest.append({"id": pid, "file": c["file"], "words": c["words"], "split": split,
                         "publication": c["meta"].get("publication") or c["meta"].get("source") or a.publication or "",
                         "date": c["meta"].get("date", "")})
    save_json(work / "manifest.json", manifest)
    cfg = {"name": a.name, "slug": slugify(a.name), "judge": a.judge, "optimizer": a.optimizer,
           "brief_model": a.brief_model, "workers": a.workers, "created": dt.date.today().isoformat()}
    save_json(work / "config.json", cfg)
    print(f"Split: {n - test - tune} learn / {tune} tune / {test} test. Work dir: {work}")


def cmd_briefs(a):
    work = Path(a.work).expanduser()
    cfg, models = load_cfg(work), Models(work)
    todo = [p for p in posts(work, need_brief=False) if not p["brief"]]
    print(f"Extracting {len(todo)} briefs with {cfg['brief_model']}...")

    def one(p):
        prompt = (f"{BRIEF_SPEC}\n\nApproximate word count: {p['words']}\n\n<post>\n{p['gold']}\n</post>\n\n"
                  "Return only the JSON object.")
        for attempt in range(3):
            text = models.chat(cfg["brief_model"], prompt, sample=attempt)
            m = re.search(r"\{.*\}", text, re.S)
            try:
                brief = json.loads(m.group(0))
                save_json(work / "briefs" / f"{p['id']}.json", brief)
                return True
            except (AttributeError, json.JSONDecodeError):
                continue
        print(f"  could not extract a brief for {p['id']}; it will be skipped")
        return False

    pmap(one, todo, workers_for(cfg, cfg["brief_model"]))
    print(f"Briefs ready: {len(posts(work))} of {len(posts(work, need_brief=False))}.")


def cmd_baseline(a):
    work = Path(a.work).expanduser()
    cfg, models = load_cfg(work), Models(work)
    learn = posts(work, "learn")
    if not learn:
        sys.exit("No learn posts with briefs: run `briefs` first.")
    rng = random.Random(0)
    picked, words = [], 0
    for p in sorted(learn, key=lambda p: rng.random()):
        if words + p["words"] > a.max_words and picked:
            break
        picked.append(p)
        words += p["words"]
    body = "\n\n".join(
        f'<piece{(" publication=" + json.dumps(p["publication"])) if p["publication"] else ""}'
        f'{(" date=" + json.dumps(p["date"])) if p["date"] else ""}>\n{p["gold"]}\n</piece>'
        for p in sorted(picked, key=lambda p: p["date"] or ""))
    prompt = BASELINE_PROMPT.format(n=len(picked), name=cfg["name"], contract=SKILL_CONTRACT.format(name=cfg["name"]),
                                    example_brief=render_brief(picked[0]), posts=body)
    skill = models.chat(cfg["optimizer"], prompt)
    (work / "baseline_skill.md").write_text(skill.strip() + "\n")
    print(f"Baseline skill written from {len(picked)} pieces ({words:,} words): {work / 'baseline_skill.md'}")


def run_dir(work, writer):
    return work / "runs" / slugify(writer)


def cmd_optimize(a):
    work = Path(a.work).expanduser()
    cfg, models = load_cfg(work), Models(work)
    writer = a.writer
    base = (work / "baseline_skill.md")
    if not base.exists():
        sys.exit("Run `baseline` first.")
    baseline = base.read_text()
    tune, study_pool = posts(work, "tune"), posts(work, "learn")
    d = run_dir(work, writer)
    d.mkdir(parents=True, exist_ok=True)
    hist_path = d / "history.json"
    history = json.loads(hist_path.read_text()) if hist_path.exists() else []
    contract = SKILL_CONTRACT.format(name=cfg["name"])

    def notes(results, limit=8):
        return "\n".join(f"- [{r['id']}] score {r['score']:.2f}: {r['feedback']}"
                         for r in sorted(results, key=lambda r: r["score"])[:limit])

    def log():
        return "\n".join(["round\tscore\tstatus\thypothesis"] +
                         [f"{h['round']}\t{h['score']:.3f}\t{h['status']}\t{h['hypothesis']}" for h in history])

    def save():
        save_json(hist_path, history)
        (d / "results.tsv").write_text(log() + "\n")
        (d / "best_skill.md").write_text(history[-1]["best_skill"])

    # The baseline is both the seed and the fixed opponent: a stationary metric, and every score
    # reads as "how often this skill beats the one-shot skill".
    if not history:
        print(f"Scoring the baseline on {len(tune)} tuning pieces with {writer}...")
        r0 = score_skill(models, cfg, baseline, baseline, tune, writer)
        history.append({"round": 0, "score": mean(r0), "best_score": mean(r0), "status": "seed",
                        "hypothesis": "one-shot baseline skill", "skill": baseline, "best_skill": baseline})
        save()
    best = history[-1]["best_skill"]
    best_score = history[-1]["best_score"]
    best_results = score_skill(models, cfg, best, baseline, tune, writer)  # cached
    last_attempt, stale = "", 0
    for h in reversed(history[1:]):
        if h["status"] == "keep":
            break
        stale += 1
    rng = random.Random(len(history))
    print(f"Autoresearch for {writer}: starting at round {len(history)}, best {best_score:.3f}")
    for r in range(len(history), a.rounds + 1):
        if best_score >= 1.0 or stale >= a.patience:
            print(f"Stopping: {'perfect score' if best_score >= 1.0 else f'{stale} rounds without improvement'}.")
            break
        study = rng.sample(study_pool, min(2, len(study_pool)))
        prompt = PROGRAM.format(name=cfg["name"], contract=contract, writer=writer) + "\n\n" + TURN.format(
            log=log(), best_score=best_score, best_skill=best, notes=notes(best_results), last_attempt=last_attempt,
            study="\n\n".join(f"<brief>\n{render_brief(p)}\n</brief>\n<real_piece>\n{p['gold']}\n</real_piece>"
                              for p in study))
        reply = models.chat(cfg["optimizer"], prompt, sample=r)
        m_skill = re.search(r"<skill>\s*(.*?)\s*</skill>", reply, re.S)
        if not m_skill:
            print(f"  round {r}: the optimizer returned no <skill>; skipping")
            continue
        m_hyp = re.search(r"<hypothesis>(.*?)</hypothesis>", reply, re.S)
        hyp = re.sub(r"\s+", " ", m_hyp.group(1)).strip() if m_hyp else ""
        skill = m_skill.group(1)
        results = score_skill(models, cfg, skill, baseline, tune, writer)
        score = mean(results)
        kept = score > best_score
        stale = 0 if kept else stale + 1
        if kept:
            best, best_score, best_results, last_attempt = skill, score, results, ""
        else:
            last_attempt = (f"\n## Last experiment (reverted, score {score:.3f})\nHypothesis: {hyp}\n"
                            f"Judge notes on its drafts:\n{notes(results, 4)}\n")
        history.append({"round": r, "score": score, "best_score": best_score,
                        "status": "keep" if kept else "discard", "hypothesis": hyp, "skill": skill, "best_skill": best})
        (d / f"round_{r:02d}.md").write_text(skill)
        save()
        print(f"  round {r}: {score:.3f} ({'keep' if kept else 'discard'}), best {best_score:.3f} | {hyp[:90]}")
    print(f"Best skill: {d / 'best_skill.md'} (tuning score {best_score:.3f} vs baseline)")


def cmd_evaluate(a):
    work = Path(a.work).expanduser()
    cfg, models = load_cfg(work), Models(work)
    d = run_dir(work, a.writer)
    if not (d / "best_skill.md").exists():
        sys.exit("Run `optimize` for this writer first.")
    tuned, baseline = (d / "best_skill.md").read_text(), (work / "baseline_skill.md").read_text()
    test = posts(work, "test")
    print(f"Held-out test: {len(test)} pieces, writer {a.writer}, judge {cfg['judge']}")
    out = {"writer": a.writer, "judge": cfg["judge"], "n": len(test), "date": dt.date.today().isoformat()}
    vs = [("baseline", baseline)] + ([("no skill", "")] if a.vs_none else [])
    for label, opp in vs:
        res = score_skill(models, cfg, tuned, opp, test, a.writer)
        wins = sum(1 for r in res if r["score"] == 1.0)
        losses = sum(1 for r in res if r["score"] == 0.0)
        out[label] = {"score": mean(res), "wins": wins, "losses": losses, "splits": len(res) - wins - losses,
                      "per_piece": res}
        print(f"  tuned vs {label}: {mean(res):.0%} (won {wins}, lost {losses}, split {len(res) - wins - losses})")
    save_json(d / "eval.json", out)


def frontmatter_description(name):
    return (f"Write, rewrite or edit in {name}'s voice. Use when asked to draft, redraft or edit a piece as "
            f"{name}, to \"write like {name.split()[0]}\", or to make a draft sound like {name}.")


def cmd_export(a):
    work = Path(a.work).expanduser()
    cfg = load_cfg(work)
    d = run_dir(work, a.writer)
    guide = (d / "best_skill.md").read_text().strip()
    ev = json.loads((d / "eval.json").read_text()) if (d / "eval.json").exists() else None
    name, skill_name = cfg["name"], f"write-like-{cfg['slug']}"
    proof = ""
    if ev and "baseline" in ev:
        proof = (f" On {ev['n']} held-out pieces it was tuned on none of, drafts written with it were judged closer "
                 f"to {name}'s real writing than drafts from a one-shot guide {ev['baseline']['score']:.0%} of the time.")
    hist = json.loads((d / "history.json").read_text())
    skill_md = f"""---
name: {skill_name}
description: {frontmatter_description(name)}
---

# Write like {name}

Built by write-like-me on {dt.date.today().isoformat()} from {len(json.loads((work / 'manifest.json').read_text()))} pieces of {name}'s writing, tuned for **{a.writer}** over {len(hist) - 1} autoresearch round{'s' if len(hist) != 2 else ''}.{proof} It works with other models too, but that is the one it was tuned for.

## How to use this guide

1. **Get the substance first.** The guide supplies the style; it assumes you already have the substance: the topic, who it is for, the main point, an outline, the facts and sources, and any of {name}'s own experiences to draw on. Pull these from what the user gave you. Ask for what is missing rather than inventing it, and never make up personal experiences, numbers or quotes.
2. **Write the whole piece** following the guide below, as if the substance were the brief it describes.
3. **For edits or rewrites,** keep the substance of the draft you were given and change how it is written.

---

{guide}
"""
    out = work / "out"
    sk = out / skill_name
    sk.mkdir(parents=True, exist_ok=True)
    (sk / "SKILL.md").write_text(skill_md)
    if a.keep_baseline:
        shutil.copy(work / "baseline_skill.md", sk / "reference-baseline.md")
    print(f"Skill: {sk / 'SKILL.md'}")


    if a.install:
        targets = [Path.home() / ".claude" / "skills", Path.home() / ".agents" / "skills"]
        if (Path.home() / ".gemini" / "antigravity").exists():
            targets.append(Path.home() / ".gemini" / "antigravity" / "skills")
        for t in targets:
            dest = t / skill_name
            if dest.exists() and not a.force:
                print(f"  {dest} exists; pass --force to overwrite")
                continue
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "SKILL.md").write_text(skill_md)
            print(f"  installed {dest}")


def cmd_status(a):
    work = Path(a.work).expanduser()
    cfg = load_cfg(work)
    m = json.loads((work / "manifest.json").read_text())
    nb = len(list((work / "briefs").glob("*.json"))) if (work / "briefs").exists() else 0
    print(f"{cfg['name']}: {len(m)} pieces, {nb} briefs, baseline {'yes' if (work / 'baseline_skill.md').exists() else 'no'}")
    for d in sorted((work / "runs").glob("*")) if (work / "runs").exists() else []:
        h = json.loads((d / "history.json").read_text()) if (d / "history.json").exists() else []
        ev = json.loads((d / "eval.json").read_text()) if (d / "eval.json").exists() else {}
        line = f"  {d.name}: {len(h) - 1} rounds, tuning best {h[-1]['best_score']:.3f}" if h else f"  {d.name}: no rounds"
        if "baseline" in ev:
            line += f", held-out vs baseline {ev['baseline']['score']:.0%}"
        print(line)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("prepare", help="load a corpus and split it")
    p.add_argument("corpus", help="folder of .md/.txt files (one piece each), searched recursively")
    p.add_argument("--work", required=True, help="work folder for this run")
    p.add_argument("--name", required=True, help="the writer's name, e.g. 'Jane Doe'")
    p.add_argument("--publication", default="", help="default publication for pieces without frontmatter")
    p.add_argument("--judge", default="claude:claude-opus-5-5")
    p.add_argument("--optimizer", default="claude:claude-opus-5-5", help="writes the baseline and proposes edits")
    p.add_argument("--brief-model", default="claude:claude-sonnet-5-5")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--test", type=int)
    p.add_argument("--tune", type=int)
    p.add_argument("--min-words", type=int, default=300)
    p.add_argument("--max-words", type=int, default=8000)
    p.add_argument("--seed", type=int, default=0)
    p.set_defaults(fn=cmd_prepare)

    for name, fn, hlp in (("briefs", cmd_briefs, "extract style-free briefs"),
                          ("baseline", cmd_baseline, "write the one-shot baseline skill"),
                          ("status", cmd_status, "show progress")):
        p = sub.add_parser(name, help=hlp)
        p.add_argument("--work", required=True)
        if name == "baseline":
            p.add_argument("--max-words", type=int, default=60000, help="cap on corpus words shown to the model")
        p.set_defaults(fn=fn)

    p = sub.add_parser("optimize", help="autoresearch the skill for one writing model")
    p.add_argument("--work", required=True)
    p.add_argument("--writer", required=True, help="the model the skill is tuned for, e.g. claude:claude-opus-5-5")
    p.add_argument("--rounds", type=int, default=10)
    p.add_argument("--patience", type=int, default=4, help="stop after this many rounds without improvement")
    p.set_defaults(fn=cmd_optimize)

    p = sub.add_parser("evaluate", help="score the tuned skill on held-out pieces")
    p.add_argument("--work", required=True)
    p.add_argument("--writer", required=True)
    p.add_argument("--vs-none", action="store_true", help="also compare against no skill at all")
    p.set_defaults(fn=cmd_evaluate)

    p = sub.add_parser("export", help="write the skill and optionally install it")
    p.add_argument("--work", required=True)
    p.add_argument("--writer", required=True)
    p.add_argument("--install", action="store_true", help="install into ~/.claude/skills, ~/.agents/skills and Antigravity")
    p.add_argument("--force", action="store_true")
    p.add_argument("--keep-baseline", action="store_true", help="ship the baseline skill alongside for reference")
    p.set_defaults(fn=cmd_export)

    a = ap.parse_args()
    sys.stdout.reconfigure(line_buffering=True)  # progress shows up when run in the background
    t = time.time()
    try:
        a.fn(a)
    except UsageLimit as e:
        print(f"\nStopped: {e}\nEverything finished so far is saved. Re-run the same command later to resume.")
        sys.exit(2)
    finally:
        print(f"[{CALLS['live']} model calls, {CALLS['cached']} from cache, {time.time() - t:.0f}s]")


if __name__ == "__main__":
    main()
