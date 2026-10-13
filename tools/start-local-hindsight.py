"""Start the locally installed Hindsight API using the standalone backend settings."""

import os
from pathlib import Path

from dotenv import load_dotenv

root = Path(__file__).resolve().parents[1]
load_dotenv(root / "backend/.env", override=False)

api_key = os.getenv("DEEPSEEK_API_KEY")
if not api_key:
    raise SystemExit("DEEPSEEK_API_KEY is required in backend/.env")

os.environ.update({
    "HINDSIGHT_API_LLM_PROVIDER": "deepseek",
    "HINDSIGHT_API_LLM_MODEL": os.getenv("DEEPSEEK_MODEL", "deepseek-flash"),
    "HINDSIGHT_API_LLM_BASE_URL": "https://api.deepseek.com",
    "HINDSIGHT_API_LLM_API_KEY": api_key,
    "HINDSIGHT_API_EMBEDDINGS_LOCAL_MODEL": "BAAI/bge-m3",
    "HINDSIGHT_API_RERANKER_LOCAL_MODEL": "BAAI/bge-reranker-v2-m3",
    "HINDSIGHT_API_EMBEDDINGS_LOCAL_FORCE_CPU": "true",
    "HINDSIGHT_API_RERANKER_LOCAL_FORCE_CPU": "true",
    "HINDSIGHT_API_WORKER_ID": "charm-local-1",
})
binary = Path.home() / ".local/share/charm-agent-tools/hindsight-venv/bin/hindsight-api"
if not binary.exists():
    raise SystemExit(f"Install Hindsight before starting it: {binary}")
os.execv(binary, [str(binary), "--host", "127.0.0.1"])
