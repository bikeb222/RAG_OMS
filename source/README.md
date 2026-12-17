# Evaluating retrieval-augmented query planning in an order management system

The illustrated article has 20 pages in the Tectonic build. Pages 1–18 contain seven numbered sections, ten figures, six tables, four numbered equations and the data and code statement. The 18 references begin on page 18 and end on page 20. The submission PDFs use A4 pages, 26 mm margins, 11 pt body type and TeX Gyre Termes. The LaTeX package `setspace` applies double spacing to the abstract, body, captions, tables and bibliography. Text within the vector artwork retains its original layout.

## Latest three-part edition

The [15-page main text](main-text-15p.tex) is a separate revision with its own preamble. Compile it with Tectonic using the bibliography here. Pair it with the [figures and tables](../paper/15-page-edition/02-OMS-RAG-Figures-and-Tables.pdf) and [references](../paper/15-page-edition/03-OMS-RAG-References.pdf) from the same edition. The files below describe the compact illustrated edition and its companion manuscript.

## Build and edit

Guowei Zhao prepared this report for Professor Erik K. Grimmelmann. Use this directory as the project root. It includes everything needed to compile the paper, including the ten vector figures. An application, database, model or API key is unnecessary.

| Root file | PDF | Contents |
| --- | --- | --- |
| [main.tex](main.tex) | 20 pages | Complete paper with figures in the text |
| [manuscript.tex](manuscript.tex) | 15 pages | Full text with equations, six tables and 18 references. This driver reads the same main file and preserves the figure numbers in the prose. |
| [figures-only.tex](figures-only.tex) | 10 pages | Companion with one numbered figure and its original caption on each page |

Run the following commands with Tectonic. It may download TeX packages on first use. Page counts can vary with the TeX distribution.

```sh
tectonic main.tex
tectonic manuscript.tex
tectonic figures-only.tex
```

In Overleaf, select XeLaTeX and set the desired root file. With TeX Live, run XeLaTeX on the chosen root, BibTeX on its base name for the two manuscripts and XeLaTeX twice more. For example, run the following commands for the illustrated paper.

```sh
xelatex main.tex
bibtex main
xelatex main.tex
xelatex main.tex
```

The abstract is in main.tex. The five section files contain the rest of the text. The companion reproduces the ten figure calls from those files in manuscript order. If you revise a caption, update the corresponding call in figures-only.tex as well.

The optional text-only.tex driver produces 10 pages for a pagination check. It omits tables and the bibliography as well as figures. Use manuscript.tex for submission with a separate figure file.

## Figure index

| Figure | File under figures/ | Subject |
|---|---|---|
| 1 | P07/OMS-RAG-warehouse-scope.pdf | One product, three scopes |
| 2 | deck/middle.pdf | Model, middle layer and SQL Server |
| 3 | deck/sales.pdf | Worked example from question to sales total |
| 4 | P02/OMS-RAG-knowledge.pdf | Indexed schema, application tables and readable fields |
| 5 | deck/hybrid.pdf | BM25, E5 and rank fusion for the sales question |
| 6 | deck/routes.pdf | Rule templates, reviewed datasets and table selection |
| 7 | P11/OMS-RAG-verification.pdf | Online checks and offline replay |
| 8 | P05/OMS-RAG-fusion-cases.pdf | Equal scores and competing scopes |
| 9 | charts-green/G06.pdf | Outcome shares within three separately scored sets |
| 10 | P08/OMS-RAG-agent.pdf | Retry logic and separate D30 submissions |

Figures 2, 3, 5 and 6 adapt the SVGs from slides 2, 3, 4 and 6 of the project's animated presentation. The source ZIP includes the final print artwork and the Lucide and Feather notices. Compiling the article requires no presentation runtime. The SQL and sample sales totals in Figure 3 illustrate the calculation. The ranks in Figure 5 were measured separately. Figure 10 describes observed browser grades.

The 100-question tuning sample in Figure 9 is separate from the 114 sealed questions. For each revised run, the three bar segments show strict passes, ordinary matches excluded by additional checks and ordinary mismatches. Labels are counts and widths are fractions of the row total.

## Evidence guide

All paths in the table below are relative to `data/`. The archive retains the data used for the former extended examples so the verification scripts can run without changes.

