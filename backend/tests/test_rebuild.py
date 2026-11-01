"""Graph rebuild from approved facts (recovery / migration) and the monitor's out-of-sync auto-fix."""

from graphbuilder import cli, jobs, monitor
from graphbuilder.graph import get_graph_store

from .conftest import DOC1, DOC2


def _approved_ws(client, ws="rb"):
    client.post("/api/workspaces", json={"id": ws, "name": ws, "seed": "bfsi"})
    for i, d in enumerate((DOC1, DOC2)):
        client.post(f"/api/workspaces/{ws}/documents/text", json={"title": f"d{i}", "text": d})
    jobs.drain()
    items = client.get(f"/api/workspaces/{ws}/candidates", params={"limit": 500}).json()["items"]
    ids = [c["id"] for c in items if not c["errors"]]
    client.post(f"/api/workspaces/{ws}/candidates/bulk", json={"ids": ids, "action": "approve"})
    return client.get(f"/api/workspaces/{ws}/stats").json()["graph"]


def test_rebuild_restores_graph_exactly(client):
    before = _approved_ws(client)
    assert before["nodes"] >= 5
    get_graph_store().clear("rb")                                   # simulate a lost graph volume
    assert client.get("/api/workspaces/rb/stats").json()["graph"]["nodes"] == 0
    jid = client.post("/api/workspaces/rb/graph/rebuild").json()["job_id"]
    jobs.drain()
    res = client.get(f"/api/workspaces/rb/jobs/{jid}").json()["result"]
    after = client.get("/api/workspaces/rb/stats").json()["graph"]
    assert (after["nodes"], after["edges"]) == (before["nodes"], before["edges"])
    assert res["nodes"] >= after["nodes"] and res["skipped"] == 0
    # provenance survives the rebuild
    node = get_graph_store().export("rb").nodes[0]
    assert node.sources and node.sources[0].evidence


def test_monitor_detects_lost_graph_and_queues_rebuild(client):
    before = _approved_ws(client, "rb2")
    get_graph_store().clear("rb2")
    monitor.run_workspace("rb2", endpoint_findings=[])
    alerts = client.get("/api/workspaces/rb2/alerts").json()["alerts"]
    a = next(x for x in alerts if x["kind"] == "graph_out_of_sync")
    assert a["severity"] == "critical" and "rebuild" in a["auto_action"].lower()
    jobs.drain()                                                   # the auto-queued rebuild runs
    assert client.get("/api/workspaces/rb2/stats").json()["graph"]["nodes"] == before["nodes"]
    monitor.run_workspace("rb2", endpoint_findings=[])            # condition cleared -> alert auto-resolves
    left = client.get("/api/workspaces/rb2/alerts", params={"status": "all"}).json()["alerts"]
    assert all(x["status"] == "resolved" for x in left if x["kind"] == "graph_out_of_sync")


def test_cli_rebuild(client, capsys):
    before = _approved_ws(client, "rb3")
    get_graph_store().clear("rb3")
    cli.main(["rebuild-graph", "--ws", "rb3"])
    assert "rebuilt graph for rb3" in capsys.readouterr().out
    assert client.get("/api/workspaces/rb3/stats").json()["graph"]["nodes"] == before["nodes"]
