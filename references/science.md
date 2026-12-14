# Literature-backed physics with the agy science skills

Neon runs inside `agy`, which has the **scientific-literature** and
**science-overview** plugins installed. Claude Code cannot call them directly;
it reaches them by dispatching a Neon run with `--lit`.

## Which skills matter for computational physics

| Skill | Use it for |
|---|---|
| `literature-search-arxiv` | find preprints (cond-mat, physics.comp-ph), fetch metadata, download PDF/HTML/LaTeX source |
| `literature-search-openalex` | journal papers, DOI resolution, citation counts, open-access PDFs |
| `paper-finder` | download full texts by DOI or arXiv id |
| `paper-processing` | split a PDF into text segments, figures and tables, to quote equations and data |
| `citation-checker` | audit a manuscript's bibliography and whether citations support the claims |
| `science-overview` | only to list what the science plugins offer |

Not relevant here: biorxiv, europepmc, pubmed, clinical-trials, openfda,
uberon, ncbi-taxonomy, predictingthepast, the viewer skills (interactive) and
`workflow-skill-creator`.

Prerequisites: `uv` on PATH (`neon.py run --lit` refuses to start without it).
An `OPENALEX_API_KEY` in `~/.env` is optional; without it OpenAlex uses a shared
budget and some PDF downloads fail. The skills write license and terms notes to
`.licenses/` and papers to `.neon/lit/papers/`; both are excluded from git by
`neon.py init`.

## Cost

A literature run is far heavier than a code task: a two-question research
brief took about 15 minutes and roughly 9 % of Neon's 5-hour quota at xhigh,
against 2 to 3 % for a small code task. Keep research briefs to two or three
precise questions, run `$N quota --lit` first, and do not run two `--lit` tasks
in parallel. `--lit` raises the 5-hour threshold a run needs
(`neon_5h_min_remaining_lit`, default 15 %), and every result records what the
run spent as `quota_used`, so you can replace these figures with your own.

## Pattern A: research, then code (new physics)

Use it when the task implements a formula, a model or a parameter set that
the code does not have yet.

1. **Research brief** (Scope `.neon/lit/`, run with `--lit`): ask precise
   questions. Ask for the primary source, the equation numbers, units, validity
   range, and published values a test can reproduce. Use the literature brief
   variant in `brief-template.md`.
2. **Vet the answer before any code exists.** For each source the code will
   rely on:
   - confirm it exists and matches: the title and authors from the DOI or arXiv
     id agree with the report (the arXiv abstract page, the DOI landing page, or a scholarly
     search tool you have);
   - open the downloaded PDF in `.neon/lit/papers/` with the Read tool (use
     `pages`) and check the cited equation or table against what Neon wrote;
   - compare the result's `lit_changes` with the report's list of downloaded
     papers: git ignores `.neon/lit/`, so that list is the only record of what
     the run wrote there;
   - reject what you cannot verify. A wrong citation in a physics code base is
     worse than none.
3. **Code brief**: paste the vetted equations, symbols, units and citations
   into the brief's Physics section, and turn the published values into
   Acceptance tests (with a stated tolerance and its reason).

## Pattern B: inline lookup

For a small, well-known item (a standard formula, a constant, one reference
value), add `--lit` to the code task itself. The report's *Physics & sources*
section must still cite the source. Vet it the same way during review.

## What good sources look like

- The paper that derived the result, not a review that quotes it, unless the
  review corrects it.
- For crystallography and orientation conventions: the convention paper
  (e.g. the Bunge or MTEX definitions) rather than a code's documentation.
- For numbers a test asserts: values with stated uncertainty, from the paper's
  table, with the table number.

## When Sonnet is the writer (Neon out of quota)

agy's own Sonnet (`run --writer sonnet --lit`) runs inside agy, so it has the
same science skills as Neon and is the better fallback for literature work.

The Claude Code Sonnet subagent cannot use the agy science skills.
`neon.py fallback-start --lit` tells it to use whatever literature and web
search tools the session has. If the task depends on downloading and reading
full texts and agy's Sonnet is out of quota too, prefer waiting for Neon's
5-hour reset (`neon.py quota` shows `reset_time`) over a lower-quality
fallback, and say so to the user.

## Terms

The arXiv API asks for at most one request every 3 seconds (the skill's scripts
enforce this). Papers keep their own licenses: downloaded files stay local in
`.neon/lit/papers/` and are never committed or redistributed.
