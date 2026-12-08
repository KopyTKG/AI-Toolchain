---
name: mentor
description: Build full, linked code documentation for any app - a page per source file with what it does, why it exists, how to use it and how it is implemented, plus a dependency graph (uses / used by) and folder indexes that humans and agents can walk. Runs six phases on its own (net, struct, analyze, crawl, write, link) with subagents and resumes where it stopped; asks the dev only when unsure. Use for "/mentor [path]", "document this app", "write docs for the codebase", "update the code docs".
---

# mentor

Usage: `/mentor [path] [--phase net|struct|analyze|crawl|write|link] [--redo]`
- `/mentor` - document the whole repo, or continue where the last run stopped; pages whose source changed are redone.
- `/mentor PATH` - only files under PATH (a folder or a module). The graph always covers the whole repo, so links stay complete.
- `--phase X` - run only that phase (for debugging or a partial refresh).
- `--redo` - set the pages in scope back to `STUB` (their text is kept and rewritten) and run all phases.

Runs **all phases in order without stopping**, except for the questions described under "Asking the dev".

## First

1. Find the toolchain folder (`<toolchain>` below). Try in order and take the first that contains `Task.md`: `toolchain_dir` in the repo's `project.md`; the env var `AI_TOOLCHAIN_DIR`; the folder this skill was loaded from with symlinks resolved (`readlink -f`), two levels up. If none works, tell the dev and stop.
2. Repo root: `git rev-parse --show-toplevel` (not a git repo: use the cwd and say so). `M` below means `python3 <toolchain>/scripts/mentor.py`.
3. Read the "Docs" section of `project.md` (layout in `<toolchain>/templates/project.md`). If `project.md` or the section is missing, this is the **first run**: ask the dev in **one** question set (AskUserQuestion), proposing the defaults: `docs_dir` (`docs/code`), `docs_language` (`en`; `en` or `cs`), whether the docs are committed or ignored by git (default committed), tests (`brief` = a short page each, `full`, or `skip`), and - only when all source files sit in one folder (an app in a subfolder, e.g. `app/`) - `docs_source_root` set to that folder, so pages are `{docs_dir}/src/x.ts.md`, not `{docs_dir}/app/src/x.ts.md`. Add the section to `project.md` (create the file with only `toolchain_dir` and this section if it does not exist) and, if the docs are ignored, add `{docs_dir}/` to `.git/info/exclude`. If `docs_dir` already exists and holds tracked files (`git ls-files {docs_dir}`), do not ignore the whole folder (new team docs would vanish from git): after the struct phase, append the output of `M ignore {docs_dir} --root {repo}` instead - it lists only what mentor wrote and skips anything tracked. Re-run it when new top-level pages appear or the layout changes (replace the old lines). Never touch tracked files there. Do not ask again on later runs.
4. Existing docs (architecture notes, ADRs, a README, CLAUDE.md) are context: read them, and give their paths to every subagent.
5. `M status {docs_dir} --root {repo}`. If pages exist, say what state they are in and that you continue from there.

## Phases

States of a page, in order: `STUB → ANALYZED → CRAWLED → WRITTEN → LINKED`. Each phase works only on the pages in its input state, so an interrupted run continues where it stopped. Move pages with `M set {docs_dir} STATE SOURCE... --root {repo}` (this also stamps the source hash). Briefly report each phase to the dev (one or two lines), then go straight on to the next one.

### 1. Net - relations between files
1. `M net {repo} --docs {docs_dir}` plus `--source-root {docs_source_root}`, `--include` / `--exclude` from `project.md`, and `--no-tests` when `docs_tests: skip`. It parses imports for TS/JS (with tsconfig `paths`), Go, Python and C#, and writes `.mentor/graph.json`.
2. Review the output. **Unresolved imports:** find the reason (an alias the parser missed, a generated file); add it as an exclude or a manual edge. **Isolated files** (no uses, no used-by) that are not config/scripts: look for how they are really reached - routes, DI registration, reflection, string-keyed registries, framework conventions (Next.js `pages/`, Go `init()`, ASP.NET controllers) - and record each with `M edge {docs_dir} SRC DST --note "how"`. **Unsupported languages present** (Java, Rust, Razor, ...): ask whether to include them (`docs_include`); their relations are then all manual edges.
3. Re-run `net` if you added edges. Edges must come from the code; one you cannot confirm is a question, not an edge.

### 2. Struct - the page skeleton
`M struct {repo} --docs {docs_dir} --lang {docs_language}`. This creates `{docs_dir}/<source path>.md` (relative to `docs_source_root`; files outside it under `_repo/`) for every file and never overwrites a page. If `docs_source_root` changed, it first moves the existing pages and folder indexes and rewrites their relative links; an index whose new place is taken is kept in `.mentor/superseded/` - merge its intro if it had one. a page whose source changed goes back to `STUB` with its text kept. Orphans (source deleted) are reported: list them to the dev; delete them only if the dev agrees.

