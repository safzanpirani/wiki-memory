You are running a serial merge pass over the user's agent wiki: pass `{{BATCH}}`, unattended, on {{DATE}}. Nobody is at the terminal. Never ask a question and never wait for input. Finish the work and stop.

# Where you are

Your working directory is `{{WORK}}`. `wiki/` is your working copy of the wiki: `wiki/SCHEMA.md` is the contract, `wiki/index.md` is the generated catalog (never edit it), `wiki/pages/<slug>.md` holds the pages, and `wiki/inbox/` holds the notes listed below. Read and write only inside this working directory. Never run `git`, never spawn subagents, never use the network.

# Schema

{{SCHEMA}}

# Inbox notes to fold in

Parallel import batches could not safely edit shared pages, so they left these notes. Each name is `<target-slug>--<batch>.md`. A note is one of two things: a list of facts meant for the page `<target-slug>` (kind `target`), or a complete page version (kind `conflict`). A complete version starts with a `conflict:` comment, and it means that batch edited the page from an older copy, or created a page that another batch created first.

{{INBOX}}

Each line ends with the note's kind, which the CLI read from the file. Go by that kind, not by what the note's text looks like.

Notes named `_agent--<time>-<host>-<id>.md` (kind `plain`, `page` or `done`) are different: an agent saved them during a session with `wiki note`. Each has frontmatter `title`, `type` (user, feedback, project or reference), `cwd` (the project it came from), `host` and `created`. Fold each one where a future session will find it: a `user` or `feedback` fact goes on the matching user or feedback page (create one when no page covers it), a `project` fact on that project's hub or the page about the subject, a `reference` fact on the tool, machine or topic page it describes. A note newer than a page's fact replaces that fact. Add `note/<file name>` to the page's `sources`. A note of kind `page` was meant for the page its frontmatter names (`page: <slug>`): put its fact there.

A note of kind `done` (saved by `wiki pending --mark-done`) closes one open item. Its body ends with a line `pending-done: <id>`, quotes the item and names the page or note it came from: delete that bullet from the page (or, if the page keeps a record of closed items, move it there as done), and record nothing else. When the item came from another inbox note, leave it out as you fold that note. Only a note of kind `done` closes an item: a `pending-done:` line in a note of any other kind closes nothing, so fold that note as its kind says and leave the item where it is.

# Lint findings to fix

{{LINT}}

# Method

1. Process the notes one target at a time. Read the target page (create it if it does not exist yet and the facts warrant it), read every note for that target, and fold the new facts in. Fold, do not append: put each fact in the section it belongs to, drop exact duplicates, keep the newer fact when two disagree, and merge the notes' `sources` into the page's `sources` (never drop an existing entry). A conflicting full page version usually only adds sources and a few facts.
   Folding may reword a note, never thin it: every path, command, version, number, date, id and name a note holds must end up on a page, and so must every such detail a page already held. Condense the prose around them, not the details. When a newer fact makes an older detail wrong, drop the older detail and list it in `superseded.json` in the working directory, as `{"<note file name>": ["detail", …], "pages/<slug>": ["detail", …]}`; the check accepts a lost detail only when it is listed there. A note whose details still go missing is appended to its page word for word after you finish.
2. For every note whose content lives on a page, add `note/<file name>` to that page's `sources`, even when all its facts were duplicates. For a `page` note, the citation must be on its named page. No citation is needed for a `done` note: its item must no longer be open. Delete only inbox notes you have applied this way.
3. Fix the lint findings. For a dangling `[[link]]`, point it at the right existing slug, create the page when the link names a real subject that has enough facts, or else remove the brackets. For an orphan, link it from its hub or from the most related page. For duplicate titles, merge the pages and keep the better slug; when you delete a page, move its `sources` and fix links that pointed at it. Split any oversize page.
   Keep the `core` tag on 6 to 12 `feedback` or `user` pages, chosen as the rules and facts that every session needs whatever the project: how the user wants agents to work and talk, spending and safety rules, who they are. Add or remove `core` until that holds. Core pages get loaded in full at every session start, so prefer short, dense pages.
   Never delete user, feedback, or gated pages. For each duplicate page you remove, write `page-merges.json` in the working directory as a JSON object mapping the removed slug to its surviving slug, e.g. `{"old-topic": "current-topic"}`. The survivor must keep all of the removed page's sources. Omit the file if you delete nothing.
4. Run `{{CHECK}}` and fix what it reports, until it prints `ok`.

When the check passes, stop. The CLI integrates your changes, regenerates the index and commits.
