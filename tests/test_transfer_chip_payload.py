"""Regression for GW17: wildcard sent as legacy boolean was ignored by FPL -> 10 transfers, -32 pts."""
from types import SimpleNamespace

from src.infrastructure.fpl.client import FPLClient


def _t(out_id, in_id):
    return SimpleNamespace(
        player_out=SimpleNamespace(id=out_id, selling_price=50, now_cost=55),
        player_in=SimpleNamespace(id=in_id, now_cost=60),
    )


def _client():
    c = FPLClient(email="", password="", cookie="", bearer_token="", refresh_token="", dry_run=False)
    return c


def test_payload_uses_chip_field_like_fpl_site():
    p = FPLClient.build_transfer_payload(1, [_t(1, 2)], 17, "wildcard")
    assert p["chip"] == "wildcard"
    assert "wildcard" not in p and "freehit" not in p
    assert set(p) == {"chip", "entry", "event", "transfers"}


def test_payload_without_chip_is_null():
    assert FPLClient.build_transfer_payload(1, [_t(1, 2)], 17, None)["chip"] is None
    assert FPLClient.build_transfer_payload(1, [_t(1, 2)], 17, "3xc")["chip"] is None


def test_aborts_transfers_when_wildcard_not_pending():
    c = _client()
    posted = []
    c._post_transfers = lambda tid, payload: posted.append(payload) or {"status": "success", "success": True}
    c._get_chip_status = lambda tid, chip: {"name": "wildcard", "status_for_entry": "available", "is_pending": False}
    res = c.make_transfers(1, [_t(i, i + 100) for i in range(10)], 17, "wildcard")
    assert res["success"] is False
    assert len(posted) == 1 and posted[0]["transfers"] == []  # only the activation attempt, no real transfers


def test_executes_after_pending_and_verifies():
    c = _client()
    posted = []
    c._post_transfers = lambda tid, payload: posted.append(payload) or {"status": "success", "success": True}
    c._get_chip_status = lambda tid, chip: {"name": "wildcard", "status_for_entry": "proposed", "is_pending": True}
    c._chip_registered_in_history = lambda tid, chip, gw: True
    res = c.make_transfers(1, [_t(1, 2), _t(3, 4)], 17, "wildcard")
    assert res["success"] and res["chip_verified"]
    assert len(posted) == 2 and posted[1]["chip"] == "wildcard" and len(posted[1]["transfers"]) == 2


def test_fails_if_chip_missing_after_transfers():
    c = _client()
    c._post_transfers = lambda tid, payload: {"status": "success", "success": True}
    states = iter([{"is_pending": True}, {"status_for_entry": "available", "is_pending": False}])
    c._get_chip_status = lambda tid, chip: next(states)
    c._chip_registered_in_history = lambda tid, chip, gw: False
    assert c.make_transfers(1, [_t(1, 2)], 17, "freehit")["success"] is False


def test_chips_available_resets_each_half():
    used = [{"name": "bboost", "event": 12}, {"name": "3xc", "event": 16}]
    first = FPLClient.compute_chips_available(used, 18)
    assert first == {"wildcard": 1, "freehit": 1, "3xc": 0, "bboost": 0}
    second = FPLClient.compute_chips_available(used, 20)
    assert second == {"wildcard": 1, "freehit": 1, "3xc": 1, "bboost": 1}


def test_wildcard_once_per_half():
    used = [{"name": "wildcard", "event": 18}]
    assert FPLClient.compute_chips_available(used, 19)["wildcard"] == 0
    assert FPLClient.compute_chips_available(used, 25)["wildcard"] == 1