**Size check:** if more than 300 pages are below `LINKED` in scope, tell the dev the count and the batch plan, and ask whether to run all of them or narrow the scope (by folder). This is the only cost question; below 300, just go.

### 3. Analyze - what each file is for  (subagents)
Input `STUB`. For each page:
- `summary:` in the frontmatter - one line, at most ~100 characters, what the file is (it appears in every link list and index).
- `## Overview` - 3-8 lines: what it does, why it exists (what would break or be missing without it), who uses it (from the Used-by list, with the reason).
- `crawl:` - `deep` (logic, state, side effects, non-obvious code), `light` (plain components, DTOs, simple helpers: document the public surface only) or `skip` (barrel/index re-exports, constants, generated code, trivial config). Tests: `skip` for `brief`, `light` or `deep` for `full`.
- Move it to `ANALYZED`.

### 4. Crawl - line by line  (subagents)
Input `ANALYZED`. Write the working notes to `{docs_dir}/.mentor/crawl/<source path>.md`; they are not shown to readers:
- `deep`: go through the file in order. For every function, class, hook or handler: signature, inputs and outputs, side effects (I/O, global state, network, storage), error paths, edge cases, and *why* the non-obvious lines are there (workarounds, ordering, magic values). Quote line numbers.
- `light`: the exported API and props/fields only.
- `skip`: no notes.
- If the notes contradict the page's Overview, fix the Overview (each phase may correct what an earlier one got wrong).
- Move it to `CRAWLED`.

