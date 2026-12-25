@AGENTS.md
@.agents/instructions/automation-routing.md
@.agents/instructions/configmap.resources.instructions.md
@.agents/instructions/flux.dependencies.md
@.agents/instructions/helmrelease.security.md
@.agents/instructions/workarounds.md

# CLAUDE.md — home-ops

The repository guide, persona and prime directives, worktree-isolation rules and
data-classification tiers live in [`AGENTS.md`](AGENTS.md), imported above.
That file is the single source of truth and is shared with opencode, which reads
`AGENTS.md` and can read neither this file nor `@` imports.

The remaining imports above are the task-specific instructions that shape most
manifest changes, so Claude Code carries them always-loaded. Every other file in
`.agents/instructions/` (storage-class, schema.correction, gpu-routing and the
sorting rules) is read on demand from the `AGENTS.md` index, the same way the
in-cluster opencode agent (65,536 tokens) reads all of them.

**Budget.** Claude Code warns when the always-loaded instruction files (global
`~/.claude-personal/` files plus this repo's) pass 120k characters. Importing
every instruction file here put a session at ~147k. Keep the imports to the
rules that apply to most changes.

**Adding a new instruction file:** put it in `.agents/instructions/`, then either
inline it in `AGENTS.md` (if it applies to *every* task) or add it to the index
there. Add an `@` import here only if it applies to most manifest changes and
fits the budget.
