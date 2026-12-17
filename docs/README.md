# Implementation notes

The application accepts questions in English and Chinese. It retrieves definitions, recognizes supported requests and uses a local compiler to build parameterized queries. For a worked example, see the [paper](../paper/OMS-RAG-Paper.pdf) and [sample sales walkthrough](../presentation/OMS-RAG.html).

| Component | Implementation |
| --- | --- |
| Definition index and BM25 | [knowledge.py](../oms_rag/knowledge.py) and [topics.json](../knowledge/topics.json) |
| Multilingual E5 and reciprocal rank fusion | [hybrid.py](../oms_rag/hybrid.py) |
| Rules and planning | [planner.py](../oms_rag/planner.py), [rule registry](../oms_rag/rule_registry.py) and [model planning](../oms_rag/explore.py) |
| Query validation and compilation | [plan validation](../oms_rag/plan_validation.py), [templates](../oms_rag/queries.py) and [relational compiler](../oms_rag/relational.py) |
| Verification and follow-up questions | [agent](../oms_rag/agent.py), [checks](../oms_rag/checks.py) and [context handling](../oms_rag/followup.py) |
| Browser and exports | [FastAPI application](../oms_rag/web.py), [web assets](../oms_rag/web_assets/) and [export support](../oms_rag/export.py) |
| Evaluation | [Retrieval scoring](../oms_rag/retrieval_eval.py), [candidate ablation](../tools/retrieval_ablation.py), [synthetic replay](../tools/pool_witness.py) and [results](../results/README.md) |

## Public configuration

The public build reads the schema from knowledge/demo.json. Run python tools/build_demo_schema.py after editing the SQLite fixture, then rebuild the index. The default web command binds to loopback on port 8113 and selects synthetic data. The CLI defaults to query preview. The optional API planner uses environment settings.

The SQL Server adapter requires an explicitly configured read-only connection and a compatible database. The public repository supplies no database, credentials, service certificate or deployment address. The Windows helper uses a separate OMS-RAG-Public directory. The normal demo does not install a persistent service.

The reconciliation tools compare data across installations and require the corresponding external applications and a configured reference database. The live benchmarking tools require a dedicated environment. Their saved private outputs and the original sealed sets are outside this repository. Run the exported checks in [source](../source/) to inspect the published measurements without those dependencies.