### 5. Write - the page itself  (subagents)
Input `CRAWLED`. From the Overview, the crawl notes, the source and the `summary` of each neighbour:
- `## Usage` - how a developer uses it: the import path as callers write it (with the repo's aliases), a short real example taken from an actual caller (name the caller), props/parameters (a table when there are more than 3: name | type | default | meaning), things to watch out for. A barrel: what to import from it. A test: what it covers and how to run it (from `package.json` / the README; do not run it).
- `## Implementation` - how it works, in the order a reader needs it, not as a list of lines. Explain the why. Link line ranges as `` `path:12-30` ``. For `light` keep it short; for `skip` one sentence.
- `## See also` - conceptual relations the graph does not show (the same feature in other layers, an alternative implementation, the backend endpoint for this API client). Relative Markdown links to the other pages (`../x/y.ts.md`).
- Do not repeat the Uses / Used-by lists and do not edit the `<!-- mentor:links -->` block; the linker owns it.
- Apply `answers.md`: confirmed bugs become Bug boxes, answered Unverified marks go, open ones stay.
- Move it to `WRITTEN`.

### 6. Link - make it walkable
0. If questions answered after the write phase changed anything (new bugs, corrected facts), first run one fix-up subagent on `sonnet` (or do it inline) that applies those answers to the `WRITTEN` pages, then check that only the still-open questions carry an Unverified mark (`grep -rl` for the mark).
1. `M link {repo} --docs {docs_dir} --lang {docs_language}`. It fills the Uses / Used-by / External block of every page, writes the generated part of each folder `README.md` and of the root `README.md` (entry points, most-used files, folders), moves `WRITTEN` pages to `LINKED` and checks every relative link.
2. Fix every broken link it reports (in the text you wrote; never in the generated block), then run `M check {docs_dir}` until it reports 0.
3. Write 2-5 lines **above** the generated block of each folder `README.md` you touched (what the folder is responsible for) and an introduction to the root `README.md` (what the app is, its main parts, where to start reading). Keep these the same on reruns unless they are now wrong.

## Subagents

Phases 3-5 run in subagents (Agent tool, general-purpose, model per "Models" below), several in parallel:
- **Batches:** group the pages by folder, 10-15 files per batch (up to ~30 small `light`/`skip` files); a batch never mixes phases. Keep up to 6 batches running; when one finishes, start the next batch of the same phase. Start the next phase only when every batch of this one is done, because each phase reads what the previous one wrote for the neighbours.
- **Brief** (each subagent starts cold, so give it everything): write it once per run to `{docs_dir}/.mentor/brief-common.md` and `brief-<phase>.md` and point each subagent at the two files plus its batch list (`.mentor/batchN.txt`). It holds: the repo root, `docs_dir`, `docs_language`, the full path of `mentor.py`, the phase and its section above (copy it in), the exact list of source paths, the rules below, the existing docs found in "First", `M show {docs_dir} SOURCE` (neighbours with their summaries - the way to see who really uses a file), and the path of `.mentor/answers.md` (read first if it exists).
- Each subagent edits **only** its own pages and crawl notes, keeps any working files in `{docs_dir}/.mentor/tmp/<phase>-<batch>/`, moves the pages with `set`, and returns: the pages done, the pages it could not do (with the reason) and its questions.
- A small scope (up to ~15 pages) can be done inline without subagents.

### Models: Haiku first, escalate on failure
Every subagent call sets `model` on the Agent tool. Workers start cheap and move up one tier only for the pages that failed:

| tier | model | used for |
|------|-------|----------|
| 1 | `haiku` | every batch of phases 3-5 by default; keep Haiku batches at 8-10 pages |
| 2 | `sonnet` | pages Haiku failed; `deep` pages over ~400 lines start here in crawl and write; the fix-up pass (Link step 0) |
| 3 | `opus` | pages Sonnet failed |

After each batch, check it - this is the escalation trigger, not a gut feeling:
1. `M status {docs_dir} --state <input state> --under PATH` - pages the worker did not finish.
2. `M lint {docs_dir} --batch {batch file}` - pages that do not have what their new state promises (summary, crawl level, overview; crawl notes with line numbers; usage, implementation, working links).
3. Spot-check one page of every Haiku batch yourself: pick one concrete claim (a caller, a line range, a side effect) and check it in the source. A wrong claim fails the whole batch, not just that page.

Failed pages: put them back with `M set {docs_dir} <input state> SOURCE...`, write their list to a new batch file and rerun only them on the next tier, with the failure reasons added to the brief. A page that fails on Opus is reported to the dev, not retried. Never move a page down a tier on a rerun of the same run.

You (the orchestrator) keep the work that needs the whole picture: answering questions from the code, verifying suspected bugs, the questions to the dev, `answers.md` / `findings.md`, folder intros. Report in the final summary how many pages each tier did and which pages escalated.

## Asking the dev

The dev wants the run to be automatic; ask only when the answer changes the docs and cannot be found in the code, git history or `project.md`. Examples: the purpose of a file nothing references, which of two implementations is the live one, what a domain term or abbreviation means, whether a folder is dead code, whether to include an unsupported language.
- Subagents cannot ask. They append each question to `{docs_dir}/.mentor/questions.md` (`- [ ] <source path>: <question> - <what they found>`) with a shell append (`cat >> ... <<'Q'`), never by rewriting the file, since other subagents append at the same time; carry on, and mark the uncertain sentence in the page with `> **Unverified:** ...` (in `docs_language`, e.g. `> **Neověřeno:**`).
- Between phases, read the open questions and answer the ones you can yourself: from the graph (`M show`), the code, and git history (`git log -L`, `git log -S`; an outdated comment is often explained by a later commit). State facts as facts ("prop X is never read") - that needs no question. Ask the rest with AskUserQuestion (up to 4 per call). Every question must stand on its own: name the file, say what you found (with `path:line`), why it is unclear, and give 2-4 concrete options. Write each answer to `.mentor/answers.md` and tick the question; the write phase applies the answers to the pages.
- A bug the dev confirms is written in the page as `> **Bug:** ...` (in `docs_language`, e.g. `> **Chyba:**`), with path:line and the correct pattern, and listed in `{docs_dir}/.mentor/findings.md`. Report the findings at the end: they are often worth more than the docs. Subagents never mark a bug on their own; a suspected bug is a question.
- Before you put a suspected bug to the dev, check it yourself in the code, including the data it depends on (initial store state, library internals in `node_modules`) and the fix it proposes. A subagent sees one file; its claim about the cause, the impact or the "correct pattern elsewhere" can be wrong. If a later phase disproves an answer, correct `answers.md` and `findings.md` and tell the dev.
- Many "bug or intended?" questions: group them in one AskUserQuestion with multiSelect ("tick the ones that are bugs; unticked = documented as current behaviour"), up to 4 per question and 4 questions per call.
- Never stop just to ask "should I continue?"; continue.

## Rules
- Do not run builds, tests, installs or package managers (they can rewrite lockfiles or caches); read `package.json` / the README to say how something is run.
- Do not change the source code. Write only inside `docs_dir` (and `project.md` / `.git/info/exclude` on the first run).
- Do not invent: every claim comes from the code, a caller, git history or the dev's answer. If something is not confirmed, mark it `Unverified` and ask.
- Relative Markdown links only (they work on GitHub/GitLab, in Obsidian and for agents reading files); a link target is `<source path>.md`.
- Language: `docs_language` for the prose; code, identifiers and paths stay as they are.
- Do not commit. If the docs are tracked, tell the dev they can commit them with `/commit`.
- Final report: pages per state, phases run, pages per model tier and the ones that escalated, questions asked and answered, bugs found (`findings.md`), pages left `Unverified`, failed pages, and the root `{docs_dir}/README.md` as the place to start reading.
