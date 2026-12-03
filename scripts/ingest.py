"""Initialise the schema and ingest the KB.  Usage: python -m scripts.ingest"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings  # noqa: E402
from app.database.connection import init_db  # noqa: E402
from app.database.repositories import index_summary  # noqa: E402
from app.ingestion.loader import run_ingestion  # noqa: E402
from app.logging_config import configure_logging  # noqa: E402
from app.retrieval.embeddings import OpenAIEmbedder  # noqa: E402


def main() -> int:
    configure_logging("WARNING")
    init_db()
    manifest = run_ingestion(OpenAIEmbedder(get_settings()))
    print(json.dumps(manifest.as_dict(), indent=2, default=str))
    print("\nIndex state (from the database):")
    for row in index_summary():
        print(f"  {row['doc_id']:7} status={row['status']:10} indexed={row['is_indexed']!s:5} "
              f"active_chunks={row['active_chunks']}  {row['exclusion_reason'] or ''}")
    return 1 if manifest.parse_failures or manifest.embedding_failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
