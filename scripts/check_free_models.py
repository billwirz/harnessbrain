"""Query OpenRouter for currently available free-tier models with tool support."""

import json
import os
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from dotenv import load_dotenv

load_dotenv()

key = os.environ.get("OPENROUTER_API_KEY", "")
req = urllib.request.Request(
    "https://openrouter.ai/api/v1/models",
    headers={"Authorization": f"Bearer {key}", "HTTP-Referer": "claudetest2"},
)
with urllib.request.urlopen(req, timeout=15) as r:
    data = json.loads(r.read())

free_models = [
    m
    for m in data.get("data", [])
    if ":free" in m.get("id", "") and m.get("context_length", 0) >= 8000
]

# Sort by context length descending
free_models.sort(key=lambda m: m.get("context_length", 0), reverse=True)

print(f"Free-tier models with >=8K context: {len(free_models)}\n")
print(f"{'ID':<55} {'Context':>10}  Modalities")
print("-" * 90)
for m in free_models:
    mid = m["id"]
    ctx = m.get("context_length", 0)
    mods = str(m.get("architecture", {}).get("modality", ""))
    print(f"{mid:<55} {ctx:>10}  {mods}")
