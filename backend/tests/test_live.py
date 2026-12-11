"""Live updates over WebSocket: who is told what, and when.

Most tests use the in-process hub (LIVE_UPDATES=memory, set in conftest). The
last one runs the real Redis path and is skipped when Redis is not reachable.
"""

import time

import pytest
import redis
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import live
from app.config import settings
from app.main import app
from tests.test_api import bid, make_rfq, make_suppliers


def test_details_socket_is_told_about_a_bid(client, clock):
    rfq_id = make_rfq(client)
    (s1,) = make_suppliers(client, "Acme")
    clock.set(10, 30)
    with client.websocket_connect(f"/api/ws/rfqs/{rfq_id}") as ws:
        assert ws.receive_json() == {"type": "ready"}
        assert bid(client, rfq_id, s1, 1000).status_code == 201
        assert ws.receive_json() == {"type": "rfq_changed", "rfq_id": rfq_id, "reason": "bid"}


def test_details_socket_ignores_other_rfqs(client, clock):
    mine = make_rfq(client, ref="MINE")
    other = make_rfq(client, ref="OTHER")
    (s1,) = make_suppliers(client, "Acme")
    clock.set(10, 30)
    with client.websocket_connect(f"/api/ws/rfqs/{mine}") as ws:
        ws.receive_json()  # ready
        bid(client, other, s1, 900)
        bid(client, mine, s1, 1000)
        # The first message is about this RFQ: the other bid was never sent here.
        assert ws.receive_json()["rfq_id"] == mine


def test_list_socket_is_told_about_every_rfq(client, clock):
    (s1,) = make_suppliers(client, "Acme")
    with client.websocket_connect("/api/ws/rfqs") as ws:
        ws.receive_json()  # ready
        rfq_id = make_rfq(client)
        assert ws.receive_json() == {"type": "rfq_changed", "rfq_id": rfq_id, "reason": "created"}
        clock.set(10, 30)
        client.get(f"/api/rfqs/{rfq_id}")  # sweep: SCHEDULED -> ACTIVE
        assert ws.receive_json()["reason"] == "status"
        bid(client, rfq_id, s1, 1000)
        assert ws.receive_json()["reason"] == "bid"


def test_close_is_pushed(client, clock):
    rfq_id = make_rfq(client, close=(18, 0), forced=(18, 30))
    clock.set(10, 30)
    client.get(f"/api/rfqs/{rfq_id}")  # now ACTIVE, before anyone listens
    with client.websocket_connect(f"/api/ws/rfqs/{rfq_id}") as ws:
        ws.receive_json()  # ready
        clock.set(18, 1)
        client.get("/api/rfqs")  # runs the same sweep the Celery job runs
        assert ws.receive_json() == {"type": "rfq_changed", "rfq_id": rfq_id, "reason": "status"}
    assert client.get(f"/api/rfqs/{rfq_id}").json()["status"] == "CLOSED"


def test_unknown_rfq_is_refused(client):
    with pytest.raises(WebSocketDisconnect) as exc, client.websocket_connect("/api/ws/rfqs/999"):
        pass
    assert exc.value.code == 4404


def test_subscriptions_are_released_on_disconnect(client):
    rfq_id = make_rfq(client)
    with client.websocket_connect(f"/api/ws/rfqs/{rfq_id}") as ws:
        ws.receive_json()
        assert live.hub.subscriber_count() == 1
    deadline = time.monotonic() + 2
    while live.hub.subscriber_count() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert live.hub.subscriber_count() == 0


def test_bid_succeeds_when_redis_is_down(client, clock, monkeypatch):
    rfq_id = make_rfq(client)
    (s1,) = make_suppliers(client, "Acme")
    clock.set(10, 30)
    monkeypatch.setattr(settings, "live_updates", "redis")
    monkeypatch.setattr(settings, "redis_url", "redis://127.0.0.1:1/0")  # nothing listens
    monkeypatch.setattr(live, "_redis", None)
    r = bid(client, rfq_id, s1, 1000)
    assert r.status_code == 201, r.text
    monkeypatch.setattr(live, "_redis", None)  # drop the client bound to the bad URL


def _redis_reachable() -> bool:
    try:
        return bool(redis.Redis.from_url(settings.redis_url, socket_connect_timeout=0.5).ping())
    except redis.RedisError:
        return False


@pytest.mark.skipif(not _redis_reachable(), reason="Redis not reachable")
def test_update_travels_through_redis(clock, monkeypatch):
    """A publish from any process reaches sockets via the Redis relay."""
    monkeypatch.setattr(settings, "live_updates", "redis")
    monkeypatch.setattr(live, "_redis", None)
    with TestClient(app) as client:  # lifespan starts the relay in redis mode
        rfq_id = make_rfq(client)
        (s1,) = make_suppliers(client, "Acme")
        clock.set(10, 30)
        r = redis.Redis.from_url(settings.redis_url)
        deadline = time.monotonic() + 5
        while r.pubsub_numsub(live.CHANNEL)[0][1] == 0:  # relay subscribed?
            assert time.monotonic() < deadline, "relay never subscribed"
            time.sleep(0.05)
        with client.websocket_connect(f"/api/ws/rfqs/{rfq_id}") as ws:
            ws.receive_json()  # ready
            assert bid(client, rfq_id, s1, 1000).status_code == 201
            assert ws.receive_json() == {
                "type": "rfq_changed",
                "rfq_id": rfq_id,
                "reason": "bid",
            }
    monkeypatch.setattr(live, "_redis", None)
