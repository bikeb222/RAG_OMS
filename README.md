# OMS-RAG

**Evaluating retrieval-augmented query planning in an order management system**

Guowei Zhao · December 2026

An inventory query for one product can return 12, 16 or 25 available units. Each answer uses the same calculation, but the warehouse scope changes. This study asks how a bilingual order management system retrieves the right business definition, when the planner uses it and how to check an answer that agrees with a reference total.

[Evaluation results](results/README.md) · [Application code](oms_rag/) · [Illustrated paper](paper/OMS-RAG-Paper.pdf) · [Latest three-part edition](paper/15-page-edition/) · [Presentations](presentation/)

## Run the synthetic demo

Use Python 3.11 or later with SQLite FTS5. The commands below use the Python standard library. They do not open a live database or call a language model.

```sh
git clone https://github.com/bikeb222/RAG_OMS.git
cd RAG_OMS
python -m oms_rag build
python -m oms_rag ask "货号 DEMO-01 在 W1 的可用库存是多少？" --planner rules --target demo
python -m oms_rag ask "货号 DEMO-01 的详情页可用库存是多少？" --planner rules --target demo
python -m oms_rag ask "货号 DEMO-01 的全仓可用库存是多少？" --planner rules --target demo
python -m oms_rag evaluate
python -m oms_rag evaluate-retrieval
```

The three questions should return **12**, **16** and **25** units, respectively. The application creates the sample database in memory from [demo.sql](oms_rag/demo.sql). It builds a local text index in `var/` from the [demo schema](knowledge/demo.json) and [18 definition cards](knowledge/topics.json).

The public schema contains 16 tables and 109 columns. The study used a larger source dictionary. The [results page](results/README.md) separates archived measurements from a fresh retrieval run on the public index. It includes the 100-question tuning sample, the two sealed evaluations, the 336 recorded ablation runs, browser experiments and links to the exported data.

### Optional web application

Use a virtual environment. The installed version set was tested with 64-bit Python 3.13. Run these commands after building the index.

```sh
python -m pip install -r requirements-web.txt
python -m oms_rag.web --target demo --host 127.0.0.1 --port 8113
```

