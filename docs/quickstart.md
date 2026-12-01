# Quick start

Espalier lets you program one level up from code. You write the **design and behavior** (flows, rules and examples),
a coding agent writes the code, and the **design and behavior compiler** takes those artifacts as the source and gives a
verdict on whether the code compiles against them. The verdict is deterministic: no model is involved in reaching it, and the same code and artifacts always give the same answer, so it isn't another LLM giving an opinion on LLM code.

## 1. Open the studio

```bash
esp studio                    # opens http://127.0.0.1:8792-ish in your browser; --port N pins the port, --no-browser skips opening it
```

Pick one of three doors:

- **New project**: design it with your agent (research, questions, ideas) and the design takes shape as you agree.
- **Bring in existing code**: Espalier reads your code, writes its design, and adds a one-line `@node` marker above each
  function. Your originals are backed up first.
- **Open a project**: one you used before.

Everything lives in your project folder: `design/` (the design), your code, `checks/` (rules, harness, step definitions).
Espalier's own working files are in the hidden, gitignored `.espalier/`.

## 2. Connect an agent

The studio opens your agent in the terminal at the bottom, in the project folder, so you talk to it as you normally
would. Choose which one from the agent chip at the top (**Claude Code ✓** when it's ready) or the project menu →
*Connect an agent*.

| Agent | What you need | What Espalier does |
|---|---|---|
| **Claude Code** (default) | Claude Code installed and signed in (`claude auth login`), or an Anthropic API key | Starts it with the Espalier guard, a Stop hook that compiles before it may finish, and the Espalier tools (MCP). `esp setup claude` installs the same into a folder you run Claude Code in yourself. |
| **Codex** | Codex installed and signed in (`codex login`), or an OpenAI API key | Writes the contract into `AGENTS.md`. `esp setup codex` prints the command that adds the Espalier tools. Codex has no tool hooks, so compile after it finishes. |
| **Your own agent** (Cursor, others) | Nothing to install | Espalier writes the same contract into `CLAUDE.md` and `AGENTS.md`; most agents read one of them. Any MCP client can use the tools: run `esp mcp` as the server (stdio). |

An API key can be pasted in the connect dialog. It's saved in `~/.config/espalier/credentials.json` (mode 600), outside every
project, so it can't be committed.

The Espalier tools an agent gets: `esp_brief` (what to build), `esp_compile` (compile now and list problems),
`esp_explain` (the design, by who decided each part), `esp_questions` (open questions for you),
`esp_record_decision` (record a lower-level choice, never as "stated"), `esp_request_design_change` (during a build,
ask to change the design).

## 3. How a project goes

1. **Design.** Talk to your agent; the design (a flow of steps with rules, plus Gherkin scenarios) updates on screen as it
   writes it. You can edit too: **Edit** lets you add steps, drag boxes, drag a line from a box's blue dot to another box,
   click a line to relabel or delete it, and press Delete to remove the selected step or line. *Scenarios* are your
   behavior examples.
2. **Build.** Press **Build** (or tell the agent "build it"). Espalier writes the code skeleton from the design; the agent
   fills it in, held to the design.
3. **Compile.** The compiler runs the code and verifies it against the design: the same code and design always give the
   same verdict.
4. **Save a version** (optional, separate): records design and code as they are now, as a git commit in your project.
   Nothing is pushed.

The studio only shows the step that is due: **Build** when the design changed since the code was built, **Compile**
when the code or checks changed since the last compile, **Save version** when it compiles and you haven't saved. With
nothing drifting, there are no buttons. Choose *Compile automatically* in the bar to compile on every drift.

## 4. Reading the diagram

Blue is a draft step (dashed until code exists). After a compile each step is **green** (it compiles) or **red** (it
doesn't). A green step with a **yellow triangle** compiled with a warning (hover it), for example a rule that could never
fail or no rule on it yet. The strip above the diagram counts each. Colors are studio-only: they are never written to
your design files.

## 5. When the agent can't build it as designed

During a build the agent may find the design needs to change. The bar's selector decides:

- **Ask before design changes** (default): the agent asks with a reason and the change it needs; you see it and choose
  *Allow it* or *Keep the design as it is*.
- **Auto-accept design changes**: it may edit the design itself; every change is logged in
  `.espalier/build/design-changes.md` and shows up as a change.

## 6. Handy commands

```bash
esp next                      # where the project stands and the one next step
esp compile                   # compile now (writes a receipt)
esp explain E0022             # what a compiler message means and how to fix it
esp versions / esp rollback N # list saved versions, restore one (compiled first; if it fails, nothing changes)
```
