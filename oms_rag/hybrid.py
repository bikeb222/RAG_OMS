"""Local E5 topic retrieval and equal-weight reciprocal rank fusion."""

import hashlib
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

from .knowledge import Document, TOPICS, search


REVISION = "614241f622f53c4eeff9890bdc4f31cfecc418b3"
FILES = {
    "model.onnx": "dd476dd0c2514e9b9be83aeb3853fac0763e0bdf4a71645407587d77c48a2d88",
    "tokenizer.json": "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39",
}


class LocalE5:
    def __init__(self, folder: Path):
        for name, digest in FILES.items():
            with (folder / name).open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ValueError(f"{name} 与固定 E5 版本不符。")
        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=512)
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        self.session = ort.InferenceSession(str(folder / "model.onnx"), options, providers=["CPUExecutionProvider"])

    def encode(self, text):
        tokens = self.tokenizer.encode(text)
        mask = np.array([tokens.attention_mask], dtype=np.int64)
        inputs = {"input_ids": np.array([tokens.ids], dtype=np.int64), "attention_mask": mask,
                  "token_type_ids": np.array([tokens.type_ids], dtype=np.int64)}
        hidden, = self.session.run(["last_hidden_state"], inputs)
        vector = hidden[0, mask[0].astype(bool)].mean(axis=0)
        return vector / np.linalg.norm(vector)


def build_vectors(encoder, path: Path, topics_sha: str):
    raw = TOPICS.read_bytes()
    if hashlib.sha256(raw).hexdigest() != topics_sha:
        raise ValueError("业务卡文件与 BM25 索引的指纹不一致。")
    cards = sorted(json.loads(raw), key=lambda c: c["id"])
    vectors = [encoder.encode("passage: " + "\n".join((c["title"], c["summary"], c["aliases"]))) for c in cards]
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp_path = Path(tmp.name)
    try:
        with temp_path.open("wb") as output:
            np.savez(output, ids=[c["id"] for c in cards], vectors=vectors, topics_sha=topics_sha, revision=REVISION)
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


class TopicVectors:
    def __init__(self, encoder, path: Path, db):
        self.encoder = encoder
        topics_sha = json.loads(db.execute("SELECT stats FROM meta").fetchone()[0])["topics_sha256"]
        with np.load(path, allow_pickle=False) as index:
            if str(index["topics_sha"]) != topics_sha or str(index["revision"]) != REVISION:
                raise ValueError("向量索引的业务卡或模型版本已变化，请重建索引。")
            self.ids = index["ids"].tolist()
            self.vectors = index["vectors"]
        self.cards = {r["id"]: Document(r["id"], r["scope"], r["kind"], r["title"], r["body"], json.loads(r["refs"]))
                      for r in db.execute("SELECT * FROM docs WHERE kind='topic'")}
        if (self.ids != sorted(self.cards) or self.vectors.shape != (len(self.ids), 384)
                or not np.isfinite(self.vectors).all()):
            raise ValueError("业务卡与向量索引不匹配，请重建向量索引。")

    def search(self, question):
        scores = self.vectors @ self.encoder.encode("query: " + question)
        # ids are stored in ascending order, so stable sorting resolves cosine ties by id.
        return [self.ids[i] for i in np.argsort(-scores, kind="stable")[:5]]

    def hybrid_search(self, db, question):
        lexical = search(db, question, kind="topic", limit=5)
        ids = rrf([d.id for d in lexical], self.search(question))
        return [self.cards[key] for key in ids]


def rrf(*rankings, limit: int | None = 5):
    scores = {}
    for ranking in rankings:
        for rank, card in enumerate(ranking, 1):
            scores[card] = scores.get(card, 0.0) + 1 / (60 + rank)
    return sorted(scores, key=lambda card: (-scores[card], card))[:limit]
