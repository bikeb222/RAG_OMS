# Evaluation fixtures

The [acceptance cases](cases.json) and step-specific rule cases use [synthetic SQLite records](../oms_rag/demo.sql). The [retrieval questions](step08.json) carry target-card and field labels. The [BM25 baseline](step08-bm25.json) records the public demo index and supports the local hybrid comparison.

The public development pool contains [130 tuning prompts](pool/tune.jsonl), [339 alternate wordings](pool/route_paraphrases.jsonl), [91 example plans](pool/examples.jsonl) and [card labels](pool/card_labels.json). The release replaces operational item identifiers with examples, removes stored answers and private values, and omits the sealed prompts and pairing keys. Verification status refers to the original evaluation. The public variants cannot reproduce the original live answers.

Files whose names include live-business are benchmark definitions with reference queries. They supply test fixtures for the planning and scoring code. The public product bank includes only the development split.

The [evaluation page](../results/README.md) links to the archived scores, paired comparisons and anonymized observations. The [evidence guide](../source/README.md#evidence-guide) maps those exports to the paper.
