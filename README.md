# wiki-memory

Long-term memory for coding agents, kept as a wiki. Agents write short notes while they work, a model pass files each note on the topic page where it belongs, and every new session starts with the pages for its project already loaded.

It follows Andrej Karpathy's ["LLM wiki"](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) pattern: raw sources stay untouched, a model maintains interlinked Markdown pages, and a small CLI indexes, checks and versions them. `wiki` is one Python file with no dependencies beyond Python 3.9 and git.

```
session starts ──► wiki context ──► index + project hub + core pages + recent notes
agent learns   ──► wiki note    ──► inbox/  (one file, no model, no lock)
scheduled pass ──► wiki fold    ──► pages/  (a sandboxed model run, one git commit)
```

## Why a wiki

Claude Code's built-in memory stores one fact per file with an index per project. On the author's machines that grew to 1,583 files in 151 project folders, and 305 of those files mentioned the same server. Facts that span projects were copied into each project, and the copies drifted apart.

A wiki has one page per subject. The page about a server holds everything known about it, and each project's hub page links to it. After importing those 1,583 files the wiki had 695 pages. The block a session loads for one project is 16,000 characters: a scoped index, the project hub and the few pages marked `core`.

## Why Python

`wiki` is one file, `wiki.py`, of about 3,500 lines that imports only the standard library. The install is a `git clone` and a symlink. There is no package manager step, no build and no binary to download for your platform, and the hooks call the script by its full path. You can read the whole program before you let it edit your agent configs.

Most of what it does is text and git: parse frontmatter, follow `[[links]]`, run `git`, and start a headless agent in a sandbox. The model passes take minutes, so the language is not what you wait for.

The cost is start-up time. A session-start hook takes about 0.3 seconds on a wiki of 700 pages, of which about 0.05 seconds is the interpreter starting. A compiled or Bun build would start faster. It would also need a runtime that fewer machines have, or a release for each platform. The adapters for omp, Pi and OpenCode are TypeScript because those agents load TypeScript.

## Quick start

```sh
curl -fsSL https://raw.githubusercontent.com/safzanpirani/wiki-memory/main/install.sh | sh
```

The script clones this repository to `~/.local/share/wiki-memory/src`, links `wiki` into `~/.local/bin`, creates an empty wiki, and wires every agent it finds on the machine. It ends with `wiki doctor`, which shows what is wired and what is missing. Start a new agent session afterwards: hooks load when an agent starts.

From a checkout, `./install.sh` does the same. `./install.sh --dry-run` lists what it would wire and changes nothing. `./install.sh claude-code codex` wires only the agents you name.

| Agent | What the installer changes | When memory loads |
|---|---|---|
| Claude Code | a `SessionStart` hook in `~/.claude/settings.json` | session start, resume, clear, after compaction |
| Codex | a `SessionStart` hook in `~/.codex/hooks.json` | session start |
| Droid | a `SessionStart` hook in `~/.factory/hooks.json` if that file exists, otherwise in `~/.factory/settings.json` | session start |
| OpenCode 1 and 2 | a plugin at `~/.config/opencode/plugins/wiki-memory.js` | version 1: the first message of a top-level session and after compaction. Version 2: the system prompt of every request |
| Pi | an extension at `~/.pi/agent/extensions/wiki-memory.ts` | the first turn of a session and after compaction |
| omp | an extension at `~/.omp/agent/extensions/wiki-memory.ts` | the first turn of a top-level session, after compaction, and after `/move` to another project |
| Antigravity | a `PreInvocation` hook under the `wiki-memory` key in `~/.gemini/config/hooks.json` | the first model call of a conversation |

Every edit to a JSON config leaves a `*.bak-wiki-memory-<timestamp>` copy beside it and keeps the other hooks in the file. Running the installer again changes nothing. `wiki install --remove` takes every hook and the skill out again.

Codex runs hooks only with `hooks = true` under `[features]` in `~/.codex/config.toml`, and it asks you to trust a new hook the first time an interactive session sees it. For a run where the hook does not fire, the block in `~/.codex/AGENTS.md` tells Codex to load the memory itself.

The installer also copies an agent skill to `~/.agents/skills/wiki-memory` and `~/.claude/skills/wiki-memory`. The skill tells an agent how to recall, save, check and repair the memory, and how to install it on a machine that lacks it. You can install the skill alone with `npx skills add safzanpirani/wiki-memory` and then ask the agent to set up wiki-memory.

