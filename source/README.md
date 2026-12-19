# Retrieval-augmented text-to-SQL with a bounded planning agent for an order management database

Guowei Zhao prepared this English manuscript for Professor Erik K. Grimmelmann. The illustrated edition has 21 pages through the data and code statement and three pages of references. It contains seven sections, ten figures, seven tables, two listings, one algorithm, four numbered equations and 22 references.

[Illustrated article](../paper/OMS-RAG-Paper.pdf) · [Main text](../paper/three-part/OMS-RAG-01-Main-Text.pdf) · [References](../paper/three-part/OMS-RAG-02-References.pdf) · [Figures](../paper/three-part/OMS-RAG-03-Figures.pdf)

## Building the paper

The files in this directory are sufficient to compile the paper. Select XeLaTeX on Overleaf and choose the root file for the desired edition. The page counts below use Tectonic. A4 paper, 26 mm margins, 11 pt TeX Gyre Termes, double spacing and numeric citations follow the existing manuscript. Listings and pseudocode use compact lines inside ruled blocks. The diagrams retain their own typesetting.

| Root file | Pages | Contents |
|---|---:|---|
| [main.tex](main.tex) | 24 | Illustrated article with bibliography |
| [manuscript.tex](manuscript.tex) | 20 | Same text, tables, listings, algorithm and bibliography, with figure numbers pointing to the companion |
| [figures-only.tex](figures-only.tex) | 10 | One figure and caption per page |
| [text-only.tex](text-only.tex) | 15 | Pagination copy with equations, listings and algorithm. Figures, tables and bibliography are omitted. |

From this directory, run `tectonic main.tex`. Tectonic runs BibTeX as needed. With TeX Live, run `xelatex main.tex`, `bibtex main`, then `xelatex main.tex` twice. These builds use local vector graphics. No database, language model or API key is required. The compiler may warn about reading PDF 1.7 graphics while checking dimensions. The final article uses PDF 1.7.

The title, byline and abstract are in `main.tex`. Sections 1 and 2 share `introduction.tex`. Sections 3, 4 and 5 are in `principles.tex`, `system.tex` and `evaluation.tex`. Sections 6 and 7 and the availability statement share `discussion.tex`. The separate figure volume reproduces the numbered calls in the article. Keep its captions in sync if editing the figures.

The [three-part edition](../paper/three-part/) keeps the 17 pages of main text from the separate manuscript. Its references retain pages 22–24 of the illustrated article. Keep all three files together for cross-document links in compatible PDF readers.

The [earlier 15-page edition](../paper/15-page-edition/) has a separate [root file](main-text-15p.tex) and [bibliography](references-15p.bib). The current article uses the chapter files listed above. The older methods and results files remain for historical reference.

## Artwork and examples

The print artwork is in [figures/](figures/). Figures 2, 3, 5, 7 and 8 use the project's presentation artwork. The deck directory includes the Lucide and Feather license notice.

| Figure | PDF under figures/ | Source or purpose |
|---|---|---|
| 1 | P07/OMS-RAG-warehouse-scope.pdf | Five inventory rows and three warehouse scopes |
| 2 | deck/middle.pdf | Slide 2, the planning boundary |
| 3 | deck/system.pdf | Slide 6, all four columns and retry paths |
| 4 | P02/OMS-RAG-knowledge.pdf | Index, application inventory and readable catalog |
| 5 | deck/hybrid.pdf | Slide 4, rankings for a separate English sales prompt |
| 6 | P05/OMS-RAG-fusion-cases.pdf | Tied and unequal fusion scores |
| 7 | deck/sales.pdf | Slide 3, illustrative quantities with a simplified join |
| 8 | deck/loop.pdf | Slide 5, a scripted second round |
| 9 | P11/OMS-RAG-verification.pdf | Checks, replay and the pooled sealed results |
| 10 | P08-date/OMS-RAG-d30.pdf | D30 alone, from the browser archive at f34286e |

Listing 1 translates the purchase-order definition and abbreviates the summary and aliases. The [public demo cards](../knowledge/topics.json) include the corresponding entry, `po.open_lines`, with private source pointers removed. Listing 2 reproduces selected fields from the prepared plan in the distinct invoice customer example. That excerpt omits defaults and is for reading. Algorithm 1 describes the outer loop including the optional review branch.

## Evidence guide

Files below are relative to `data/`. The development revisions in the text trace the experiments. The public repository has a separate release history.

| Location | Evidence | Reading the result |
|---|---|---|
| Sections 1, 3 and 4 | inventory.csv, warehouses.csv, inventory_prompts.csv, evidence.json, sales_illustration.csv | The warehouse examples are synthetic. The slide's sales illustration is separate from benchmark scoring. |
| Sections 4.3 and 5.2, Table 4A | ranks.csv, retrieval.csv, fusion_audit.csv, question_styles.csv, retrieval_extras.csv, fusion_sensitivity.csv | Use the 18-card local index. A missing target has reciprocal rank zero. |
| Section 5.3, Tables 4B and 5 | rule_prefixes.csv, body_control.csv, gate_control.csv, w1_ranking.csv, w1_replay.csv, w1_control.csv, english_w1.csv | The 50 rule requests have different target cards from the ranking benchmark. Model fallback was off for these controls. |
| Section 5.3, card ablation | ablation.csv, ablation_summary.csv | Labels were frozen at c3c477b. Runner 0a027db produced two rounds of four conditions on 42 questions. The primary 38-question analysis averages by question. The export reports default minus exclusion, so the paper reverses the sign and confidence interval endpoints. |
| Sections 5.4 and 6.1, browser studies | web.csv, browser_verdicts.csv, review_trace.csv, evidence.json | The 30-question review comparison used the f34286e archive. The 20-question repeat study used code 0d80fb5. Browser grades have a different endpoint from strict passes. |
| Section 5.4, Table 6 | diagnostic.csv, synthetic_cases.json, fixture_counts.csv, date_control.csv | P00123 and P00089 are development cases. SQLite reproduces the relevant operations on synthetic data, independently of the sealed evaluation. |
| Section 5.5, Figure 9c | scores.csv, witness_scope.csv, flag_audit.csv | Sum the after rows for 54 held-out originals and 60 sealed paraphrases. Subtract strict passes from ordinary matches. Counts of completed comparisons and individual causes are unavailable. |

The 54 originals remained after one near-duplicate was removed from a seeded holdout of 55. The 60 paraphrases came from distinct development tasks, 40 identified by a routing audit and 20 sampled from the remainder. The archive documents no independent human review of the paraphrases. One response per question limits inference. The two sets are pooled only to describe the scoring gap. The separate 100-question tuning run is excluded.

## Verification

Run `python verify_counts.py` and `python fixture_replay.py` with Python 3.10 or later. Both use the standard library. The first checks the exported observations, including historical comparisons outside the article. The second reconstructs the development examples in SQLite. The optional `retrieval_extras.py` recomputes ranking summaries from exported data and overwrites the two derived retrieval CSVs.

Operational data, private logs, sealed prompts and pairing keys are excluded. These materials support numerical checks, compilation and synthetic replay. They cannot reproduce fresh live answers or attribute a cause to each sealed flag.
