from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from oms_rag.knowledge import TOPICS, build, read_index


@contextmanager
def temporary_index():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        index, source, topics = (root / name for name in ("knowledge.db", "source.json", "topics.json"))
        source.write_text(json.dumps({"说明": {"字段行格式": ["Ordinal", "Column", "Type", "Nullable"]},
                                      "tables": {}}), encoding="utf-8")
        cards = json.loads(TOPICS.read_text(encoding="utf-8"))
        topics.write_text(json.dumps([dict(card, columns={}, pointers=[]) for card in cards]), encoding="utf-8")
        build(source, index, topics_path=topics)
        with read_index(index) as db:
            yield db