[claude-memory-hooks](https://github.com/safzanpirani/claude-memory-hooks) loads Claude Code's memory files into the same agents. Keep one of the two on each agent: with both installed, an agent gets two memories and two sets of saving rules. The installer prints a note when it finds the other one.

If you already have Claude Code memory, import it:

```sh
wiki import --all --dry-run   # the plan and a cost estimate; calls no model
wiki import --all             # compile the memory files into pages
wiki verify                   # how much exact detail made it across
```

If you have no memory files, start from your session history instead:

```sh
wiki bootstrap --dry-run      # which projects and how many sessions it would read; calls no model
wiki bootstrap                # one model run per project writes its first pages, then asks three questions
```

`wiki bootstrap` reads the newest 15 sessions of each project from the last 30 days (`--days`, `--max-sessions`, `--project`), skips excluded directories, and creates the two pages every session loads: a user profile and a working-style page. You can also skip it: with only the hook installed, pages appear as agents save notes.

One measured run: a project with 6 sessions took 4 minutes through Claude Code on a Haiku-class model and wrote 8 pages. 1.3 million tokens went through the model (88% of them cached re-reads) and it wrote 49,000, which is between 5 and 25 US cents at list prices. A project with no sessions still gets the two seed pages and the three questions.

Then schedule the unattended pass:

```sh
wiki install schedule         # every night at 04:30; --at HH:MM picks another time
```

The job is saved with your current `PATH` and `WIKI_*` settings. Exit codes of `wiki nightly`: 0 all steps ran, 4 a step found the lock held, 5 a step stopped on a provider limit, 1 a step failed.

```sh
wiki doctor
```

Start a new agent session in any project. It now opens with that project's memory, and it saves new facts with `wiki note`.

## What a session sees

`wiki context --cwd <project> --instructions` prints the block the hook injects:

1. How to recall and how to save (`prompts/agent.md`).
2. An index: this project's pages, pages of related projects, global rules, and the triggers of gated pages.
3. The project's hub page and the pages tagged `core`, in full.
4. Notes in scope that no fold has filed yet, newest first.

`--budget-chars N` is a hard cap on parts 2 to 4 (default 16000). The instructions add about 2,500 characters on top.

During the session the agent looks things up with `wiki search <terms>` and `wiki read <slug>`.

## Search by meaning with dejavu

`wiki search` matches literal words, so it misses a page that says the same thing in other words. [dejavu](https://github.com/safzanpirani/dejavu), a separate CLI by the same author, searches the same pages by meaning. It also searches the raw session transcripts the pages were built from. The two programs share no code and no database: wiki-memory writes the page files, and dejavu only reads them.

| | wiki-memory | dejavu |
|---|---|---|
| Stores | pages and inbox notes in a git repo | a SQLite index under `~/.cache/dejavu`: session transcripts and one vector per page passage |
| Writes to the wiki | notes, folds and imports | nothing |
| Recall | the block loaded at session start, `wiki search` (literal words), `wiki read` | `dejavu memory search` (literal words and meaning), `dejavu <terms>` and `dejavu transcript` for what was said in past sessions |

The agent decides when to search. Nothing runs a search on every prompt. A session starts with the project's index and core pages, and the agent runs `dejavu memory search` only when it needs a fact that the loaded block does not hold.

### Setup

```sh
npm install -g @safzanpirani/dejavu
export WIKI_HOME=~/.local/share/wiki-memory/wiki          # put this in your shell profile
mkdir -p ~/.config/dejavu && (umask 077; cat > ~/.config/dejavu/embed-key)   # paste an embeddings API key, then Ctrl-D
dejavu memory embed
```

dejavu reads the wiki at `$WIKI_HOME/pages` and does not read `~/.config/wiki-memory/env`. Without `WIKI_HOME` in the environment it looks in `~/.local/share/agent-wiki`, which is not where this installer puts the wiki.

The block a session loads names only `wiki search`. Add this line to the agent's instructions file so the agent also searches by meaning:

```
To find a wiki page by meaning, run `dejavu memory search <the question in plain words>` and open a `wiki:<slug>` hit with `wiki read <slug>`. To find what was said or run in an earlier session, run `dejavu <terms>`.
```

### How a search works

`dejavu memory embed` splits each page into passages at headings and paragraphs. Every passage carries the page title and its section heading, and gets one vector. A search builds two rankings:

1. Keyword: every word of the query must appear in the page. Pages with the words in their title or summary rank first, then pages with the exact phrase, then pages by how often the words occur.
2. Meaning: the query is embedded and each page scores the cosine similarity of its closest passage. A page counts only when that score is at least 0.65 and within 0.06 of the best page, so a query about something the wiki does not cover returns nothing.

Reciprocal rank fusion (k = 60) merges the two rankings. Text output names a page `wiki:<slug>`; with `--json` each result says whether it matched by `keyword`, `semantic` or `both`, and gives its similarity. Vectors are compared by exact cosine on every search, with no vector database. On the author's wiki of 896 pages (3,710 passages) a search takes about 1.6 seconds, most of it the round trip to the embeddings API.

### Keeping the vectors current

dejavu tracks each passage by a hash of its text. When a fold edits a page, only the passages that changed are embedded again, and an edited passage loses its old vector at the next sync, which every search runs first. A search therefore never returns wording the page no longer has.

`wiki nightly` has no embed step. Either run `dejavu memory embed` on its own schedule after the nightly pass, or let searches catch up: at most every 10 minutes a search also embeds up to 200 waiting passages. After a large `wiki import`, run `dejavu memory embed` once.

### What leaves the machine

Page text goes to the embeddings provider only after you store a key. Gated pages (a `gated` key in the frontmatter, which `wiki note --gated` writes) are never sent and never searched, and neither are passages that look like they hold a credential. `~/.config/dejavu/memory-rules` holds back more pages by slug: `skip wiki:client-*` keeps those pages to keyword search and never sends them. The default provider is Gemini, and Google may use free-tier content to improve its products, so use a paid key for a private wiki. Any OpenAI-compatible `/embeddings` endpoint works too; the [dejavu README](https://github.com/safzanpirani/dejavu#search-memory-by-meaning) lists the settings.

## Seeing the wiki

```sh
wiki graph --open          # every page a dot, every [[link]] a line
wiki graph --anon -o g.html  # kinds and shape only, for a screenshot you can post
```

`wiki graph` writes one HTML file with no dependencies and no network requests. A dot's colour is the page's kind and its size is the number of pages that link to it. Click a page to see its summary, the pages it links to and the pages that link to it. The search box finds a page by title or slug, and the legend hides a kind. Gated pages are never in the file. `--cwd PATH` keeps the global pages and one project's pages.

![The link graph of a wiki with 700 pages, drawn by wiki graph --anon](docs/graph.png)

## Saving a fact

```sh
wiki note --type feedback --title "Keep replies short" --body "Lead with the result, under ten lines. **Why:** read on a phone."
wiki note --type project --page shop --title "Deploy flag" --body 'Prod deploys use `make ship ENV=prod`.'
wiki note --type project --gated "the Acme contract is mentioned" --body "..." --title "Acme pricing"
```

A plain note is a file in `inbox/`. Writing it takes no lock and no git command, so any number of sessions can save at the same moment, also while a model pass runs. New sessions see the note at once in the "recent notes" part of their context.

`--page <slug>` appends the fact to that page immediately, word for word, and commits. No model is involved. If a model pass holds the lock at that moment, the note waits in the inbox and carries the page name.

`--type` is `user` (who the user is), `feedback` (how they want agents to work), `project` (decisions and state that code and git history do not show) or `reference` (where something lives). `user` and `feedback` notes show in every project; the others show in their own project.

## Folding

`wiki fold` gives the inbox to a model. The model reads the index and the pages a note touches, puts each fact on the right page, and deletes the note. The CLI then normalizes frontmatter, regenerates the index, appends to `log.md` and makes one git commit. `wiki undo <sha>` reverts a pass as a new commit and leaves later edits alone.

The model never works on the live wiki. It gets a scratch copy; the CLI copies a page back only if the live page did not change in the meantime, and sends the rest through the inbox for a serial merge. That is how four import batches can run in parallel without overwriting each other.

## Importing Claude Code memory

`wiki import --all` reads `~/.claude/projects/*/memory/*.md`, splits the files into batches of about 220 KB, and compiles each batch into pages. Cross-project folders (your home directory and anything in `WIKI_GLOBAL_DIRS`) go first and serially; project batches follow in parallel (`--parallel N`, default 4).

The dry run prints an estimate. It is based on one measured import: 1,583 files (4.2 MB) took 58 model runs and 4 hours of run time on an Opus-class model, and 115 million tokens went through the model, 93% of them cached re-reads. That cost $63 at list prices. A smaller model costs a fraction of that, and a subscription runner draws on its quota. An import that stops on a rate limit exits 5 and prints when to retry; running the same command again continues where it stopped.

A batch counts as done when every one of its files is listed in the `sources` of some page. `wiki import --report` shows coverage. `wiki verify` checks content: it takes the code spans of 6 to 80 characters and the dates from each memory file and looks for them verbatim in the pages (files with fewer than four such details are skipped). On the author's main project that found 91% of 4,034 details, with a median of 96% per file, and it lists the weakest files so you can re-import them.

The memory files are never modified. `wiki import --refresh-all` re-imports the ones whose content changed since the wiki took them in, so agents that still write memory files keep feeding the wiki.

`wiki dream` reads recent Claude Code and omp session transcripts and updates pages from what happened in them. It is optional.

## Safety

- **Sandbox.** A model pass runs a headless agent with every tool approved, so it starts inside a sandbox: `sandbox-exec` on macOS, `bwrap` on Linux. The sandbox denies writes to the live wiki, the memory folders, this CLI's code and config, and the instruction, skill and settings files your agents load. Without a sandbox the pass refuses to start; `WIKI_SANDBOX=0` overrides that. The macOS profile also blocks renaming or unlinking the protected paths and their parent folders. The Linux one makes the protected paths read-only where they are and does not stop a run from renaming a parent folder, and it cannot protect a file or memory folder that does not exist yet. Treat it as a guard against a wandering agent, not a hostile one.
- **Gated pages.** A memory file whose name or description says `DO NOT READ UNLESS …`, and a note saved with `--gated`, becomes a gated page. The CLI copies it verbatim; no model reads it. In the index it appears as its trigger sentence only, it never loads into context, and `wiki search` skips it unless you pass `--gated`.
- **Redaction.** Token-shaped strings (API keys, GitHub tokens, private key blocks) are replaced with `[REDACTED-SECRET]` in notes before they are written, in the copies a model reads, in run logs, and in every file before it is committed.
- **Excluded projects.** Directories listed in `~/.config/wiki-memory/exclude.txt`, one per line, are never imported or dreamt over.
- **Undo.** The wiki is a git repo. Each pass is one commit, and `wiki history <slug>`, `wiki diff <ref>` and `wiki undo <ref>` work on it.

## How much automation

Nothing reads your session transcripts unless you run `wiki dream` or `wiki bootstrap` yourself, and nothing is scheduled until you run `wiki install schedule`. Three common setups:

| Setup | What to do |
|---|---|
| No model at all | Install the hook only. Agents save with `wiki note --page <slug>`, which appends to a page without a model. |
| Fold only | `wiki config set WIKI_NIGHTLY fold`, then `wiki install schedule`. A nightly run files the inbox notes and does nothing else. |
| Full | The default `WIKI_NIGHTLY=sync,refresh,fold`. Add `dream` to the list to also read each day's sessions. |

`wiki config` prints every setting, its value and whether it comes from the environment, the settings file or the default. `wiki config set KEY VALUE` writes the settings file. `WIKI_IMPORT_MODEL`, `WIKI_FOLD_MODEL` and `WIKI_DREAM_MODEL` pick a model per kind of pass.

`wiki install claude-code` (and `omp`, `codex`) also writes a short marked block into that agent's global instructions file (`~/.claude/CLAUDE.md`, `~/.omp/agent/AGENTS.md`, `~/.codex/AGENTS.md`). The hook loads the memory at session start; the block tells the agent when to search and when to save for the rest of the session. `--no-instructions` skips it and `--remove` takes it out again, leaving your own text as it was.

## Sharing between machines

Add a private git remote to the data repo and run `wiki sync` on each machine (the nightly pass does it too):

```sh
git -C ~/.local/share/wiki-memory/wiki remote add origin git@github.com:you/my-wiki.git
wiki sync
```

`wiki sync` commits pending notes, pulls with rebase and pushes. Let one machine own the pages: set `WIKI_NOTES_ONLY=1` on the others, and they only add notes and sync. Two machines then never edit the same file.

## The model runner

Model passes run through a headless agent you already have. `wiki` picks the first one it finds, or you set it:

| `WIKI_RUNNER` | Command |
|---|---|
| `claude` | `claude -p <prompt> --dangerously-skip-permissions` |
| `codex` | `codex exec --dangerously-bypass-approvals-and-sandbox -C <dir> <prompt>` |
| `omp` | `omp -p --approval-mode yolo --cwd <dir> <prompt>` |
| any | `WIKI_RUNNER_CMD="my-agent --dir {cwd} --model {model} {prompt}"` |

`WIKI_MODEL` is passed as `--model` when set. The permission flags are there because nobody is at the terminal; the sandbox described above is what limits the run.

## Other agents

An agent the installer does not know can still use the wiki when it can run a command at session start. `wiki hook text` reads `{"cwd": "<project folder>"}` on stdin and prints the memory block. It prints nothing and exits 0 when anything is wrong, so it never blocks a session. Without a hook, add this to the agent's instructions file:

```
At the start of each session run `wiki context --instructions` and treat its output as your memory.
```

## Settings

Environment variables, or the same `KEY=VALUE` lines in `~/.config/wiki-memory/env`. The environment wins.

| Variable | Default | Meaning |
|---|---|---|
| `WIKI_HOME` | `~/.local/share/wiki-memory/wiki` | the data repo: `pages/`, `inbox/`, `index.md`, `log.md`, `SCHEMA.md` |
| `WIKI_STATE` | `~/.local/share/wiki-memory/state` | lock, logs, scratch copies, the import ledger |
| `WIKI_PROJECTS` | `~/.claude/projects` | where Claude Code memory folders live |
| `WIKI_RUNNER`, `WIKI_RUNNER_CMD`, `WIKI_MODEL` | first of claude, codex, omp | the model runner |
| `WIKI_SANDBOX` | `1` | `0` runs model passes without a sandbox |
| `WIKI_NOTES_ONLY` | unset | `1`: this machine never runs a model pass |
| `WIKI_EXCLUDE` | `~/.config/wiki-memory/exclude.txt` | project directories to leave out |
| `WIKI_GLOBAL_DIRS` | unset | folders whose memory is about everything (a dotfiles or ops repo); imported first |
| `WIKI_UMBRELLA` | unset | parent folders that hold many repos; a page scoped to one does not apply to every repo below it |
| `WIKI_BATCH_CHARS`, `WIKI_MAX_TIME` | `220000`, `50m` | batch size and time limit of one model run |

## Commands

Every command takes `--json`. Exit codes: 0 ok, 1 failed, 2 usage, 3 lint issues or undo conflicts left, 4 another run holds the lock, 5 stopped on a provider limit.

| Command | Model | Does |
|---|---|---|
| `context`, `index`, `search`, `read`, `backlinks`, `log` | no | read the wiki |
| `graph [-o FILE] [--cwd PATH] [--anon] [--open]` | no | one HTML page that draws the pages and their links |
| `note`, `notes` | no | save a fact; list notes not folded yet |
| `status`, `doctor`, `lint [--fix]`, `verify` | no | state, install check, page checks, import fidelity |
| `history`, `diff`, `undo` | no | git history per page; revert a pass |
| `sync` | no | commit notes, pull, push |
| `install [target...] [--remove] [--dry-run]` | no | wire the CLI into this machine; targets: `bin`, `claude-code`, `codex`, `droid`, `opencode`, `pi`, `omp`, `agy`, `skill`, `schedule` |
| `hook droid\|codex\|agy\|text` | no | the memory block in one agent's hook format; session hooks run it |
| `import`, `fold`, `dream`, `nightly` | yes | compile memory files; fold notes; read sessions; the scheduled pass |

`wiki --help` and the top of `wiki.py` list every flag.

## Limits

- `wiki search` is literal. Search by meaning needs dejavu, described in [Search by meaning with dejavu](#search-by-meaning-with-dejavu).
- A model rewrites pages, so a fold can drop or blur a detail. `wiki verify`, `wiki diff` and `--page` notes exist for that reason.
- The token estimate comes from one import with one model. Yours will differ.
- Token and cost totals in `wiki status` are known only with the omp runner.
- macOS and Linux. Windows is not supported.
- Claude Code keeps its own memory files as well. The hook tells the agent to save with `wiki note`; `wiki import --refresh-all` picks up anything it still writes to those files.

## Tests

```sh
python3 -m unittest discover -s tests
```

The tests build a temporary home, wiki and memory tree and use `tests/fake_omp.py` in place of a model. They cover planning, parallel batches and merging, resume, the ledger, gating, redaction, the macOS sandbox, notes, folding, sync between two clones, the graph page, the installers, each agent's hook format, the OpenCode and Pi adapters (when `node` and `bun` exist) and the nightly pass.

## License

MIT