| Paper location | Exported data | Interpretation |
|---|---|---|
| Figure 1, §3.3 | inventory.csv, warehouses.csv, inventory_prompts.csv | The illustration uses EN-long. The rank calculation in §3.2 uses the Chinese request ZH-W1. |
| Figures 2, 4 and 6, §§3.1–3.4 | evidence.json, figure_data.json | The application inventory and live catalog in Figure 4 refer to November 25. The later column snapshot is separate. |
| Figures 3 and 5 | sales_illustration.csv, figure_data.json | The question and scores in Figure 5 concern a separate English request. The example quantities are excluded from all evaluation sets. |
| Table 1, §4 | acceptance_prefixes.csv, evidence.json, tuning_coverage.csv, scores.csv | Only held-out originals and sealed paraphrases enter the paired comparison. |
| Table 2A, Figure 8, §4.1, §5.1 | retrieval.csv, ranks.csv, fusion_audit.csv, fusion_example.csv, question_styles.csv, opposite_scopes.csv, benchmark_rules.csv, retrieval_extras.csv, fusion_sensitivity.csv | Use the local index for the 18-card analysis. The 11-card results share the questions. retrieval_extras.csv holds MRR@5, Wilson intervals and chance rates. fusion_sensitivity.csv holds first-place counts across RRF constants and both tie-breaks. |
| Table 2B, §4.2, §5.2, §6.1 | rule_prefixes.csv, body_control.csv, gate_control.csv | The 50 data requests, 29 clarifications and 33 refusals were evaluated in 15 conditions each. The two panels use disjoint target cards. gate_control.csv supplies all 18 cards to the 112 rule tests in two orders. |
| Table 3 | w1_ranking.csv, w1_replay.csv, w1_control.csv, english_w1.csv | A missing target and an unsupported request are distinct observations. |
| Tables 1 and 4, §4.2, §5.3, §5.5, §§6.1–6.2, abstract, conclusion | ablation.csv, ablation_summary.csv | Model-planning ablation on 42 labeled development questions, four conditions and two rounds. Rows use hashed question identifiers. The labels were preregistered at repository commit c3c477b. The summary holds paired differences on 38 questions, bootstrap intervals, sign tests, planner shares, repeat disagreement and witness coverage. For Drop, the summary reports Default minus Drop. Table 4 reverses the sign and interval endpoints to report Drop minus Default. The post hoc breakdown uses the outcome column in ablation.csv for target_in_default = 1. |
| Figures 7 and 9, Table 5, §§5.4–5.5 | scores.csv, changes.csv, paired_tests.csv, transitions.csv, witness_scope.csv, flag_audit.csv, by_kind.csv, outcomes.csv | Ordinary matches minus matching responses with recorded witness failures give strict passes. The number of actual comparisons is unknown. |
| Table 6, §5.6 | diagnostic.csv, synthetic_cases.json, fixture_counts.csv, date_control.csv, evidence.json | The two public development cases are outside the sealed sets. |
| Figure 10, §5.7 | web.csv, browser_verdicts.csv, review_trace.csv, evidence.json | Browser grades use a different endpoint. Repeated runs supply context for variation. |

## Verification limits

Run `python verify_counts.py` with Python 3.10 or later from the extracted archive. The script uses only the standard library. It checks the catalog total, tuning matrix, sales rankings, 1,680 rule observations, single-card controls, the all-card gate control, retrieval extras, the model-planning ablation, synthetic SQL examples, witness counts, execution thresholds, rank totals, exact fusion scores, tie-breaks, follow-up fields, wording groups, paired transitions, exact two-sided McNemar tests, review rounds, flags and repeat-run discordance. It does not query the OMS, replay a language model, or read private identifiers. The tables and captions are written in LaTeX. Changing a CSV alone does not regenerate them.

Run `python retrieval_extras.py` to recompute `retrieval_extras.csv` from `ranks.csv` and `fusion_sensitivity.csv` from `fusion_audit.csv`. The script overwrites both files in `data/`. For the ablation, `verify_counts.py` recomputes the paired differences, sign tests and bootstrap intervals from `ablation.csv`. The package cannot rerun the model or the labeling.

Run `python fixture_replay.py` for a separate trace of P00123 and P00089. The exported data contain only projected synthetic records and public reference queries for this replay. The script reconstructs the relevant candidate calculations in SQLite. For P00123, the live zero remains an archived observation. The synthetic calculations return two header pairs, zero on the original lines, one after copying invoice numbers and one after additionally substituting dates. Order 207 has no matching line. In a separate single-order control on order 206 the line query gives 0, 1 and 0 as the key is supplied and the registration date moves outside the window. Both references remain at 1. For P00089, one blank alias produces no reference rows and one candidate group.

The six rows in `paired_tests.csv` use all matched questions within each set. The pooled rows reuse the same pairs. Each unadjusted value is twice the smaller binomial tail through the observed minority count, capped at one. `verify_counts.py` independently sums both tails by absolute imbalance. These comparisons cannot estimate variability at fixed settings on the sealed sets. The labels in `flag_audit.csv` are arbitrary within each set. The recorded outcomes distinguish 9 repeated flags, 2 former strict passes and 1 former mismatch. The cause is unresolved in all 12 cases.

The public browser case codes in `browser_verdicts.csv` link correctness across submissions within a study. The file omits request IDs and answer content. For each of 14 multi-round full-review submissions, `review_trace.csv` compares exact intent and plan equality with off, checks and the final answer. Zero in either equality column includes a missing comparison plan. A repeat can revisit an intermediate plan. Plan equality alone does not establish initial grades.

Commit identifiers refer to the original application history. This public archive contains the exported evidence and the three standalone Python scripts described above.

Per-run medians alone cannot recover the pooled 78-pair median or verify the 95th percentiles. The pooled medians in the source data are reported statistics. Raw browser observations, sealed pairing keys, private transcripts, sealed questions, and operational customer records are omitted. The source package reproduces the manuscript and permits partial numerical verification. It does not reproduce new live model evaluations.
