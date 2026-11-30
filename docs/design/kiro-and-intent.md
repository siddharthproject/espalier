# How Kiro and Augment Intent actually work

Walkthrough of building one feature ("users can favorite listings") in each, from their
docs as of November 2026. Augment's own Intent docs returned 404; the Intent section
uses its blog and the docs at intentapp.dev, which the blog's download link points to.

## Kiro (AWS)

An IDE (VS Code fork) plus a CLI. Everything is markdown in `.kiro/specs/<feature>/`.

1. **Start.** Click "+" under Specs, or pick Spec in chat. Choose Feature or Bug, then
   requirements-first or design-first. Type: "Users can favorite listings and see them on
   their profile."
2. **requirements.md.** Kiro writes EARS statements:
   `WHEN an authenticated user clicks favorite on an active listing THE SYSTEM SHALL add
   it to the user's favorites`. You review in a Markdown Review pane: select passages,
   comment, "Send N to Kiro", and it revises. "Analyze Requirements" looks for gaps and
   asks clarifying questions.
3. **design.md.** Architecture notes and sequence diagrams (rendered Mermaid, zoom/pan).
   Reviewed the same way.
4. **tasks.md.** A task list with dependencies and status. Click a task to run it, or
   run all: Kiro runs independent tasks in parallel waves. Status flips to In Progress
   and Done.
5. **Checking.** Optional property-based tests derived from requirements ("For any user
   and any listing…"). On failure you chat about whether to fix the code, the test, or
   the requirement. Hovering a property shows its requirement and task.
6. **Later changes.** Edit requirements.md and ask Kiro to update design and tasks, or
   click Sync Files. No automatic code-to-spec sync.
7. **Around it:** steering files (always-included markdown rules: product, tech,
   structure) and hooks (JSON: run a command or agent prompt on file save, tool use,
   task start/end, agent stop).

## Augment Intent

A macOS app for orchestrating several agents, which can be Claude Code, Codex, OpenCode,
Augment's own, and others.

1. **Start.** New workspace: pick a repo (gets its own branch and worktree), a starting
   agent (a "Product Manager" that writes a spec first, or a "Developer"), and a model.
   Type the task, or start from a GitHub PR or Linear issue.
2. **The living spec.** One markdown note per workspace with Goal, Tasks, Acceptance
   Criteria, Non-goals. Tasks are fenced blocks (`@@@task … @@@`) with `dependsOn`,
   `conflictsWith`, `effort`. You approve the spec before code is written. Agents read
   it before working and update it as they go.
3. **Running.** A coordinator fans tasks out to implementer agents in waves. You watch
   streamed chat, terminal output and status per agent ("held on dependencies", "wave 1
   delegated"), and answer questions inline.
4. **Checking.** A verifier agent (an LLM) compares results with the spec; agents also
   run build, test and lint and can click through the app in a built-in browser,
   attaching screenshots. What happens on failure isn't documented beyond Reject.
5. **Approving.** A Changes tab with per-file diffs (Accept commits, Reject sends
   feedback), then a pre-filled PR that agents keep updating from review comments.
6. **Seeing.** A Home board grouped by Needs you / Running / Done; a "fleet" overview;
   Mermaid and native diagrams in notes, whose nodes link to files and tests.

## What neither of them does

Both turn the AI workflow into **documents + task lists + chat + diffs**. Their
"visualization" is Mermaid diagrams inside markdown and a task board. Neither offers:
- a persistent picture of the *whole system* that stays true as code changes;
- a way to see how the system *behaves* or flows at runtime;
- debugging at the level of the design;
- a view that is checked against the code rather than written alongside it.

The spec in both is **per feature or per task**. It describes work to be done, not the
system as it is. Once the feature merges, the spec is history.
