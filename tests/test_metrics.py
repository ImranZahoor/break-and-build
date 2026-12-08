async def test_metrics_endpoint_exposes_request_histogram(client):
    await client.get("/healthz")
    r = await client.get("/metrics")
    assert r.status_code == 200
    assert "http_request_duration_seconds" in r.text
