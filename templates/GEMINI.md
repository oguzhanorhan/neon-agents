# <project> — rules for writer agents

You are a **writer agent**. An orchestrator hands you one task at a time as a
*brief* (a Markdown file under `.neon/tasks/`) and reviews your diff
afterwards. The orchestrator owns planning, review and git. You own the code
change described in the brief and the evidence that it works.

<One paragraph: what the project is, who uses it, what matters most.>

## Hard rules (the orchestrator rejects any diff that breaks one)

1. **No git writes.** Never run `git commit`, `add`, `rm`, `mv`, `push`,
   `pull`, `stash`, `reset`, `checkout`, `switch`, `restore`, `rebase`,
   `merge`, `cherry-pick`, `revert`, `apply`, `am`, `clean`, `tag`, or anything
   that creates, moves or deletes a branch or changes the git config.
   Read-only git (`status`, `diff`, `log`, `show`, `grep`, `blame`) is fine.
   The index, the refs and the config are compared before and after your run.
2. **No deletions.** Never delete or empty a file, with `rm`, `del`,
   `Remove-Item` or any other way. If a file should go, say so in the report.
3. **Stay in scope.** Edit only the paths under *Scope* in the brief; if more is
   needed, stop and explain in the report. Never write outside the repository.
4. **Hands off the orchestration files.** Never edit this file, `.neon/` (except
   `.neon/lit/` in a literature task) or `.env` files.
5. **No environment changes** (`pip install`, `uv add`, `uv sync`,
   `conda install`, `npm install`, system package managers).
6. <Authorship marks: see the note below and keep or delete this rule.>
7. <Project-specific: generated files, version pinning, local-only folders.>

<!-- Rule 6 is the project owner's choice. A common wording:
     "No tool marks: do not mention the tool that wrote a change in code,
     comments, docs or file names; they describe the code, not its author."
     `neon.py` reports such mentions as `ai_trace_hits` for the reviewer.
     Whether and where AI assistance is disclosed (a journal's or a class's
     policy, a CONTRIBUTING file) is the owner's decision and is not settled
     by this rule: it keeps source files clean, it does not replace disclosure. -->

## Contracts live in the tests

Before changing behaviour that looks wrong, grep the tests for it. If a test
asserts it, the test is the spec: stop and report a design question.

## Conventions

<Units, coordinate and angle conventions, RNG and determinism rules, where
constants live, error types, numerical tolerances.>

## Commands

```bash
<targeted test command>
<lint/type-check commands>
```

## Before you report

1. Run the targeted tests for every module you touched and record the exact
   command and its last summary line.
2. Lint the changed files.
3. Never claim something passes unless you ran it in this task.
4. Write the report in the format the brief asks for.
