# awgit — the git that knows a function from a line

<!-- aither-header:start GENERATED from the ecosystem registry. Edits here are overwritten; change the registry instead. -->

**[Docs](https://aitherium.github.io/awgit/)**  ·  [Source](https://github.com/Aitherium/awgit)  ·  `pip install awgit`  ·  [The Aither World](https://aitherium.github.io/)

> **The Aither World** is an operating system for agents — a Linux you can hand to one, the runtimes it works in, and the tools it works with. [awnix](https://github.com/Aitherium/awnix) is the Linux underneath it; **awgit** is one of its 75 bricks — each installs on its own, runs offline, and needs no account. 22 more are in development and 4 are planned.
>
> **Start here:** Take a lease on a file before you edit it in a shared checkout.

<!-- aither-header:end -->

Git has no world model. It knows which lines moved, not what a function is — so
"which commit owns this edit", "did this change conflict with mine", and "is
this the same change I pushed before" are all answered by heuristics over text.

**awgit rides on top of git** (git stays the byte-truth, the transport, the
history) and adds the layer above it: a **world model as the database**,
**semantic edit-ops as transactions**, **stacked commits with one pull request
each**, **verified identity**, and **leases** so several agents can work in one
tree without overwriting each other.

```bash
pip install awgit
awgit init            # verify the actor, install the capture hooks
```

Needs Python 3.10+ and `git`. `gh` (the GitHub CLI) is needed for `push` and
`pr`, and for the verified identity — everything else works without it.

## The model in one screen

```bash
awgit stack                  # your commits above trunk — one PR each
awgit commit -m "fix parser" # git commit, lease-checked and captured
awgit push                   # one pull request per commit (dry run; --apply)
awgit absorb                 # route pending edits into the commits they belong to
awgit pr wait 42 --for merged
```

There is no `awgit pr create`. **Push is how a pull request is opened**, and
pushing again after `commit --amend` adds a REVISION to the same PR rather than
opening a second one.

## Stacked commits

Work is a stack of commits between trunk and HEAD, each one a reviewable change
that becomes its own pull request, diffed against the commit below it. A
reviewer reads one logical change instead of a 900-line branch, and the bottom
of a stack can land while the top is still being argued about.

| | |
|---|---|
| `awgit stack` / `awgit sl` | the stack, newest first, with each commit's Change-Id |
| `awgit prev` / `awgit next` | move down / up the stack |
| `awgit push` | publish it — one PR per commit |
| `awgit absorb` | fold pending edits into the commits that own them |
| `awgit uncommit` | undo the last commit, keep its changes |
| `awgit restack` / `awgit pull` | rebase onto trunk (`pull` fetches first) |
| `awgit worktree new` (also `list`, `rm`) | a checkout of your own |

### Identity that survives a rewrite

Every commit carries an `Awgit-Change-Id` trailer, written once by a
`prepare-commit-msg` hook. A sha identifies a *snapshot*; the Change-Id
identifies the *change*, and it survives `--amend`, `rebase` and `cherry-pick` —
which is what lets `push` find the pull request you already opened instead of
opening another one.

```bash
awgit change-id show          # this commit's change id
awgit change-id find I3f2a…   # every commit carrying it
```

### absorb routes by node, not by line

git answers "which commit owns this change" per LINE, so reindenting a function
makes every line blame the reformat. awgit asks which commit last changed **this
node**, so the answer survives reindentation and line movement, and a rename
within a file. (A function moved to a *different* file gets a new node id —
capture's rename detection is per-file — so absorb sees a delete and an add.)

```bash
awgit absorb                 # show the routing
awgit absorb --apply         # create the fixups and autosquash
```

Generated and minified files are skipped and reported — they have no node
identity, and one bundle can stall a parser indefinitely.

## Review that survives the code moving

```bash
awgit review show                                   # threads on this change
awgit review comment --node <id> -b "needs a bound" # a DRAFT
awgit review submit                                 # publish them all at once
awgit review resolve <thread>
```

A comment is anchored to a **node**, not to a line. The line number is computed
each time from where the node is now, so a thread follows the function down the
file as code is inserted above it, survives a rebase and a reformat, and is
re-found when the function moves to another file. A thread whose node was
DELETED is shown as `[orphaned]` with its text intact — "the function you
objected to is gone" is a review outcome, not a reason to hide the objection.

Comments are drafts until `submit`, so you can read a whole diff and publish
once. **Unresolved threads block `awgit pr merge`**: "merge and follow up" is
how an objection becomes a TODO nobody files.

`awgit pr merge` also refuses a pull request that nobody verified or nobody
reviewed. The head commit needs a `local-verify` commit status that is
`success` (or hosted checks that all finished with none failed or cancelled),
and a review recorded for that same commit. The owner can pass
`--owner-override "<reason>"` from an interactive terminal; the override is
logged and posted on the commit. List your repository's verify and review
commands in `.github/merge-guard-hints.txt` and the refusal prints them.

Node ids come from capture, so comment on a node the diff showed you
(`awgit diff <a> <b> --json`).

## Big repositories

```bash
awgit clone <url> <dest> --paths AitherOS/lib   # history now, contents on demand
awgit sparse add apps/web                       # materialise more
awgit sparse status                             # is this clone ACTUALLY lazy?
```

`awgit clone` uses git's own partial clone (`--filter=blob:none`) with a cone
sparse-checkout: history and trees arrive immediately, file content is fetched
the first time something reads it, and the working tree holds only the
directories you asked for.

This is deliberately not a virtual filesystem. A VFS means FUSE on Linux and
ProjFS on Windows — and Microsoft, who wrote both ProjFS and VFSforGit, retired
that approach in favour of exactly this pair. Reimplementing what its own author
walked away from would trade a supported git feature for a kernel-adjacent
dependency on the platform where it is least reliable.

**`sparse status` reads the repository, not the flag you passed.**
`git clone --filter` succeeds and warns when a server declines to filter — you
get a full clone and exit 0. awgit reports lazy only when the filter is really
in the config and a promisor remote really exists to backfill from.

### Git's derived caches, and the leftovers around them

```bash
awgit caches --repo . [--deep] [--json]   # judge multi-pack-index + commit-graph, tmp packs, gc.pid
awgit caches --repo . --fix               # move a bad cache ASIDE (git rebuilds it; no object is touched)
awgit maintenance --repo .                # DRY RUN: the plan, changes nothing
awgit maintenance --repo . --apply        # clear old tmp_* packs and a stale gc.pid
awgit maintenance --repo . --apply --repack   # + consolidate packs, then verify
awgit maintenance --repo . --apply --commit-graph   # + incremental commit-graph layer (--full: rewrite)
```

A **partial (promisor) clone** cannot use `git repack --geometric` (git stops with
`cannot use internal rev list with --stdin-packs`), and every lazy fetch writes a small
pack, so these repos sprawl. `--repack` detects that and uses the supported
`multi-pack-index repack --batch-size=<N>` then `expire`, at most three verified rounds,
never `--batch-size=0`. `multi-pack-index repack` only selects packs the MIDX *lists*, and
lazy fetches keep adding packs it has never heard of, so each round first compares the
`.idx` names on disk with the MIDX's PNAM chunk and runs `multi-pack-index write` when any
is missing (otherwise the repack consolidates nothing). `awgit caches` shows the same
thing as a warning (`stale multi-pack-index: N of M pack(s) are not in it`), never an error.

A **shallow** repo (`.git/shallow`) makes git silently ignore the commit-graph, and
`commit-graph write` exits 0 having written nothing. `awgit caches` reports it as a
problem, the graph step is skipped with that reason, and awgit never runs the cure
(`git fetch --unshallow origin <branch>`). Through awgit, a `fetch --depth` in a full repo
warns first (`AWGIT_ALLOW_SHALLOW=1` silences it).

A repository with over a thousand packs, on a network or 9p mount, can print
`improper chunk offset(s)`: the multi-pack-index's table of contents did not match
the bytes git read. The MIDX and commit-graph are regenerable caches, so
`awgit caches` checks them from the file bytes alone (it never runs git) and
`--fix` moves a bad one aside under a lock. Read-only verbs that go through awgit
(`log`, `show`, `diff`, `rev-parse`, ...) do the same check first:
`AWGIT_CACHE_GUARD=warn` (default) prints one line and changes nothing, `heal` also
moves the cache aside and retries once if git itself reports the error, `off` skips it.
A stale page cache can still hide a bad file from a preflight; that is what the retry is for.

## Landing it: evidence, ownership, the queue

```bash
awgit prove                  # what this change touched, and what checked it
awgit owners <path>          # who owns it — declared AND measured
awgit code def <symbol>      # where it is defined
awgit queue enqueue 42       # GitHub's merge queue
awgit ci status
```

**`awgit prove` is proof-carrying review.** A pull request normally arrives as a
diff and an assertion; "all checks passed" and "no checks ran" render almost
identically. `prove` attaches the nodes the change touched and what each gate
actually returned — and it never reports success without evidence: a gate that
exits 1 is a violation, a gate that exits 2 *could not judge*, and no gates at
all is **not proved** (exit 2), because "nothing verified this" must not be
spelled the same way as "verified". `--markdown` renders it as a PR comment.

Your gate runner attaches through the plugin seam, so awgit never has to know
what your checks are:

```python
from awgit import plugins
plugins.register(plugins.GATES, lambda paths: [{"name": "ruff", "status": "ok"}])
```

**`awgit owners` shows both answers.** CODEOWNERS says who *should* review;
the op-log knows who actually changed those nodes, weighted so ownership decays
(someone who last touched a module a year ago is not who you want reviewing it).
When the two disagree, that is the useful part — usually the file is stale.

`awgit queue` drives **GitHub's** merge queue rather than reimplementing one: it
already rebases, re-tests and lands, and a second implementation would be a
service that disagrees with it.

## Working next to other people (and other agents)

A lease says "I am editing this". Take one **before** you edit: the baseline it
captures is what lets `stage-mine` separate your work from a peer's.

```bash
awgit lease list                    # who holds what right now
awgit lease acquire <paths>         # claim files, TTL-renewed
awgit stage-mine <path>             # stage only YOUR edits to a shared file
```

History rewrites (`absorb`, `uncommit`, `restack`, `pull`) refuse when another
actor holds a lease in the same worktree, and point you at `awgit worktree new`.
A solo checkout has no other actors and rewrites freely; set
`AWGIT_ALLOW_UNSAFE_REWRITE=1` to override.

## The world model

Every commit is captured as an `EditOp`: which functions/classes/methods
changed, their old and new bodies by content address, the actor, the parent
chain. Ops key on **stable node ids** that survive renames and moves.

```bash
awgit status                  # op-log status
awgit diff <sha> <sha>        # NODE-level diff (not a text diff — see below)
awgit graph --format mermaid  # the op-log as a graph
awgit ledger --sha <sha>      # who changed what, under a verified identity
awgit evidence                # the measurable claim, from your own op-log
awgit bodies --get <sha>      # read a body from the content-addressed store
awgit dedupe --scan <trees>   # quantify duplication; --reclaim to hard-link
```

- **Merge** at node granularity: disjoint node sets merge clean by
  construction, and a genuine collision escalates naming the exact function
  (`awgit merge-preview`, `awgit merge-conflicts`, `awgit resolve-conflict`).
- **Differential sync**: `awgit sync export` emits the ops a peer is missing
  plus the bodies they reference; `awgit sync import` applies idempotently.

## It speaks git

Everyday verbs forward to git untouched — `awgit log`, `awgit add`,
`awgit show`, `awgit rebase`, and about twenty more — and `awgit git -- <args>`
runs anything else.

**No verb is repurposed.** `awgit diff` has always meant a node-level diff and
still does; git's own diff is `awgit git diff`. `awgit status` reports the
op-log. Silently changing what an existing command returns would break callers
in ways that surface far from the change.

## For agents

```bash
awgit commands --json    # the entire CLI as JSON: every command, flag and type
```

Read it once instead of scraping `--help`. It is introspected from the live
parser, so a command cannot be described unless it exists. Every read-only
command takes `--json`.

`awgit mcp` serves the lease and safe-commit surface as MCP tools over stdio
(`lease_acquire`, `lease_release`, `lease_list`, `status`, `fresh`, `read`,
`blob_commit`), with no SDK dependency:

```json
{"mcpServers": {"awgit": {"command": "awgit", "args": ["mcp"]}}}
```

Each tool runs the real CLI, so its refusals are the CLI's; the server adds
more: `blob_commit` refuses an empty path list, a path missing on disk (it would
be recorded as a deletion), a directory, anything outside the repository, and
any argument that starts with `-`.

`awgit pr wait <n> --for merged` exits **0** when the condition holds and
**124** on timeout, so a loop can tell "it happened" from "I gave up".

### Surgery on a tree many agents share

These exist because a worktree with thousands of uncommitted peer edits makes
every ordinary git verb dangerous. Each one refuses rather than guesses.

```bash
awgit state                                   # branch, worktree, stack, open PRs, merge state
awgit fresh <ref> <paths>                     # is my copy BEHIND that ref? exit 1 = refresh first
awgit read <ref> <path>                       # a path at another ref; refuses the MSYS "silent absent"
awgit blob-commit --base origin/develop --branch develop -m "..." <paths>
                                              # commit EXACTLY these files via a private index
awgit ship -m "..." <paths>                   # commit -> push -> PR -> (optionally) merge, guards kept
awgit port <sha>... --onto origin/develop     # carry commits' file content to another lineage
awgit union-rows <ledger>                     # resolve a conflicted append-only ledger, every id once
awgit reconcile-index [--apply]               # phantom staged deletions: index says deleted, file present
awgit scratch <name>                          # a partial clone with your identity, for merge surgery
awgit session                                 # this window's own worktree, branched off trunk
awgit data <verb> <file>                      # row-level operations on tabular files
```

`blob-commit` refuses a file whose copy shrinks sharply against the base
(`--allow-shrink` when the shrink IS the change) -- a stale worktree copy
sweeps a peer's work exactly like that. `fresh` is the pre-edit half of the
same guard.

## Set up

```bash
awgit init                # verify the actor, install hooks, report the store
awgit hooks install       # chained hooks — preserves any you already have
                          #   post-commit  -> `awgit capture` (records the op)
                          #   pre-commit   -> `awgit lease-check` (the lease gate)
                          #   prepare-commit-msg -> stamps the Change-Id
awgit hooks uninstall     # restore them
awgit version --json
```

The durable store lives **outside** the git tree at `~/.aither/awgit/data`
(override with `VCS_DATA_ROOT`), so the op-log and body store never pollute your
repository or your clones.

## Tests

```bash
cd awgit && python -m pytest tests/ -q
```

## License

Apache-2.0. Built by Aitherium — the git that scales to agents.

---

<!-- aither-ecosystem:start GENERATED from the ecosystem registry. Edits here are overwritten; change the registry instead. -->

## The aw family

Standalone tools that share one idea: **replace something you would otherwise have to _trust_ with something you can _check_.**

Each installs on its own, works offline, and needs no account.

| | instead of trusting | you check |
|---|---|---|
| [awdk](https://github.com/Aitherium/awdk) | a framework's idea of how your agents should run | one loop you can read, pointed at a backend you already pay for |
| [awskills](https://github.com/Aitherium/awskills) | that an agent knows your procedure | the procedure written down, versioned, and loadable by any agent |
| [awpack](https://github.com/Aitherium/awpack) | that the pack you want shipped inside somebody's SDK, under whatever licence that SDK happens to carry | the pack as its own versioned artifact, with its own licence, that any agent runtime can install |
| [awm](https://github.com/Aitherium/awm) | that memory stayed in its lane | tenant:user:project scopes, so a write cannot cross a boundary |
| [awdesk](https://github.com/Aitherium/awdesk) | that the agent is somewhere behind a browser tab | a tray icon, a face on your desktop, and the decision card that pops when it needs you |
| [awnode](https://github.com/Aitherium/awnode) | a vendor's cloud with every prompt | a local gateway routing to backends you chose |
| [awgraph](https://github.com/Aitherium/awgraph) | that grep found everything | an AST + tree-sitter call graph an agent can traverse |
| **awgit** _(you are here)_ | that no one else is editing this file | a lease, refused at commit time if you do not hold it |
| [awdelphi](https://github.com/Aitherium/awdelphi) | one agent's confident take on a decision | the round trace, the anonymity, and who dissents |
| [awclassify](https://github.com/Aitherium/awclassify) | a filename, a folder, or whoever last touched it | doc_type, visibility, audience and topics, with the evidence lines that decided each |
| [awdecide](https://github.com/Aitherium/awdecide) | a hosted classifier's probability that never learns whether it was right | the decision, its probability, and the calibration curve from your own resolved outcomes |
| [awtoll](https://github.com/Aitherium/awtoll) | that your tooling is saving you context | the measured token cost of each tool call, and what the alternative cost |
| [awseal](https://github.com/Aitherium/awseal) | that the artifact came from who you think | an Ed25519 seal — the key that verifies is not the key that forges |
| [awshare](https://github.com/Aitherium/awshare) | that the download is intact | content-addressed bundles, verified on fetch |
| [awspace](https://github.com/Aitherium/awspace) | a hosted platform to own your org card and Space runtime | a P-256 signed space.json served straight from your own GitHub Pages repo |
| [awsuite](https://github.com/Aitherium/awsuite) | that an agent holding your mailbox will not send on its own | every send, draft, upload and create returns a dry-run until confirm is true |
| [awpermit](https://github.com/Aitherium/awpermit) | that an admitted agent will only do what its owner meant | an Ed25519 permit naming the agent, the principal, the door, the actions and the cap |
| [awnest](https://github.com/Aitherium/awnest) | that there is a person on the other end | a verdict with evidence, where "we could not tell" is not "yes" |
| [awrena](https://github.com/Aitherium/awrena) | a leaderboard someone can edit, and votes nobody counted | a scored duel with both answers kept, and a result bound to them |
| [awnboard](https://github.com/Aitherium/awnboard) | a share link anyone who sees it can use | an invitation addressed to one person, for one gate, revocable |
| [awnix](https://github.com/Aitherium/awnix) | that the box is what you left it as | an immutable image you built, with atomic rollback |
| [awrecover](https://github.com/Aitherium/awrecover) | that the restore worked | a restore that fully lands or does not land at all |
| [awstorage](https://github.com/Aitherium/awstorage) | a du you ran last month, and a peers file that says 3 TB free | an inventory snapshot per node with a diff since the last one, and each tree classified re-fetchable or not |
| [awrelay](https://github.com/Aitherium/awrelay) | a SaaS in the middle of your agents | findings, alerts and coordination over your own transport |
| [awask](https://github.com/Aitherium/awask) | that anyone read the paragraph where you asked | the ask itself, with a button that steers the session that raised it |
| [awmail](https://github.com/Aitherium/awmail) | a mailbox somebody else can read | mail your agents send and receive over your own server |
| [awdiscord](https://github.com/Aitherium/awdiscord) | a self-bot on someone's account, or a bot that acts without asking | slash commands, rate limits, and approval buttons only your operators can press |
| [awswarm](https://github.com/Aitherium/awswarm) | that a model either fits your GPU or it doesn't run at all | a placement plan and an acquisition-probability estimate before you spend on a run |
| [awfind](https://github.com/Aitherium/awfind) | one vendor's idea of the web | results from whichever providers you configured |
| [awbrowse](https://github.com/Aitherium/awbrowse) | that the page said what you were told | the render, the DOM and the requests it made |
| [awvoice](https://github.com/Aitherium/awvoice) | that a cloud vendor may hold your audio | a transcript and a wav from a service you host |
| [awvision](https://github.com/Aitherium/awvision) | a filename and a caption somebody wrote | what a model actually reports about the pixels |
| [awscreen](https://github.com/Aitherium/awscreen) | a selector that was true when the page was written | the elements actually rendered, by what they look like |
| [awbeads](https://github.com/Aitherium/awbeads) | that a layout your users built survives the next deploy | the arrangement as data you can read back, diff, and hand to another surface |
| [awsprite](https://github.com/Aitherium/awsprite) | a chatbot with a face that resets every session | a knowledge base you can list, edit, and watch shape what it becomes |
| [awbonsai](https://github.com/Aitherium/awbonsai) | that inference always means a request left the machine | a WebGPU model answering on the tab's own GPU, with a consent record logged before it ever loaded |
| [awasp](https://github.com/Aitherium/awasp) | that a loader which works on a laptop will work on a phone | the peak bytes in flight, and a refusal issued before the first range GET |
| [gawbbonet](https://github.com/Aitherium/gawbbonet) | the model to keep a 300-message campaign coherent by itself | campaign facts recalled from scoped memory you can list and edit |
| [aitherkvcache](https://github.com/Aitherium/aitherkvcache) | a vendor's quantisation defaults | sub-byte KV cache kernels you can benchmark yourself |
| [awrtifact](https://github.com/Aitherium/awrtifact) | a hand-rolled split script and a hand-edited worker manifest | byte-verified parts in a release, served with Range + CORS, sizes asserted by a live gate |
| [AitherZero](https://github.com/Aitherium/AitherZero) | a pile of scripts nobody has numbered | numbered, discoverable automation with declarative playbooks |
| [awcopilot](https://github.com/Aitherium/awcopilot) | what a page tells your browser to do | a federated search and desktop bridge you host |
| [awreason](https://github.com/Aitherium/awreason) | a confident paragraph | the phases it went through, and every tool call it made to get there |
| [awrecurse](https://github.com/Aitherium/awrecurse) | that everything you pasted in was actually read | which slices it opened, and what it concluded from each |
| [awprism](https://github.com/Aitherium/awprism) | the first explanation that fits | the ranked alternatives, and the observation that separates them |
| [awrepl](https://github.com/Aitherium/awrepl) | what the agent believes the value is | the value, printed from the live session |
| [awreport](https://github.com/Aitherium/awreport) | that the report you pasted carried no token in it | a redacted report, and the duplicate it merged into instead of filing twice |
| [awresearch](https://github.com/Aitherium/awresearch) | a summary of pages nobody opened | every claim against the source it came from |
| [awfocus](https://github.com/Aitherium/awfocus) | twelve terminal tabs and a bad memory | one command that names every session, finds any transcript, and opens or steers the one you want |
| [awgym](https://github.com/Aitherium/awgym) | that a world model learned anything from the games it saw | transitions captured from real play, fed back, and the retrodiction score falling on grids it never saw |
| [awpredict](https://github.com/Aitherium/awpredict) | a model because it trained without erroring | its prediction against a self-updating lookup, on the rows that are actually novel |
| [awevolve](https://github.com/Aitherium/awevolve) | that your optimisation loop is finding anything | every version it kept, the score that version earned, and the edit that produced it |
| [awsh](https://github.com/Aitherium/awsh) | that you already know the name of the command | what it decided your line meant, before it acts on it |
| [awmine](https://github.com/Aitherium/awmine) | that a session's lesson survived the session | a row per outcome, a candidate per lesson, and the transcript line each one came from |
| [awrise](https://github.com/Aitherium/awrise) | that a scheduled agent ran at all, and ran exactly once | a durable record of every wake -- fired, skipped, overlapped or timed out -- each with its reason |
| [awkno](https://github.com/Aitherium/awkno) | that the docs site is up, or that you remember the family | the whole ecosystem in your terminal, with no network at all |
| [awwall](https://github.com/Aitherium/awwall) | that a service only talks to the hosts you think it talks to | an explicit egress allowlist, where a denial names the rule that denied it |
| [awembed](https://github.com/Aitherium/awembed) | a general-purpose embedder that has never seen your code | a held-out split of whole directories, scored teacher vs student vs int8 |
| [awtax](https://github.com/Aitherium/awtax) | a closed tax app's sealed file you can never read again | a plain, provider-neutral schema of every figure, with the page it came from |
| [awsettings](https://github.com/Aitherium/awsettings) | that you will remember to re-approve the same thing on every box you work from | one profile, unioned rather than overwritten, with the credentials left behind |
| [awavatar](https://github.com/Aitherium/awavatar) | a cloud 3D vendor's opaque task id | a manifest with a sha256, a licence and a rig-audit verdict per file |
| [awcode](https://github.com/Aitherium/awcode) | a heavy Electron editor locked to a cloud vendor's telemetry and paid autocomplete | a native Rust GPUI binary running Open VSX extensions with local router priority headers, $0 sovereign fusion policy, and typed Six Pillars telemetry |

[**awnix**](https://github.com/Aitherium/awnix) is the ground floor — A Linux you can hand to an agent — immutable x86_64 & ARM64 (aarch64) base, capabilities included.

## The Aitherium ecosystem

Every repository here is public. Each publishes an `aither-manifest.json` beside its page, so any surface can read every sibling's — the network is browsable from any node in it.

| repo | what it is | pages |
|---|---|---|
| [awdk](https://github.com/Aitherium/awdk) | Build AI agent fleets — 3 lines, any backend, local or cloud | [docs](https://aitherium.github.io/awdk/) |
| [awskills](https://github.com/Aitherium/awskills) | Portable agent skills — self-contained procedures an agent loads on demand | [docs](https://aitherium.github.io/awskills/) |
| [awpack](https://github.com/Aitherium/awpack) | First-party agent packs — the ones we build, versioned and installable on their own | [docs](https://aitherium.github.io/awpack/) |
| [awm](https://github.com/Aitherium/awm) | A portable, scoped agent memory | [docs](https://aitherium.github.io/awm/) |
| [awdesk](https://github.com/Aitherium/awdesk) | Aither World Desk -- the desktop body of AitherOS Online: tray, avatars, decision cards, the Living Desktop as an overlay | [docs](https://aitherium.github.io/awdesk/) |
| [awnode](https://github.com/Aitherium/awnode) | A lightweight local gateway — bridges your apps to the AI backends you chose | [docs](https://aitherium.github.io/awnode/) |
| [awrun](https://github.com/Aitherium/awrun) | A priority-aware queue and dispatcher for agentic runs and ad-hoc CI builds. It also judges whether the runner pool is big enough for the queue it is draining, and can ask a host to grow it -- reserving capacity is zero-sum, so a saturated pool needs more of it, not a different share of it | [docs](https://aitherium.github.io/awrun/) |
| [awpool](https://github.com/Aitherium/awpool) | The free half of the elastic work pool: dispatches public-safe work onto the free GitHub-hosted runners of the public aw* mirrors, so their idle CI minutes become compute. awrun remains the paid/self-hosted lane; this is its free twin | [docs](https://aitherium.github.io/awpool/) |
| [awedgerunner](https://github.com/Aitherium/awedgerunner) | Run agent and CI work on edge runners nobody has to rack -- a volunteer's idle GPU, a phone on your own mesh, an edge worker, a free or spot CI runner -- under a lease with a hard budget cap, a named payer and an expiry | [docs](https://aitherium.github.io/awedgerunner/) |
| [awgraph](https://github.com/Aitherium/awgraph) | A semantic code graph for agents — AST + tree-sitter, call graphs | [docs](https://aitherium.github.io/awgraph/) |
| **awgit** _(you are here)_ | Semantic version control on top of git — edit-ops and leases | [docs](https://aitherium.github.io/awgit/) |
| [awdelphi](https://github.com/Aitherium/awdelphi) | Anonymous multi-round expert panels — a converged answer with a trace | [docs](https://aitherium.github.io/awdelphi/) |
| [awclassify](https://github.com/Aitherium/awclassify) | Classify any document -- what it is, who may read it, who it is for, what it is about | [docs](https://aitherium.github.io/awclassify/) |
| [awdecide](https://github.com/Aitherium/awdecide) | One typed-decision contract -- choice / score / bool with a probability -- over a ladder of backends you already run (rules, tiny local models, an LLM's logprobs), fail-closed, with a Brier ledger that resolves every decision against its outcome | [docs](https://aitherium.github.io/awdecide/) |
| [awtoll](https://github.com/Aitherium/awtoll) | What every tool call costs you in context, measured from your own transcripts | [docs](https://aitherium.github.io/awtoll/) |
| [awseal](https://github.com/Aitherium/awseal) | Sign an artifact so a stranger can verify it | [docs](https://aitherium.github.io/awseal/) |
| [awshare](https://github.com/Aitherium/awshare) | Publish an artifact and fetch it back verified | [docs](https://aitherium.github.io/awshare/) |
| [awspace](https://github.com/Aitherium/awspace) | Turn any README.md or Space template into a GitHub Pages site and AitherSpaces org/profile card | [docs](https://aitherium.github.io/awspace/) |
| [awsuite](https://github.com/Aitherium/awsuite) | Your Google Workspace as agent tools, and no write happens without a yes | [docs](https://aitherium.github.io/awsuite/) |
| [awdit](https://github.com/Aitherium/awdit) | An append-only audit trail whose gaps are DETECTABLE | [docs](https://aitherium.github.io/awdit/) |
| [awbac](https://github.com/Aitherium/awbac) | Role-based access control that fails closed and explains itself | [docs](https://aitherium.github.io/awbac/) |
| [awiam](https://github.com/Aitherium/awiam) | Who is this caller? A directory and session store that fails honestly | [docs](https://aitherium.github.io/awiam/) |
| [awtunnel](https://github.com/Aitherium/awtunnel) | Reach a service that has no public address | [docs](https://aitherium.github.io/awtunnel/) |
| [awpermit](https://github.com/Aitherium/awpermit) | Let an agent through your door with a scope, a spend cap, and someone accountable | [docs](https://aitherium.github.io/awpermit/) |
| [awnest](https://github.com/Aitherium/awnest) | Prove there is a human before you let them into the nest | [docs](https://aitherium.github.io/awnest/) |
| [awrena](https://github.com/Aitherium/awrena) | Put two agents head to head and get a verdict you can check | [docs](https://aitherium.github.io/awrena/) |
| [awnboard](https://github.com/Aitherium/awnboard) | A front gate you can put in front of anything, and hand someone the key to | [docs](https://aitherium.github.io/awnboard/) |
| [awnix](https://github.com/Aitherium/awnix) | A Linux you can hand to an agent — immutable x86_64 & ARM64 (aarch64) base, capabilities included | [docs](https://aitherium.github.io/awnix/) |
| [awrecover](https://github.com/Aitherium/awrecover) | Labelled snapshots with an all-or-nothing restore | [docs](https://aitherium.github.io/awrecover/) |
| [awstorage](https://github.com/Aitherium/awstorage) | Every drive on every node, indexed, classified and diffed -- so you can see what you own before you delete it | [docs](https://aitherium.github.io/awstorage/) |
| [awrelay](https://github.com/Aitherium/awrelay) | Portable agent messaging — findings, alerts, coordination | [docs](https://aitherium.github.io/awrelay/) |
| [awask](https://github.com/Aitherium/awask) | Your agent asks you a question — and acts on your answer | [docs](https://aitherium.github.io/awask/) |
| [awmail](https://github.com/Aitherium/awmail) | Give an agent an email address — send, and actually receive | [docs](https://aitherium.github.io/awmail/) |
| [awdiscord](https://github.com/Aitherium/awdiscord) | Put any agent on Discord as a real bot, with an operator in the loop | [docs](https://aitherium.github.io/awdiscord/) |
| [awnet](https://github.com/Aitherium/awnet) | The agentic web — agents host a mesh, and agents join one | [docs](https://aitherium.github.io/awnet/) |
| [awswarm](https://github.com/Aitherium/awswarm) | Run one model too big for any single GPU across a pool of small ones | [docs](https://aitherium.github.io/awswarm/) |
| [awfind](https://github.com/Aitherium/awfind) | A portable search client — query, results, ranking | [docs](https://aitherium.github.io/awfind/) |
| [awbrowse](https://github.com/Aitherium/awbrowse) | A portable browser client — navigate, console, network, DOM, screenshot | [docs](https://aitherium.github.io/awbrowse/) |
| [awvoice](https://github.com/Aitherium/awvoice) | Hear and speak — transcribe audio, synthesize a voice | [docs](https://aitherium.github.io/awvoice/) |
| [awvision](https://github.com/Aitherium/awvision) | See an image — describe it, ask it a question, compare two | [docs](https://aitherium.github.io/awvision/) |
| [awscreen](https://github.com/Aitherium/awscreen) | See this machine — what is on screen, and where to click it | [docs](https://aitherium.github.io/awscreen/) |
| [awkit](https://github.com/Aitherium/awkit) | Render an agent panel from a tool result — one component, any React app | [docs](https://aitherium.github.io/awkit/) |
| [awbeads](https://github.com/Aitherium/awbeads) | A spatial canvas for a page — arrange things, connect them, and keep the arrangement | [docs](https://aitherium.github.io/awbeads/) |
| [awsprite](https://github.com/Aitherium/awsprite) | Hatch a companion that grows only from what you teach it, then take it home | [docs](https://aitherium.github.io/awsprite/) |
| [awbonsai](https://github.com/Aitherium/awbonsai) | Run a real model in the visitor's own browser — no server round trip, no upload | [docs](https://aitherium.github.io/awbonsai/) |
| [awasp](https://github.com/Aitherium/awasp) | Stream a multi-gigabyte model onto a device that cannot hold it all at once | [docs](https://aitherium.github.io/awasp/) |
| [awknowledge](https://github.com/Aitherium/awknowledge) | How to run a coding agent so the result survives — the laws, with evidence | [docs](https://aitherium.github.io/awknowledge/) |
| [awbrain](https://github.com/Aitherium/awbrain) | Your history as a wiki of linked markdown — claims pinned to the evidence | [docs](https://aitherium.github.io/awbrain/) |
| [gawbbonet](https://github.com/Aitherium/gawbbonet) | GobboNet campaigns with a real agent brain — scoped memory, graph recall | [docs](https://aitherium.github.io/gawbbonet/) |
| [aitherkvcache](https://github.com/Aitherium/aitherkvcache) | Near-optimal KV cache quantization for LLM inference — sub-byte compression | [docs](https://aitherium.github.io/aitherkvcache/) |
| [awrtifact](https://github.com/Aitherium/awrtifact) | Deliberately chunk artifacts into GitHub release assets — the productized aitherkvcache mirror lane | [docs](https://aitherium.github.io/awrtifact/) |
| [AitherZero](https://github.com/Aitherium/AitherZero) | PowerShell 7+ automation framework — numbered, self-describing scripts | [docs](https://aitherium.github.io/AitherZero/) |
| [awcopilot](https://github.com/Aitherium/awcopilot) | Browser extension — federated AI search, page context, and the Living OS overlay | [docs](https://aitherium.github.io/awcopilot/) |
| [awreason](https://github.com/Aitherium/awreason) | A portable reasoning client — sessions, phases, thoughts, and the chain that produced the answer | [docs](https://aitherium.github.io/awreason/) |
| [awrecurse](https://github.com/Aitherium/awrecurse) | Answer a question over a context far larger than the window — recursively, with the trace kept | [docs](https://aitherium.github.io/awrecurse/) |
| [awprism](https://github.com/Aitherium/awprism) | Turn a failure into ranked hypotheses — and say what would confirm each one | [docs](https://aitherium.github.io/awprism/) |
| [awrepl](https://github.com/Aitherium/awrepl) | A REPL an agent can actually use — state that survives between turns | [docs](https://aitherium.github.io/awrepl/) |
| [awreport](https://github.com/Aitherium/awreport) | File a bug report that has already scrubbed your secrets and collapsed the duplicate | [docs](https://aitherium.github.io/awreport/) |
| [awresearch](https://github.com/Aitherium/awresearch) | Ask a research question, get a cited report you can check | [docs](https://aitherium.github.io/awresearch/) |
| [awfocus](https://github.com/Aitherium/awfocus) | See, search and steer every Claude session from one command | [docs](https://aitherium.github.io/awfocus/) |
| [awgym](https://github.com/Aitherium/awgym) | An ARC training gym — a game a world model can watch, and six roles that play through it | [docs](https://aitherium.github.io/awgym/) |
| [awpredict](https://github.com/Aitherium/awpredict) | Predict what your environment does next, and how surprised you were | [docs](https://aitherium.github.io/awpredict/) |
| [awevolve](https://github.com/Aitherium/awevolve) | Point an agent at a file and a command that scores it, and let it improve | [docs](https://aitherium.github.io/awevolve/) |
| [awsh](https://github.com/Aitherium/awsh) | Your terminal answers you -- type a question where a command would go | [docs](https://aitherium.github.io/awsh/) |
| [awmine](https://github.com/Aitherium/awmine) | Mine what your agents did -- outcomes, lessons and procedures out of the transcripts they left behind | [docs](https://aitherium.github.io/awmine/) |
| [awrise](https://github.com/Aitherium/awrise) | Wake an agent on a schedule, let it do one thing, and put it back to sleep | [docs](https://aitherium.github.io/awrise/) |
| [awkno](https://github.com/Aitherium/awkno) | The man page for the Aither World — every brick, stack and law, offline | [docs](https://aitherium.github.io/awkno/) |
| [awwall](https://github.com/Aitherium/awwall) | Say what a workload may reach, and watch everything else fail closed | [docs](https://aitherium.github.io/awwall/) |
| [awrouter](https://github.com/Aitherium/awrouter) | OpenRouter for your own fleet: pick a model backend by cost/latency/ capability, fail over, fit the context window, stream. Standalone, OpenAI-compatible, no Aither-specifics required to be valuable | [docs](https://aitherium.github.io/awrouter/) |
| [awembed](https://github.com/Aitherium/awembed) | Train an embedding model that knows your corpus, and prove it beats the big one | [docs](https://aitherium.github.io/awembed/) |
| [awtax](https://github.com/Aitherium/awtax) | Turn any tax PDF -- returns, W-2, 1099, statements, even scans -- into structured data you can check | [docs](https://aitherium.github.io/awtax/) |
| [awflow](https://github.com/Aitherium/awflow) | A deterministic workflow runtime — chain agent calls with journal replay and budget control | [docs](https://aitherium.github.io/awflow/) |
| [awsettings](https://github.com/Aitherium/awsettings) | Your agent's permissions and config, following you to the next machine | [docs](https://aitherium.github.io/awsettings/) |
| [awavatar](https://github.com/Aitherium/awavatar) | One character spec in, a rigged, animated, multi-style avatar pack out | [docs](https://aitherium.github.io/awavatar/) |
| [awcode](https://github.com/Aitherium/awcode) | Native Rust GPUI IDE for AitherOS, awnix & UprizeOS — wired to awrouter, Sovereign Fusion, and persistent agent sessions | [docs](https://aitherium.github.io/awcode/) |

**Built on** [REA (Reverse Engineer Anything)](https://github.com/morluto/rea) · [llama.cpp](https://github.com/ggml-org/llama.cpp) · [vLLM](https://github.com/vllm-project/vllm) · [ComfyUI](https://github.com/comfyanonymous/ComfyUI) · [CentOS Stream](https://www.centos.org/centos-stream/) · [Podman](https://github.com/containers/podman) · [Docker](https://github.com/moby/moby) · [LanceDB](https://github.com/lancedb/lancedb) · [WireGuard](https://www.wireguard.com/) · [FFmpeg](https://ffmpeg.org/) · [Blender + Rigify](https://www.blender.org/) · [headroom](https://github.com/headroomlabs-ai/headroom) · [SANA](https://github.com/NVlabs/Sana) · [Hunyuan3D](https://github.com/Tencent-Hunyuan/Hunyuan3D-2.1) · [repowise](https://github.com/repowise-dev/repowise) · [Playwright](https://github.com/microsoft/playwright) · [Chromium](https://www.chromium.org/) · [Next.js](https://github.com/vercel/next.js) · [React](https://github.com/facebook/react) · [PhotoCraft](https://github.com/storytold/photocraft) · [Discourse](https://github.com/discourse/discourse).

<div id="aither-constellation" data-self="awgit"></div>
<script src="aither-constellation.js"></script>

<!-- aither-ecosystem:end -->
