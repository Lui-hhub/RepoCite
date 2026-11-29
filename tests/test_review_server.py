import os
import threading
import time

import httpx
import pytest

from repocite.core.common import RepoCiteError, read_json, write_json
from repocite.core.gaps import analyze_gaps
from repocite.core.measure import create_batch, export_manual, import_results
from repocite.core.validators import verify_proposal
from repocite.review.server import (
    DEFAULT_TTL_SECONDS,
    create_server,
    launch_background_review,
    resolve_port,
    resolve_ttl,
    serve_with_ttl,
    stop_existing_server,
)
from repocite.review.store import render_feedback_md


def test_resolve_port_env_and_override(monkeypatch):
    monkeypatch.delenv("REPOCITE_REVIEW_PORT", raising=False)
    assert resolve_port() == 8765
    monkeypatch.setenv("REPOCITE_REVIEW_PORT", "9090")
    assert resolve_port() == 9090
    assert resolve_port(7777) == 7777


def test_resolve_ttl_default_env_and_override(monkeypatch):
    monkeypatch.delenv("REPOCITE_REVIEW_TTL_SECONDS", raising=False)
    assert resolve_ttl() == DEFAULT_TTL_SECONDS == 10800
    monkeypatch.setenv("REPOCITE_REVIEW_TTL_SECONDS", "600")
    assert resolve_ttl() == 600
    assert resolve_ttl(0) == 0
    with pytest.raises(RepoCiteError, match="TTL"):
        resolve_ttl(-1)
    monkeypatch.setenv("REPOCITE_REVIEW_TTL_SECONDS", "abc")
    with pytest.raises(RepoCiteError, match="REPOCITE_REVIEW_TTL_SECONDS"):
        resolve_ttl()


def test_serve_with_ttl_auto_shuts_down(frozen, tmp_path, monkeypatch):
    monkeypatch.setenv("REPOCITE_CONFIG_HOME", str(tmp_path / "cfg"))
    server = create_server(frozen, host="127.0.0.1", port=0)
    expired = serve_with_ttl(server, ttl_seconds=0.15)
    assert expired is True
    assert server.ttl_seconds == 0.15
    assert server.expires_at is not None


def test_shutdown_endpoint_requires_token(frozen, tmp_path, monkeypatch):
    monkeypatch.setenv("REPOCITE_CONFIG_HOME", str(tmp_path / "cfg"))
    server = create_server(frozen, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=serve_with_ttl, args=(server, 30), daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    try:
        with httpx.Client(base_url=base_url, timeout=5) as client:
            for _ in range(40):
                try:
                    if client.get("/api/state").status_code == 200:
                        break
                except httpx.HTTPError:
                    time.sleep(0.05)
            bad = client.post("/api/shutdown", json={"token": "wrong"})
            assert bad.status_code == 403
            ok = client.post("/api/shutdown", json={"token": server.token})
            assert ok.status_code == 200
    finally:
        thread.join(timeout=3)


def test_background_launch_and_port_takeover(frozen, tmp_path, monkeypatch):
    monkeypatch.setenv("REPOCITE_CONFIG_HOME", str(tmp_path / "cfg"))
    port = None
    try:
        first = launch_background_review(frozen, host="127.0.0.1", port=0, ttl_seconds=60)
        port = first["port"]
        pid1 = first["pid"]
        assert first["replaced_previous"] is False
        assert first["ttl_seconds"] == 60
        assert httpx.get(f"{first['url']}api/state", timeout=3).status_code == 200

        second = launch_background_review(frozen, host="127.0.0.1", port=port, ttl_seconds=120)
        pid2 = second["pid"]
        assert second["replaced_previous"] is True
        assert pid2 != pid1
        assert httpx.get(f"{second['url']}api/state", timeout=3).status_code == 200

        # Confirm the old process exited cleanly.
        for _ in range(30):
            try:
                os.kill(pid1, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                break
        else:
            pytest.fail(f"Previous server process {pid1} did not exit")
    finally:
        if port:
            stop_existing_server("127.0.0.1", port)


def test_review_server_end_to_end_annotations_and_decision(frozen, proposal, tmp_path, monkeypatch):
    monkeypatch.setenv("REPOCITE_CONFIG_HOME", str(tmp_path / "cfg"))
    from repocite.models import RunnerConfig

    config = RunnerConfig(kind="manual")
    batch = create_batch(frozen, "manual", config)
    pack = tmp_path / "pack.json"
    export_manual(frozen, batch["batch_id"], pack)
    res_path = tmp_path / "results.json"
    write_json(
        res_path,
        {
            "batch_id": batch["batch_id"],
            "results": [
                {
                    "call_id": t["call_id"],
                    "query_text": t["query_text"],
                    "result": {
                        "answer": "Use https://github.com/other/csv.",
                        "searched": True,
                        "sources": ["https://github.com/other/csv"],
                    },
                    "raw_output": "Use https://github.com/other/csv.",
                }
                for t in read_json(pack)["tasks"]
            ],
        },
    )
    import_results(frozen, batch["batch_id"], res_path)
    analyze_gaps(frozen, "manual")

    prop_path = frozen.artifact("draft.json")
    write_json(prop_path, proposal)
    verify_proposal(frozen, prop_path)

    server = create_server(frozen, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    try:
        with httpx.Client(base_url=base_url, timeout=5) as client:
            home = client.get("/")
            assert home.status_code == 200 and "RepoCite" in home.text

            state_resp = client.get("/api/state")
            assert state_resp.status_code == 200
            state = state_resp.json()
            keys = {d["doc_key"] for d in state["docs"]}
            assert {"queries", "gaps", "proposal:change1"} <= keys

            bad_doc = client.get("/api/doc", params={"key": "../../etc/passwd"})
            assert bad_doc.status_code == 400

            doc_resp = client.get("/api/doc", params={"key": "proposal:change1"})
            assert doc_resp.status_code == 200
            assert "change1" in doc_resp.json()["markdown"]

            ann_resp = client.post(
                "/api/annotations",
                json={
                    "doc_key": "proposal:change1",
                    "quote": "Process CSV files locally using Python 3.10+.",
                    "line_start": 10,
                    "line_end": 12,
                    "section": "3. Unified Diff 预览",
                    "tag": "metadata",
                    "comment": "请顺便补充 GitHub description 和 topics 建议。",
                },
            )
            assert ann_resp.status_code == 201
            ann_id = ann_resp.json()["annotation"]["id"]

            dec_resp = client.post(
                "/api/decision",
                json={
                    "doc_key": "proposal:change1",
                    "decision": "changes_requested",
                    "summary": "需要补充缺失的召回词与 GitHub 元信息。",
                },
            )
            assert dec_resp.status_code == 200

            feedback_json = read_json(frozen.artifact("review_feedback.json"))
            assert feedback_json["documents"]["proposal:change1"]["decision"] == "changes_requested"
            assert len(feedback_json["annotations"]) == 1

            feedback_md = frozen.artifact("review_feedback.md").read_text(encoding="utf-8")
            assert "changes_requested" in feedback_md
            assert "请顺便补充 GitHub description 和 topics 建议。" in feedback_md
            assert "Process CSV files locally using Python 3.10+." in feedback_md

            del_resp = client.delete(f"/api/annotations/{ann_id}")
            assert del_resp.status_code == 200
            assert read_json(frozen.artifact("review_feedback.json"))["annotations"] == []
            assert "暂无" not in render_feedback_md(
                frozen, read_json(frozen.artifact("review_feedback.json"))
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
