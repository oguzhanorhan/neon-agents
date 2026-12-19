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

Which of these exist depends on the version of the scientific-literature
plugin, not on agy itself: 1.0.2 has the search skills only, and
`paper-finder`, `paper-processing` and `citation-checker` arrive with 1.1.0.
`agy plugin list --json` shows the version and the skill names;
`agy plugin install scientific-literature@antigravity-plugins-official`
installs the current one (ask the user first, it changes their agy setup).
With an older plugin the writer reports the missing skill, and the arXiv
skill's own `download_paper.py` covers arXiv papers.

Measured with plugin 1.1.0 and Neon at `low`: `paper-finder` downloaded an
arXiv paper by id and a journal paper by DOI, and `paper-processing` turned
the PDF into `main.txt`, one PNG per page and `paper_manifest.json` next to
it. Both runs stayed under 1 % of the 5-hour quota. `paper-finder` writes each
paper to a folder of its own (`.neon/lit/papers/<id>/main.pdf`) and records in
`logs.json` which sources it tried.

agy runs the writer's commands in a sandbox: they cannot write outside the
project, and a proxy refuses every HTTP request that no rule allows. A `--lit`
run therefore gets two things from `neon.py`:

- a uv cache of its own in the run folder (`UV_CACHE_DIR`), removed when the
  run ends, because uv's own cache is in the user's profile
  (`lit_own_uv_cache: false` switches this off);
- `read_url(<host>)` rules for the hosts in `lit_allow_hosts` (default: the
  Python package index, arXiv and OpenAlex).

Inside the sandbox only some HTTP clients work: Python run through `uv run`
(the skills' scripts) and, since agy 1.6.1, curl get through to an allowed
host, while `Invoke-WebRequest` fails with a certificate error whether the host
is allowed or not. The `--lit` prompt tells the writer so. Some servers also refuse
Python's default client name with a 403 of their own (NIST's constants table
does); a browser-like `User-Agent` header gets past that. `network_refused`
tells the two apart: it names the host when the sandbox refused it and stays
empty when the 403 came from the server.

`paper-finder` tries several sources in turn, and with the default hosts only
some of them are reachable. It resolves a DOI through OpenAlex, then tries
PubMed Central's file store (`pmc-oa-opendata.s3.amazonaws.com`) and arXiv's
Google Cloud bucket (`storage.googleapis.com`), which the sandbox refuses, and
finally `export.arxiv.org`, which works. A paper that has an arXiv version
therefore arrives with the defaults, and `network_refused` names the two
refused hosts although nothing is missing. A paper that exists only at PubMed
Central, Unpaywall (`api.unpaywall.org`) or a publisher needs its host
allowed. The two file stores are not in the defaults on purpose: each name
covers every bucket of that provider, not only the papers.

Measured with an open-access journal paper that has no arXiv version (Neon at
`low`, about 45 seconds a run):

| `lit_allow_hosts` adds | Result |
|---|---|
| nothing | no paper; the run still ends `OK`, `lit_changes` is empty and `network_refused` names six hosts (the PubMed Central store, the publisher, `doi.org` and three landing pages) |
| `pmc-oa-opendata.s3.amazonaws.com` | the PDF arrives from PubMed Central's open-access set, with its license in `logs.json`; nothing refused |
| the publisher's host only | the PDF arrives from the publisher; the PubMed Central store is listed as refused |

One host is enough, then: the publisher's for a single paper, the PubMed
Central store when a brief needs several open-access journal papers. The
landing-page hosts in `network_refused` are `paper-finder`'s last resort and
need no rule.

A paper on another host (a publisher's open-access PDF) needs that host added
to `lit_allow_hosts` in the skill's `config.local.json`, as a plain host name.
Only the skill's own config files can open a host: `.neon/config.json`, the
session file and `read_url` rules in `.neon/agy-settings.json` are ignored for
this, because a writer can reach them. The result lists the hosts the
proxy refused as `network_refused`: read it when a literature run comes back
without its papers.

Prerequisites: `uv` on PATH (`neon.py run --lit` refuses to start without it).
An `OPENALEX_API_KEY` in `~/.env` is optional; without it OpenAlex uses a shared
budget and some PDF downloads fail. A `USER_EMAIL` there is optional too, and
`paper-finder` sends it to OpenAlex, Unpaywall and NCBI when it is set: leave
it out unless the user wants that. The skills write license and terms notes to
`.licenses/` and papers to `.neon/lit/papers/`; both are excluded from git by
`neon.py init`.

## Cost

A literature run is far heavier than a code task: a two-question research
brief took about 15 minutes and roughly 9 % of Neon's 5-hour quota at xhigh,
against 2 to 3 % for a small code task. With agy's Sonnet at `low`, fetching
one arXiv paper and answering two questions from it took under a minute and
about 10 % of that writer's 5-hour quota; Neon at `low` did the same task in
76 seconds and gave the same equation numbers. Keep research briefs to two or three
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
