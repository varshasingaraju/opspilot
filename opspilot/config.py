"""Facts about the system OpsPilot looks after: ShopLite, running in Docker Compose.

Addresses can be overridden with environment variables, so the same code keeps
working when OpsPilot itself moves into Docker in week 6.
"""

import os
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
KNOWLEDGE_DIR = PROJECT_DIR / "knowledge"
POSTMORTEM_DIR = KNOWLEDGE_DIR / "postmortems"  # OpsPilot writes its incident reports here (long-term memory)
CACHE_DIR = PROJECT_DIR / ".cache"  # downloaded models and the vector database
# OpsPilot's own records: incidents, audit log, save points. The evaluation uses its own folder.
DATA_DIR = Path(os.environ.get("OPSPILOT_DATA_DIR", PROJECT_DIR / "data"))
# Long-term memory switches. The evaluation sets both to 0, so past incidents can't leak answers into tests.
SAVE_POSTMORTEMS = os.environ.get("OPSPILOT_SAVE_POSTMORTEMS", "1") != "0"  # write a postmortem after each incident
USE_POSTMORTEMS = os.environ.get("OPSPILOT_USE_POSTMORTEMS", "1") != "0"  # let the knowledge search read them

COMPOSE_PROJECT = os.environ.get("COMPOSE_PROJECT", "opspilot")
PROMETHEUS_URL = os.environ.get("PROMETHEUS_URL", "http://127.0.0.1:9090")
ALERTMANAGER_URL = os.environ.get("ALERTMANAGER_URL", "http://127.0.0.1:9093")

# The services OpsPilot may look at, and where each one's admin API is reachable.
SERVICES = {
    name: os.environ.get(f"{name.upper()}_URL", f"http://127.0.0.1:{port}")
    for name, port in {"gateway": 8080, "orders": 8081, "payments": 8082, "inventory": 8083, "bank": 8084}.items()
}

# Limits set in docker-compose.yml. Reported next to usage so the agent can see how close to the edge a service is.
CPU_LIMIT_CORES = 0.5
MEMORY_LIMIT_MB = 256
