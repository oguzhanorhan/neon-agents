# Brief template

Save each brief as `.neon/tasks/<task-id>.md`. One brief = one coherent change
whose Scope does not overlap any other running brief. Write it so a writer with
no access to this conversation can finish the task: everything it needs is in
the brief, in GEMINI.md, or in files the brief names.

`neon.py` reads the bullets under `## Scope` as the allowed paths (exact paths,
`dir/` prefixes or fnmatch globs) and flags any other changed file.

```markdown
# <task-id>: <one-line goal>

## Goal
<What must be true when this is done: observable behaviour, not steps.>

## Context
- Why: <the problem, the plan item or review finding it comes from>
- Read first: `src/<package>/<file>.py:<line>`, `docs/<page>.md` §<n>
- Contracts that must keep passing: `tests/test_<x>.py::test_<y>`

## Physics
<Equations with symbols defined, conventions, units, validity range, the
limiting case to test against, and sources (DOI or arXiv id). Write "n/a" for
pure refactors. When this comes from a literature run, paste the vetted
equations and citations here.>

## Scope
- `src/<package>/<file>.py`
- `tests/test_<file>.py`

## Acceptance
- `python -m pytest -q tests/test_<file>.py` passes
- New test `test_<name>` pins <behaviour or analytic limit>
- `ruff check` is clean on the changed files

## Out of scope
<Tempting changes the writer must not make.>

## Report
Reply with exactly these sections:
1. **Summary**: 2 to 4 sentences.
2. **Files changed**: each path, with one line on what changed.
3. **Verification**: every command you ran and its last summary line.
4. **Physics & sources**: equations implemented, assumptions, units, citations (or "n/a").
5. **Open questions / risks**: anything blocked, assumed or left undone ("none" if none).
```

## Literature brief variant

For a research-only task (run with `--lit`), use Scope `.neon/lit/` and replace
Acceptance with the questions to answer, for example:

```markdown
## Questions
1. Which closed-form expression gives <quantity> for <system>, and under which assumptions?
2. Which published values (with uncertainty) can a unit test reproduce?

## Report
1. **Answers**: one per question, each with its source (authors, year, title,
   DOI or arXiv URL, section/equation/table).
2. **Equations**: in LaTeX, symbols and units defined.
3. **Test values**: numbers a test can assert, with source and tolerance.
4. **Downloaded papers**: paths under `.neon/lit/papers/`.
5. **Caveats**: conflicting sources, assumptions, what could not be verified.
```
