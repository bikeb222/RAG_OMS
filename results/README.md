# OMS-RAG evaluation results

The project evaluated search, planning and verification using a pretrained E5 encoder and language models. The tuning work changed prompts, rules and retrieval settings. The evaluations used existing model weights.

[Project overview](../README.md) · [Full paper](../paper/OMS-RAG-Paper.pdf) · [Offline report](index.html)

## Archived answer quality

The revised configuration returned 96 ordinary matches across 114 sealed questions. Of these, 84 passed strict scoring and 12 warrant review. An ordinary match agrees with the reference result or expected response. A strict pass also has no recorded failure on synthetic records.

| Question set | Revised ordinary | Revised strict | Earlier strict |
| --- | ---: | ---: | ---: |
| Development sample | 95/100 (95.0%) | 84/100 (84.0%) | Unavailable |
| Held-out originals | 45/54 (83.3%) | 40/54 (74.1%) | 40/54 (74.1%) |
| Sealed paraphrases | 51/60 (85.0%) | 44/60 (73.3%) | 37/60 (61.7%) |
| Both sealed sets | 96/114 (84.2%) | 84/114 (73.7%) | 77/114 (67.5%) |

The final row combines the preceding two sets. Each configuration ran once per sealed question. The 100 development questions came from a pool of 130 and do not enter the sealed comparison.

[scores.csv](../source/data/scores.csv) · [Paired tests](../source/data/paired_tests.csv) · [Flag histories](../source/data/flag_audit.csv)

## Retrieval on 40 questions

Each method ranks business definitions for the same 40 Chinese questions. The study used the original index. The public demo builds a smaller index from synthetic tables and the 18 released cards.

| Method | Study first | Study top 5 | Demo first | Demo top 5 |
| --- | ---: | ---: | ---: | ---: |
| BM25 | 21/40 (52.5%) | 33/40 (82.5%) | 21/40 (52.5%) | 32/40 (80.0%) |
| E5 | 22/40 (55.0%) | 38/40 (95.0%) | 22/40 (55.0%) | 38/40 (95.0%) |
| Rank fusion | 22/40 (55.0%) | 40/40 (100.0%) | 23/40 (57.5%) | 39/40 (97.5%) |

The public demo retrieved the target in the first five on 39 questions. The original index did so on all 40. A hit measures retrieval and does not establish that a query used the right calculation.

[Study rankings](../source/data/retrieval_extras.csv) · [Public demo run](demo-retrieval.json)

## Fixed rules on 50 supported requests

Each column gives the number of correct answers when the planner received up to that many ranked cards.

| 1 card | 2 cards | 3 cards | 4 cards | 5 cards |
| --- | ---: | ---: | ---: | ---: |
| 44/50 (88.0%) | 45/50 (90.0%) | 45/50 (90.0%) | 48/50 (96.0%) | 50/50 (100.0%) |

This set differs from the retrieval questions. On a separate synthetic acceptance suite, the public demo passed 24 of 24 cases.

[Rule observations](../source/data/rule_prefixes.csv) · [Acceptance checks](demo-acceptance.json)

## Model planning with different candidate lists

The experiment recorded 336 runs across 42 development questions and four conditions. The paired comparison covers the 38 questions whose default list included the specified card, with two rounds per question.

| Condition | Ordinary matches | Strict passes | No answer |
| --- | ---: | ---: | ---: |
| Default list | 72/76 (94.7%) | 66/76 (86.8%) | 0 |
| First card only | 71/76 (93.4%) | 66/76 (86.8%) | 2 |
| Exclude the specified card | 66/76 (86.8%) | 59/76 (77.6%) | 5 |
| Specified card only | 72/76 (94.7%) | 66/76 (86.8%) | 1 |

Excluding the specified card changed ordinary matches by −7.9 percentage points relative to the default. The 95% interval from −17.1 to 0.0 includes zero. The paired CSV expresses this contrast in the opposite direction.

[Anonymized runs](../source/data/ablation.csv) · [Paired estimates](../source/data/ablation_summary.csv)

## Browser evaluations

These studies measured answer correctness in the browser. Compare arms within a study. The spot check used a separate model profile.

| Study | Configuration | Correct | Model calls | Median seconds |
| --- | ---: | ---: | ---: | ---: |
| review | off | 17/30 (56.7%) | 64 | 5.14 |
| review | checks | 18/30 (60.0%) | 77 | 6.67 |
| review | full | 18/30 (60.0%) | 156 | 14.13 |
| probe4 | probes-off | 24/30 (80.0%) | 64 | 13.03 |
| probe4 | probes-on | 24/30 (80.0%) | 72 | 13.29 |
| probe5 | probes-off-1 | 12/20 (60.0%) | 45 | 16.60 |
| probe5 | probes-on-1 | 12/20 (60.0%) | 53 | 16.11 |
| probe5 | probes-off-2 | 12/20 (60.0%) | 60 | 18.54 |
| probe5 | probes-on-2 | 15/20 (75.0%) | 50 | 16.04 |
| spot | sol-off | 7/8 (87.5%) | 16 | 11.73 |
| spot | sol-on | 8/8 (100.0%) | 19 | 13.78 |

Repeated submissions can give different answers. The repeated probe study changed correctness on 4 of 20 questions with probes off and 5 of 20 with probes on.

[Browser scores](../source/data/web.csv) · [Per-case verdicts](../source/data/browser_verdicts.csv)
