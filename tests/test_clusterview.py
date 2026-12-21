from lb import clusterview as cv


def test_mcp_handshake_and_tools():
    init = cv.mcp(None, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                         "params": {"protocolVersion": "2025-06-18"}})
    assert init["result"]["serverInfo"]["name"] == "lb-cluster"
    assert init["result"]["capabilities"] == {"tools": {}}
    assert cv.mcp(None, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    names = {t["name"] for t in cv.mcp(None, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]}
    assert {"cluster_overview", "node_processes", "node_disk", "list_jobs", "job_logs"} <= names
    bad = cv.mcp(None, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "rm_rf"}})
    assert bad["error"]["code"] == -32602
    assert cv.mcp(None, {"jsonrpc": "2.0", "id": 4, "method": "nope"})["error"]["code"] == -32601
