# Brief template

Save each brief as `.neon/tasks/<task-id>.md`. One brief = one coherent change
whose Scope does not overlap any other running brief. Write it so a writer with
no access to this conversation can finish the task: everything it needs is in
the brief, in GEMINI.md, or in files the brief names.

## How `neon.py` reads a brief

- **Scope**: every bullet under `## Scope` is one allowed path. Put it in
  backticks (a backticked path may contain spaces); text after the backticks is
  a free comment. A path is an exact file, a folder (`src/pkg/` or `src/pkg`),
  or a glob: `*` and `?` stay inside one folder, `**` crosses folders
  (`src/**/*.py`). A bullet that says `none` or `n/a` is ignored. A brief with
  no Scope entry is refused (exit 78) unless `--no-scope` is passed.
- **Acceptance**: a bullet that *starts* with a command in backticks is run by
  `neon.py verify` from the project root, and must exit 0. Other bullets are
  for the reviewer. Write commands that work in the project's shell, and never
  put a command there you would not run yourself: `run --verify` executes them
  right after the writer stops. They run through
  the system shell without an activated environment, so name the project's
  interpreter by its absolute path (`/opt/envs/proj/bin/python -m pytest ...`);
  if that folder is outside the repository, it must be in `agy_add_dirs` for
  the writer's own commands to reach it.
- Everything else is prose for the writer.

`neon.py check --task <brief>` reads the brief the same way and costs no quota.
It fails on a missing Scope, a placeholder left in it, and paths outside the
repository or on the protected list; it warns about a Scope folder that does not
exist, an Acceptance section without commands, a program it cannot find, and
files shared with another brief or an active run.

## Sizing

One brief should fit one writer run: a change a reviewer can read in one diff,
roughly up to a few hundred changed lines, finishing well inside the timeout
(default 60 minutes). Split when the Scope lists unrelated modules, when the
Acceptance list mixes independent behaviours, or after a TIMEOUT. When brief B
needs A's result, dispatch B only after A is accepted; when both edit the same
file, they are one brief or two sequential ones, never two parallel ones.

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
limiting case to test against, and sources (DOI or arXiv id). When this comes
from a literature run, paste the vetted equations and citations here. For a
pure refactor write "n/a". In another domain, rename this section and give the
equivalent specification: the algorithm and its reference, the protocol or
file-format section, the data schema.>

## Scope
- `src/<package>/<file>.py`
- `tests/test_<file>.py`

## Acceptance
- `python -m pytest -q tests/test_<file>.py` passes
- `ruff check src/<package>/<file>.py tests/test_<file>.py` is clean
- New test `test_<name>` pins <behaviour or analytic limit>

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

git ignores `.neon/`, so the scope guard cannot see what a literature run
wrote there. `neon.py` lists those files separately as `lit_changes` in the
result; check that list against the report's *Downloaded papers*.
