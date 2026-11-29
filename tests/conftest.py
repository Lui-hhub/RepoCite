from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from repocite.core.common import write_json
from repocite.core.validators import freeze_queries, prepare_queries, verify_facts
from repocite.core.workspace import initialize

README = """# Atlas Kit

Process CSV files with Python 3.10+.

See [usage](docs/usage.md).

```python
print('csv')
```
"""


def commit(root: Path, message: str = "snapshot") -> str:
    subprocess.run(
        ["git", "add", "README.md", "docs", "tool.py"], cwd=root, check=True, capture_output=True
    )
    subprocess.run(["git", "commit", "-m", message], cwd=root, check=True, capture_output=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "repository"
    root.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    for key, value in (("user.name", "Test"), ("user.email", "test@example.invalid")):
        subprocess.run(["git", "config", key, value], cwd=root, check=True)
    (root / "README.md").write_text(README)
    (root / "docs").mkdir()
    (root / "docs/usage.md").write_text("# Usage\nRead a CSV file.\n")
    (root / "tool.py").write_text("def read_csv(path):\n    return path\n")
    commit(root)
    ws = initialize(root, "https://github.com/sampleco/atlas-kit", ["README.md"], offline=True)
    write_json(
        ws.artifact("facts.json"),
        {
            "facts": [
                {
                    "fact_id": "f1",
                    "statement": "Processes CSV with Python",
                    "file": "README.md",
                    "quote": "Process CSV files with Python 3.10+.",
                },
                {"fact_id": "f_unknown", "statement": "GPU support unknown", "status": "unknown"},
            ]
        },
    )
    return ws


@pytest.fixture
def frozen(workspace):
    verify_facts(workspace)
    write_json(
        workspace.artifact("queries.json"),
        {
            "queries": [
                {
                    "query_id": "q1",
                    "intent_id": "i1",
                    "intent_label": "CSV processing",
                    "query_text": "Which Python tools process CSV files locally?",
                    "is_representative": True,
                },
                {
                    "query_id": "q2",
                    "intent_id": "i1",
                    "intent_label": "CSV processing",
                    "query_text": "How can I read CSV files using Python?",
                },
                {
                    "query_id": "q3",
                    "intent_id": "i2",
                    "intent_label": "Runtime",
                    "query_text": "What CSV libraries work with Python 3.10?",
                    "is_representative": True,
                },
            ]
        },
    )
    queries, _ = prepare_queries(workspace)
    freeze_queries(workspace, queries)
    return workspace


@pytest.fixture
def proposal(frozen):
    document = {
        "change_id": "change1",
        "base_commit": frozen.run["base_commit"],
        "hypothesis": "Fact-supported wording for CSV use, pending observation.",
        "doc_edits": [
            {
                "file": "README.md",
                "old_text": "Process CSV files with Python 3.10+.",
                "new_text": "Process CSV files locally using Python 3.10+.",
                "intent_ids": ["i1"],
                "query_ids": ["q1"],
                "fact_ids": ["f1"],
                "reference_repos": ["https://github.com/example/other"],
                "reason": "Clarify local usage",
            }
        ],
        "metadata_suggestions": [],
    }
    return document
