# wiki-memory

Coding agents forget what they learned when a session ends. wiki-memory gives them a long-term memory: a folder of Markdown pages, one page per subject, kept in a git repo on your machine.

It works in three steps:

1. When a session starts, the agent gets the pages for the project it is working in.
2. When the agent learns something worth keeping, it saves a short note with `wiki note`.
3. Once a night, a model reads the new notes and files each one on the page where it belongs.

One installer sets it up for Claude Code, Codex, Droid, OpenCode, Pi, omp and Antigravity.

wiki-memory works with [dejavu](https://github.com/safzanpirani/dejavu), a search tool for agent sessions by the same author. `wiki search` finds pages by their words. With dejavu installed, the same `wiki search` also ranks pages by what they mean, and an agent can search the past sessions the pages were written from. [Search by meaning with dejavu](#search-by-meaning-with-dejavu) explains how the two fit together.

```
session starts ──► wiki context ──► index + project hub + core pages + recent notes
agent learns   ──► wiki note    ──► inbox/  (one file, no model)
scheduled pass ──► wiki fold    ──► pages/  (sandboxed model runs, versioned in git)
```

The design follows Andrej Karpathy's ["LLM wiki"](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) pattern: the raw sources stay untouched, a model maintains linked Markdown pages, and a small CLI indexes, checks and versions them. The Python CLI needs only Python 3.9 or newer and git.

## Why a wiki

Claude Code's built-in memory saves one fact per file, with a separate set of files for each project. On the author's machines that grew to 1,583 files in 151 project folders, and 305 of those files mentioned the same server. A fact that mattered to several projects got copied into each one, and the copies drifted apart.

A wiki keeps one page per subject. Everything known about that server sits on one page, and each project's hub page links to it. Importing the 1,583 files produced 695 pages. A session in one project loads about 16,000 characters of them: an index, the project's hub page and the few pages marked `core`.

## Why Python

`wiki.py` and its helper modules use only the standard library. Installing them means a `git clone` and a symlink. There is no package manager step, no build and no binary per platform, and you can read the whole program before you let it edit your agent configs.

Most of the work is text and git: reading frontmatter, following `[[links]]`, running `git`, and starting a headless agent in a sandbox. The model passes take minutes, so the speed of the language makes no difference there.

Python does cost start-up time. A session-start hook takes about 0.3 seconds on a wiki of 700 pages, and 0.05 seconds of that is the interpreter starting. If that matters to you, the optional [Rust read path](#rust-read-path) answers the session-start and lookup commands natively and hands every other command to `wiki.py`. The adapters for omp, Pi and OpenCode are TypeScript because those agents load TypeScript.

## Quick start

```sh
curl -fsSL https://raw.githubusercontent.com/safzanpirani/wiki-memory/main/install.sh | sh
```

The script clones this repository to `~/.local/share/wiki-memory/src`, links `wiki` into `~/.local/bin`, creates an empty wiki, and wires every agent it finds on the machine. It ends with `wiki doctor`, which shows what is wired and what is missing. Start a new agent session afterwards: hooks load when an agent starts.

From a checkout, `./install.sh` does the same. `./install.sh --dry-run` lists what it would wire and changes nothing. `./install.sh claude-code codex` wires only the agents you name.

### Windows

In PowerShell, with Python 3.9 or newer and Git for Windows installed:

```powershell
irm https://raw.githubusercontent.com/safzanpirani/wiki-memory/main/install.ps1 | iex
```

It does what `install.sh` does, with three differences. The command is `wiki.cmd` in `~\.local\bin`, and the installer adds that folder to your user PATH, so open a new terminal afterwards. Hooks call the interpreter and `wiki.py` by full path in UTF-8 mode (`python -X utf8`), written so that Git Bash, PowerShell and cmd.exe all run them. The nightly job is a Task Scheduler task (`wiki-memory-nightly`) that runs while you are logged on.

Windows has no sandbox the CLI can start a model pass in, so the installer sets `WIKI_SANDBOX=0`. The pass still edits a scratch copy, and only the CLI writes the live wiki, but the runner can reach any file your account can. The model runner must be a native `.exe` (omp and Claude Code's native installer ship one): npm's `.cmd` shims cannot take a multi-line prompt on Windows, and `wiki` says so instead of starting them.

| Agent | What the installer changes | When memory loads |
|---|---|---|
| Claude Code | a `SessionStart` hook in `~/.claude/settings.json` that runs `wiki hook claude` | session start, resume, clear, after compaction |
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

The hook gives the agent a block like `wiki context --cwd <project> --instructions`. The block has four parts:

1. How to look things up and how to save (`prompts/agent.md`). When `dejavu` is on the `PATH`, this part also says that `wiki search` ranks by meaning and that `dejavu <terms>` searches past sessions.
2. An index of the pages that matter here: this project's pages, pages of related projects, global rules, and the trigger sentences of gated pages.
3. The project's hub page and the pages tagged `core`, in full.
4. Notes for this project that no fold has filed yet, newest first.

`wiki context` gives parts 2 to 4 up to 16,000 characters by default (`--budget-chars N` changes this). `--instructions` adds part 1 on top. `wiki hook` fits all four parts within 16,000 characters, or 10,000 for Claude Code, which replaces longer hook output with a short preview.

Later in the session the agent looks things up with `wiki search <terms>` and `wiki read <slug>`. `wiki search <terms> --read` prints the best page along with the hit list, so a lookup takes one command (`--read 3` prints three; put `--read` after the terms when a term is a number).

## Search by meaning with dejavu

`wiki search` ranks pages by their words: title and summary matches first, then exact phrases, then how often the words occur. Words that say nothing about the page a query wants (`how`, `the`, `which` and the like) are dropped first. Exact words miss a page that says the same thing in other words, and [dejavu](https://github.com/safzanpirani/dejavu) fills that gap. It searches the same pages by meaning, and it searches your past agent sessions for what was said or run. The two tools share no code and no database: wiki-memory writes the pages, and dejavu only reads them.

With `dejavu` on the `PATH`, `wiki search` asks `dejavu memory search` for its ranking and merges the two by reciprocal rank (k = 60). A hit dejavu found shows its rank after the slug (`~2`). Pages outside the project's scope and gated pages never come back from the merge. `--no-semantic` (or `WIKI_SEMANTIC=0`) keeps the search to words, and `--gated` never calls dejavu, so a gated trigger never goes to an embeddings provider. When dejavu fails or takes longer than `WIKI_SEMANTIC_TIMEOUT` seconds (default 10), the word ranking stands.

| | wiki-memory | dejavu |
|---|---|---|
| Stores | pages and inbox notes in a git repo | a SQLite index under `~/.cache/dejavu`: session transcripts and one vector per page passage |
| Writes to the wiki | notes, folds and imports | nothing |
| Recall | the block loaded at session start, `wiki search` (words, and meaning through dejavu), `wiki read` | `dejavu memory search` (exact words and meaning), `dejavu <terms>` and `dejavu transcript` for what was said in past sessions |

The agent searches only when it needs to. A session starts with the project's pages already loaded, and the agent runs `wiki search` when it needs a fact that is not in them. Nothing searches on every prompt.

### Setup

```sh
npm install -g @safzanpirani/dejavu        # 0.7.0 or later; release binaries: github.com/safzanpirani/dejavu/releases
mkdir -p ~/.config/dejavu && (umask 077; cat > ~/.config/dejavu/embed-key)   # paste an embeddings API key, then Ctrl-D
dejavu memory embed
```

dejavu finds the wiki without any setup. It uses `WIKI_HOME` when that is set, then the `WIKI_HOME` line of `~/.config/wiki-memory/env`, then this installer's default location. Once `dejavu` is on the `PATH`, `wiki search` uses it and the block each session loads says so, so you have nothing to add to your agent's instructions. Start a new session to pick it up.

Without a key, `dejavu memory search` still finds pages by keyword and sends nothing over the network.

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

### Measuring recall

`wiki recall-eval` samples folded notes (`-n`, default 100) and checks whether the page each note landed on appears in the session-start block. It searches by the note's title and by a plain-words question a model writes once per note. It reports hit rates at 1, 3, 5 and 10 and mean reciprocal rank for keyword search, plain grep, dejavu alone and the fused `wiki search`. `--model` or `WIKI_EVAL_MODEL` picks the question writer. `--no-generate` uses only titles and cached questions. Add `--no-dejavu` to skip the two dejavu searches and any embeddings calls.

## Seeing the wiki

```sh
wiki graph --open          # every page a dot, every [[link]] a line
wiki graph --anon -o g.html  # kinds and shape only, for a screenshot you can post
```

`wiki graph` writes one HTML file with no dependencies and no network requests. A dot's colour is the page's kind and its size is the number of pages that link to it. Click a page to see its summary, the pages it links to and the pages that link to it. The search box finds a page by title or slug, and the legend hides a kind. Gated pages are never in the file. `--cwd PATH` keeps the global pages and one project's pages.

```sh
wiki serve --open          # browse the wiki like Wikipedia: pages, links, backlinks, search, inbox
wiki tui                   # browse pages and links in the terminal (needs the Rust build: make tui)
```

`wiki serve` is read-only and listens on `127.0.0.1:7890` (`--port`, `--host`). Gated pages and notes stay hidden unless you pass `--gated`.

![The link graph of a wiki with 700 pages, drawn by wiki graph --anon](docs/graph.png)

## Saving a fact

```sh
wiki note --type feedback --title 'Keep replies short' <<'EOF'
Lead with the result, under ten lines. **Why:** read on a phone.
EOF
wiki note --type project --page shop --title 'Deploy flag' <<'EOF'
Prod deploys use `make ship ENV=prod`.
EOF
wiki note --type project --gated "the Acme contract is mentioned" --title 'Acme pricing' < pricing.txt
```

The body comes from stdin. A quoted heredoc (`<<'EOF'`) keeps the shell from running backtick spans or `$(...)` inside the fact; `--body TEXT` works too for text with neither.

A plain note is a file in `inbox/`. Writing it runs no git command and takes a short lock only while placing the file. Sessions can save while a model pass runs. New sessions see the note at once in the "recent notes" part of their context.

`--page <slug>` appends the fact to that page immediately, word for word, and commits only that page. No model is involved. If a model pass holds the lock, the page has uncommitted edits, or the machine is set to `WIKI_NOTES_ONLY=1`, the note waits in the inbox and carries the page name; the next fold puts it on that page.

`--type` is `user` (who the user is), `feedback` (how they want agents to work), `project` (decisions and state that code and git history do not show) or `reference` (where something lives). `user` and `feedback` notes show in every project; the others show in their own project.

## Folding

`wiki fold` gives the inbox to a model. The model reads the index and the pages a note touches, puts each fact on the right page, cites the note in the page's `sources`, and deletes the note. The CLI then normalizes frontmatter, regenerates the index, appends to `log.md` and commits.

The model never works on the live wiki. It gets a scratch copy; the CLI copies a page back only if the live page did not change in the meantime, and sends the rest through the inbox for a serial merge. That is how four import batches can run in parallel without overwriting each other.

Before a fold the CLI records distinctive details such as paths, code spans, versions and dates in page bodies and in plain and page notes. It checks that those details survive somewhere on a page unless the model listed them in `superseded.json`. This checks text, not meaning. If a fold cites and removes a note but loses a detail, the CLI appends the original note to the citing page. To remove a duplicate page, the model must name the page that kept its sources in `page-merges.json`. The CLI refuses deletions of `user`, `feedback`, gated and canonical hub pages. `wiki undo <ref>` groups related page changes, notes and redirects together. It also takes a dream's name (`wiki undo dream-<date>-<id>`, printed when the dream ends), which still resolves after a rebase.

`wiki notes-audit` classifies notes in git history as folded, thin, dropped, superseded, undone or pending, among other outcomes. A new inbox note appears in the audit only after a sync or fold commits it. `--top N` lists the likeliest losses. `--judge N` asks the model runner to compare those notes with their pages. Gated note titles and bodies stay out of the report and the judge's prompt.

## Open work

`wiki pending` lists the open items pages and notes hold, grouped by who acts: needs you, an agent can do it, or blocked on a machine. Items come from pages whose slug says they hold open work (`*-open-items`, `*-todo`, `*-handoff`, or the `open-items` tag) and from sections headed open, pending, waiting on, to-do, next steps or blocked on any other page. Markers in an item's own text decide its group: "needs the user", "waiting on Sam", "blocked on Sam's call" go to you, "once the desktop is back" goes to blocked. Set `WIKI_USER_NAMES=Sam,Sam Lee` to the names your pages use for you and `WIKI_HOSTS=nas,desktop` to your machine names. Gated pages show only their trigger and an item count. `--project CWD` keeps one project's items.

`wiki pending --mark-done <id> --why "<evidence>"` closes an item. It edits no page: it saves a note that quotes the item and its source, and the next fold removes the bullet.

## Importing Claude Code memory

`wiki import --all` reads `~/.claude/projects/*/memory/*.md`, splits the files into batches of about 220 KB, and compiles each batch into pages. Cross-project folders (your home directory and anything in `WIKI_GLOBAL_DIRS`) go first and serially; project batches follow in parallel (`--parallel N`, default 4).

The dry run prints an estimate. It is based on one measured import: 1,583 files (4.2 MB) took 58 model runs and 4 hours of run time on an Opus-class model, and 115 million tokens went through the model, 93% of them cached re-reads. That cost $63 at list prices. A smaller model costs a fraction of that, and a subscription runner draws on its quota. An import that stops on a rate limit exits 5 and prints when to retry; running the same command again continues where it stopped.

A batch counts as done when every one of its files is listed in the `sources` of some page. `wiki import --report` shows coverage. `wiki verify` checks content: it takes the code spans of 6 to 80 characters and the dates from each memory file and looks for them verbatim in the pages (files with fewer than four such details are skipped). On the author's main project that found 91% of 4,034 details, with a median of 96% per file, and it lists the weakest files so you can re-import them.

The memory files are never modified. `wiki import --refresh-all` re-imports the ones whose content changed since the wiki took them in, so agents that still write memory files keep feeding the wiki.

`wiki dream` reads recent Claude Code, omp, Droid and Codex session transcripts and updates pages from what happened in them. It is optional. A dream must write a Markdown report and its JSON twin and pass the checks before the CLI applies changes. If a group of related files cannot be applied, other independent groups can still land. The command reports failure and keeps the scratch copy for inspection.

## Safety

- **Sandbox.** A model pass runs a headless agent with every tool approved, so it starts inside a sandbox: `sandbox-exec` on macOS, `bwrap` on Linux. The sandbox denies writes to the live wiki, the memory folders, this CLI's code and config, and the instruction, skill and settings files your agents load. Without a sandbox the pass refuses to start; `WIKI_SANDBOX=0` overrides that. Windows has none, so its installer sets `WIKI_SANDBOX=0`. The macOS profile also blocks renaming or unlinking the protected paths and their parent folders. The Linux one makes the protected paths read-only where they are and does not stop a run from renaming a parent folder, and it cannot protect a file or memory folder that does not exist yet. Treat it as a guard against a wandering agent, not a hostile one.
- **Gated pages.** A memory file whose name or description says `DO NOT READ UNLESS …`, and a note saved with `--gated`, becomes a gated page. The CLI copies it verbatim; no model reads it. In the index it appears as its trigger sentence only, it never loads into context, and `wiki search` skips it unless you pass `--gated`.
- **Redaction.** Token-shaped strings (API keys, GitHub tokens, private key blocks) are replaced with `[REDACTED-SECRET]` in notes before they are written, in the copies a model reads, in run logs, and in every file before it is committed.
- **Excluded projects.** Directories listed in `~/.config/wiki-memory/exclude.txt`, one per line, are never imported or dreamt over.
- **Undo.** The wiki is a git repo. A fold can checkpoint new notes, file gated notes and process batches in separate commits. Use `wiki history <slug>`, `wiki diff <ref>` and `wiki undo <ref>` to inspect or undo a commit.

## How much automation

`wiki dream` and `wiki bootstrap` read session dialogue. The nightly job only runs `dream` if you add it to `WIKI_NIGHTLY`. Nothing is scheduled until you run `wiki install schedule`. Three common setups:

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
git -C ~/.local/share/wiki-memory/wiki push -u origin HEAD  # once, from the writer to an empty remote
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

`WIKI_MODEL` is passed as `--model` when set. It can also be a fallback chain, `WIKI_MODEL=opus,sonnet`: a run that ends on a provider error (authentication, plan or rate limit, overload) starts again on the next model, and the failed attempt's log stays beside the new one. A failure in the work itself is the result; no second model redoes it. `WIKI_IMPORT_MODEL`, `WIKI_FOLD_MODEL` and `WIKI_DREAM_MODEL` take the same form. The permission flags are there because nobody is at the terminal; the sandbox described above is what limits the run.

`notes-audit --judge` and `recall-eval` ask the runner for a single text answer in a temporary folder. Claude Code gets no tools and no MCP servers for these calls; Codex runs read-only with its shell, hooks and web search turned off; MCP servers configured for Codex stay available, since Codex has no flag that drops them all. If you use `WIKI_RUNNER_CMD`, your command must handle text-only questions without tools and print the answer on stdout.

## Other agents

An agent the installer does not know can still use the wiki when it can run a command at session start. `wiki hook text` reads `{"cwd": "<project folder>"}` on stdin and prints the memory block. It prints nothing and exits 0 when anything is wrong, so it never blocks a session. Without a hook, add this to the agent's instructions file:

```
At the start of each session run `wiki context --instructions` and treat its output as your memory.
```

## Rust read path

`rs/` builds one binary, `wiki`, that runs the read verbs natively: `search` (with `--read [N]`, `--gated`, `--semantic`/`--no-semantic` and the dejavu fusion), `read`, `context`, `hook` (`claude`, `droid`, `codex`, `text`), `index` and `backlinks`. It prints exactly what `wiki.py` prints, byte for byte, with the same exit codes, in a few milliseconds instead of a few hundred. Every other verb (`note`, `notes`, `pending`, `sync`, `fold`, `dream`, `import`, `config`, `install` …), `hook agy`, `--help`, and any argument shape it is not sure argparse reads the same way (abbreviated flags, `-n5`, `--`, usage errors) make it exec `python3 wiki.py` with the same argv. `wiki.py` stays the authoritative implementation; the Rust side follows it, and `make parity` proves they agree.

The same binary also has three things `wiki.py` does not: `wiki mcp`, `wiki serve-api` and the remote client (below).

**Build.** You need cargo (<https://rustup.rs>).

```sh
make rust        # rs/target/release/wiki
make tui         # tui/target/release/wiki-tui
make rust-test   # fmt, clippy -D warnings and tests for rs/ (make tui-test for tui/)
make parity      # Rust and Python on your wiki, diffed case by case
```

**Install.** Put the binary on PATH as `wiki`, in place of the link to `wiki.py`:

```sh
ln -sfn "$PWD/rs/target/release/wiki" ~/.local/bin/wiki
```

The binary finds `wiki.py` (and `prompts/agent.md`) through `WIKI_PY` (the path to `wiki.py`), else the nearest folder above the binary that holds `wiki.py` (true for a build inside the checkout), else `~/.local/share/wiki-memory/src`, where `install.sh` clones the repo. Roll back by pointing `~/.local/bin/wiki` at `wiki.py` again.

**Settings.** The binary reads the same settings as `wiki.py`: `WIKI_*` environment variables, else the same lines in `~/.config/wiki-memory/env` (`WIKI_CONFIG` moves that folder; the real environment wins; one pair of matching outer quotes is stripped). The read path uses `WIKI_HOME`, `WIKI_UMBRELLA`, `WIKI_CWD` (the directory to act for, else the current one), `WIKI_SEMANTIC` (`0` turns the dejavu ranking off), `WIKI_SEMANTIC_TIMEOUT`, `WIKI_DEJAVU` (the dejavu binary, else `dejavu` on PATH) and `WIKI_DEJAVU_HOME`.

**Parity.** `tests/parity.py` runs both implementations on your wiki (`WIKI_HOME`, or `--wiki DIR`), on a temp copy without the page cache plus edge-case pages and notes, and once more with `WIKI_HOME` and `WIKI_UMBRELLA` taken from an env file. It diffs stdout, stderr and exit code for every page slug (`read`, `read --json`, `backlinks`), searches built from titles and tags with every flag shape, gated pages, semantic search against a fake dejavu, and `context`/`index`/`hook` for every scope directory the pages name at a range of budgets. `--corpus FILE` replays extra argv lists (a JSON array of arrays); `--every K` keeps every Kth case. `tests/test_parity.py` runs every fourth case inside `make test`, so a `wiki.py` change the Rust side does not mirror fails the tests; it is skipped when there is no binary at `rs/target/release/wiki` (or `WIKI_RS`) or no wiki.

## MCP server

`wiki mcp` is a read-only MCP server on stdio (newline-delimited JSON-RPC 2.0) for agents without a session hook, such as Cursor or Claude Desktop. Tools: `wiki_search`, `wiki_read`, `wiki_backlinks`, `wiki_context`. Each call runs the same binary with one verb, so it answers what the CLI prints: from the hosted wiki when a remote is configured, else from the local store. Gated pages show only their trigger; `wiki_read` refuses a gated page. Nothing it does writes; saving a fact stays `wiki note`. It needs the Rust binary (`wiki.py` has no `mcp` verb).

```json
{"mcpServers": {"wiki-memory": {"command": "/home/me/.local/bin/wiki", "args": ["mcp"]}}}
```

## Hosted wiki

One machine can hold the wiki and serve it to the others, which then need only the `wiki` binary, a token and a URL: no clone of the data repo and no sync job.

**Server.** `wiki serve-api --listen ADDR:PORT [--token-file PATH]`. The token file (default `~/.config/wiki-memory/token`) must be mode 0600 and hold one token of at least 32 characters, e.g. `openssl rand -hex 32 > ~/.config/wiki-memory/token && chmod 600 ~/.config/wiki-memory/token`. Requests travel as plain HTTP, so listen only on a private network address such as a Tailscale IP. `GET /health` answers without a token; everything else needs `Authorization: Bearer <token>`. Each request is `POST /v1/run` with `{"argv", "cwd", "home", "host", "stdin"}` and gets back `{"code", "stdout", "stderr"}`. The server runs its own binary in local mode on its store, with the client's directory as `WIKI_CWD`, its home as `HOME`, its host name as `WIKI_HOST`, and the server's own `WIKI_*` settings (its env file included; a `~` in them means the client's home), so a remote call prints what a local one would and notes carry the client's `cwd` and `host`. Served verbs: `context`, `hook`, `search`, `read`, `index`, `backlinks`, `note`, `notes`, `pending`; others are refused. Writes run one at a time, at most 16 requests run at once, and a call past 30 s is killed. State goes to `WIKI_STATE` (default `~/.local/share/wiki-memory/state`).

**Client.** `wiki` uses the server when `WIKI_REMOTE_URL` is set (token in `WIKI_REMOTE_TOKEN_FILE`, default `~/.config/wiki-memory/token`), or when `~/.config/wiki-memory/remote.json` holds

```json
{"url": "http://wiki-host:8793", "token_file": "~/.config/wiki-memory/token"}
```

(`token_file` optional). An empty `WIKI_REMOTE_URL` forces local mode. The client resolves `--cwd`/`--project` values and its own directory before sending, and `hook` reads its input on the client. A hook that cannot reach the server prints nothing. Verbs the server does not serve run `wiki.py` locally when the machine has the checkout, and otherwise exit 2 with the served list. Copy the token to the client without printing it, mode 0600.

## Terminal browser

`tui/` builds `wiki-tui`, a read-only Ratatui browser for the pages: kind filters, search, backlinks, gated pages hidden until you press `g`, and colour themes (`t` or F2). `wiki tui [slug] [--gated] [--theme NAME]` launches it with this wiki (`wiki-tui` on PATH, else `tui/target/release/wiki-tui`); run directly, `wiki-tui --wiki-home PATH` picks the folder, and the default is `WIKI_HOME` from the environment or `~/.config/wiki-memory/env`, else `~/.local/share/wiki-memory/wiki`. `WIKI_TUI_THEME` sets the starting theme. Build with `make tui`.

## Settings

Environment variables, or the same `KEY=VALUE` lines in `~/.config/wiki-memory/env`. The environment wins.

| Variable | Default | Meaning |
|---|---|---|
| `WIKI_HOME` | `~/.local/share/wiki-memory/wiki` | the data repo: `pages/`, `inbox/`, `index.md`, `log.md`, `SCHEMA.md` |
| `WIKI_STATE` | `~/.local/share/wiki-memory/state` | lock, logs, scratch copies, the import ledger |
| `WIKI_PROJECTS` | `~/.claude/projects` | where Claude Code memory folders live |
| `WIKI_RUNNER`, `WIKI_RUNNER_CMD`, `WIKI_MODEL` | first of claude, codex, omp | the model runner; `WIKI_MODEL` may be a comma-separated fallback chain |
| `WIKI_IMPORT_MODEL`, `WIKI_FOLD_MODEL`, `WIKI_DREAM_MODEL` | `WIKI_MODEL` | a model or fallback chain per kind of pass |
| `WIKI_EVAL_MODEL` | runner's default | one model for `notes-audit --judge` and `recall-eval` |
| `WIKI_SEMANTIC`, `WIKI_SEMANTIC_TIMEOUT` | `1`, `10` | `0` keeps `wiki search` to words; seconds to wait for dejavu |
| `WIKI_DEJAVU` | `dejavu` on the `PATH` | the dejavu binary `wiki search` calls |
| `WIKI_USER_NAMES`, `WIKI_HOSTS` | unset | names your pages use for you, and your machine names, for `wiki pending` |
| `WIKI_SANDBOX` | `1` | `0` runs model passes without a sandbox |
| `WIKI_NOTES_ONLY` | unset | `1`: this machine never runs a model pass |
| `WIKI_EXCLUDE` | `~/.config/wiki-memory/exclude.txt` | project directories to leave out |
| `WIKI_GLOBAL_DIRS` | unset | folders whose memory is about everything (a dotfiles or ops repo); imported first |
| `WIKI_UMBRELLA` | unset | parent folders that hold many repos; a page scoped to one does not apply to every repo below it |
| `WIKI_BATCH_CHARS`, `WIKI_MAX_TIME` | `220000`, `50m` | batch size and time limit of one model run |

## Commands

The Python CLI accepts `--json` on each command. Exit codes: 0 ok, 1 failed, 2 usage, 3 lint issues or undo conflicts left, 4 another run holds the lock, 5 stopped on a provider limit.

| Command | Model | Does |
|---|---|---|
| `context`, `index`, `search [--read N] [--no-semantic]`, `read`, `backlinks`, `log` | no | read the wiki |
| `graph [-o FILE] [--cwd PATH] [--anon] [--open]`, `serve`, `tui` | no | the pages and their links as one HTML page; a local web view; a terminal view |
| `note`, `notes` | no | save a fact; list notes not folded yet |
| `pending [--project CWD] [--mark-done ID --why TEXT]` | no | open work from pages and notes, by who acts |
| `status`, `doctor`, `lint [--fix]`, `verify` | no | state, install check, page checks, import fidelity |
| `notes-audit [--since DATE] [--top N]` | no (`--judge N`: yes) | did every saved note reach a page |
| `recall-eval [-n N] [--no-dejavu]` | for new questions | how often context and search find the right page |
| `history`, `diff`, `undo` | no | git history per page; revert a pass |
| `sync` | no | commit notes, pull, push |
| `install [target...] [--remove] [--dry-run]` | no | wire the CLI into this machine; targets: `bin`, `claude-code`, `codex`, `droid`, `opencode`, `pi`, `omp`, `agy`, `skill`, `schedule` |
| `hook claude\|droid\|codex\|agy\|text` | no | the memory block in one agent's hook format; session hooks run it |
| `mcp`, `serve-api` (Rust build only) | no | a read-only MCP server on stdio; serve this wiki to other machines |
| `import`, `fold`, `dream`, `nightly`, `bootstrap` | yes | compile memory files; fold notes; read sessions; the scheduled pass; first pages from sessions |

`wiki --help` and the top of `wiki.py` list every flag.

## Limits

- Without dejavu, `wiki search` matches words only. Search by meaning needs dejavu, described in [Search by meaning with dejavu](#search-by-meaning-with-dejavu).
- A model rewrites pages, so a fold can drop or blur a detail. `wiki verify`, `wiki diff` and `--page` notes exist for that reason.
- The token estimate comes from one import with one model. Yours will differ.
- Token and cost totals in `wiki status` are known only with the omp runner.
- macOS, Linux and Windows. On Windows the model passes run without a sandbox (see [Windows](#windows)).
- Claude Code keeps its own memory files as well. The hook tells the agent to save with `wiki note`; `wiki import --refresh-all` picks up anything it still writes to those files.

## Tests

```sh
python3 -m unittest discover -s tests   # or: make test
make check                              # the tests plus the full Rust and Python parity run (needs make rust)
```

The tests build a temporary home, wiki and memory tree and use `tests/fake_omp.py` in place of a model. They cover planning, parallel batches and merging, resume, the ledger, gating, redaction, the macOS sandbox, notes, folding and its fact checks, page merges, undo and redo, sync between two clones, search with a fake dejavu, `pending`, `notes-audit`, `recall-eval`, `serve`, the graph page, the installers, each agent's hook format, the OpenCode and Pi adapters (when `node` and `bun` exist) and the nightly pass. With a Rust build present they also run the MCP server end to end and a quarter of the parity cases.

## License

MIT
