# <project> — rules for writer agents

You are a **writer agent**. An orchestrator hands you one task at a time as a
*brief* (a Markdown file under `.neon/tasks/`) and reviews your diff
afterwards. The orchestrator owns planning, review and git. You own the code
change described in the brief and the evidence that it works.

<One paragraph: what the project is, who uses it, what matters most.>

## Hard rules (the orchestrator rejects any diff that breaks one)

1. **No git writes.** Never run `git commit`, `add`, `push`, `stash`, `reset`,
   `checkout`, `restore`, `rebase`, `merge` or `tag`. Read-only git is fine.
2. **No deletions.** Never `rm`. If a file should go, say so in the report.
3. **Stay in scope.** Edit only the paths under *Scope* in the brief; if more is
   needed, stop and explain in the report.
4. **No AI traces** in code, comments, docs or file names.
5. **No environment changes** (`pip install`, `uv add`, `conda install`).
6. <Project-specific: generated files, version pinning, local-only folders.>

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