Open [the local app](http://127.0.0.1:8113/) and try the first inventory question. The sample data and fixed rules work locally. More general questions can invoke an external planner. To enable it, configure `OPENAI_API_KEY` and a model available to your account through `OMS_RAG_OPENAI_MODEL`. Only use inputs you intend to send to that provider. No key is needed for the standalone presentation or the paper checks.

### Optional hybrid retrieval

Install the [hybrid dependencies](requirements-hybrid.txt). In `var/e5-small/`, save the pinned [E5 ONNX model](https://huggingface.co/intfloat/multilingual-e5-small/resolve/614241f622f53c4eeff9890bdc4f31cfecc418b3/onnx/model_qint8_avx512_vnni.onnx) as `model.onnx` and the [tokenizer](https://huggingface.co/intfloat/multilingual-e5-small/resolve/614241f622f53c4eeff9890bdc4f31cfecc418b3/onnx/tokenizer.json) as `tokenizer.json`. The encoder checks both file hashes. The published tests used the quantized CPU model referenced by [hybrid.py](oms_rag/hybrid.py).

```sh
python -m pip install -r requirements-hybrid.txt
python -m oms_rag build-vectors
python -m oms_rag evaluate-retrieval --retriever hybrid
python -m oms_rag.hybrid_eval
```

### Tests and evidence

```sh
python -m pip install -r requirements-web-test.txt -r requirements-hybrid.txt
python -m unittest discover -s tests
python source/verify_counts.py
python source/fixture_replay.py
python tools/render_results.py
```

For Windows supervisor tests, install [the Windows requirements](requirements-windows.txt) too. To test the browser workflow with Microsoft Edge installed, run `python -m tools.check_web_browser --channel msedge`. The test launches a temporary demo on an available loopback port.

[Evaluation fixtures](eval/README.md) describe the public question sets. [Implementation notes](docs/README.md) cover the modules, optional integrations and limitations.

## Paper and presentation

| File | Contents |
| --- | --- |
| Latest three-part edition | [Main text, 15 pages](paper/15-page-edition/01-OMS-RAG-Main-Text-15p.pdf) · [Figures and tables, 9 pages](paper/15-page-edition/02-OMS-RAG-Figures-and-Tables.pdf) · [References, 3 pages](paper/15-page-edition/03-OMS-RAG-References.pdf) |
| [Illustrated paper](paper/OMS-RAG-Paper.pdf) | The complete 20-page paper with 10 figures, six tables and 18 references |
| [Manuscript](paper/OMS-RAG-Manuscript.pdf) and [figures](paper/OMS-RAG-Figures.pdf) | The illustrated edition with tables and references in a 15-page manuscript, plus a 10-page companion with each figure and its caption |
| [LaTeX source](source/) | Manuscript, bibliography, vector graphics, public data and verification scripts |
| [Animated presentation](presentation/OMS-RAG.html) | Nine interactive slides with 59 animation steps and a five-question offline demo |
| [PowerPoint](presentation/OMS-RAG.pptx) | Fifteen slides with speaker notes. Separate slides show the retry, export and follow-up paths. |

Download the HTML file and open it in a browser with JavaScript enabled. The GitHub file viewer shows source code. The downloaded file includes the animation libraries, icons and example data. It runs locally without installation.

Click or press **Right Arrow** to advance, **Left Arrow** to go back and **1–9** to jump to a slide. Press **F** for full screen where supported. On a touch screen, swipe left or right. On slide 9, choose **Try offline demo** to use synthetic orders and a saved catalog summary. The **Open live OMS** option requires an address and access to a separate service.

## What the evaluation shows

* **Retrieval.** On 40 Chinese questions, reciprocal rank fusion placed the target definition first 22 times and in the first five all 40 times. [Ranking summaries](source/data/retrieval_extras.csv)
* **Planning.** On 50 different requests supported by fixed rules, expanding the candidate list from one to five increased correct answers from 44 to 50. On 38 development questions handled by the model, excluding a prespecified card changed the ordinary match rate by −7.9 percentage points. The 95% interval from −17.1 to 0.0 includes zero. [Rule results](source/data/rule_prefixes.csv) · [Paired estimates](source/data/ablation_summary.csv)
* **Verification.** Strict passes stayed at 40 of 54 held-out originals and rose from 37 to 44 of 60 sealed paraphrases across two archived configurations. The revised runs produced 96 ordinary matches in total. Additional checks flagged 12 of them for review. The records do not establish the cause of those flags. [Archived scores](source/data/scores.csv) · [Flag histories](source/data/flag_audit.csv)

The presentation uses a November 29 catalog snapshot. Figure 4 in the paper uses November 25. These snapshots differ by six readable columns. The sales walkthrough uses sample quantities. The scripted retry illustrates the system design. Neither example contributes to the reported scores.

## What the verification scripts check

The script `verify_counts.py` checks the exported rankings, rule observations, ablation estimates and paired tests. The script `fixture_replay.py` runs the two public counterexamples in SQLite. Run `python retrieval_extras.py` in a working copy to regenerate two ranking summaries. The [evidence guide](source/README.md) lists the tables and figures each file supports.

## Build the PDFs

From `source/`, run the following commands with Tectonic. The first run may need to download TeX packages.

```sh
tectonic main-text-15p.tex
tectonic main.tex
tectonic manuscript.tex
tectonic figures-only.tex
```

XeLaTeX with BibTeX also works. See the [build instructions](source/README.md#build-and-edit) for the compilation sequence.

## Scope and credits

This [research archive](https://github.com/bikeb222/RAG_OMS) includes a portable edition of the application, the report, presentations and verification materials. The original development history remains private. Commit identifiers in the paper refer to that development history. The archive excludes operational records, private logs, sealed questions, pairing keys, credentials and live service addresses. The scripts check the exported evidence. Live model runs require the original environment.

The presentation bundles GSAP, Lucide icons and Simple Icons marks. [Asset credits](presentation/THIRD-PARTY.md) and [Lucide and Feather notices](source/figures/deck/lucide-LICENSE.txt) accompany the files.
