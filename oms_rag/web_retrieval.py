"""Keep one local encoder per web worker and refresh cards when the knowledge index changes."""
import logging
from pathlib import Path
from threading import Lock

from .knowledge import ROOT


class WebRetrieval:
    def __init__(self, mode, index):
        if mode not in {"auto", "hybrid", "bm25"}:
            raise ValueError("OMS_RAG_WEB_RETRIEVER must be auto, hybrid or bm25.")
        self.mode = mode
        self.sidecar = Path(index).with_suffix(".topics-e5.npz")
        self.model_dir = ROOT / "var/e5-small"
        self.encoder = self.vectors = self.version = None
        self.lock = Lock()

    def for_index(self, db):
        if self.mode == "bm25":
            return None
        try:
            modified = self.sidecar.stat().st_mtime_ns
        except FileNotFoundError:
            modified = None
        version = (db.execute("SELECT stats FROM meta").fetchone()[0], modified)
        with self.lock:
            if version != self.version:
                try:
                    if modified is None:
                        raise FileNotFoundError("Missing business-card vector index")
                    from .hybrid import LocalE5, TopicVectors
                    if self.encoder is None:
                        self.encoder = LocalE5(self.model_dir)
                    self.vectors = TopicVectors(self.encoder, self.sidecar, db)
                except (ImportError, OSError, ValueError) as error:
                    self.vectors = None
                    if self.mode == "hybrid":
                        raise RuntimeError("Hybrid retrieval is unavailable. Check the E5 files and rebuild the card vectors.") from error
                    logging.getLogger(__name__).warning("Using BM25 for this index: %s", error)
                self.version = version
            return self.vectors
