from fastapi.testclient import TestClient

from app.main import app

c = TestClient(app)


def _league():
    key = c.post("/api/league/demo").json()["key"]
    lg = c.get(f"/api/league/{key}").json()
    return key, lg


def test_finder_returns_helpful_fair_trades():
    key, lg = _league()
    me = lg["teams"][0]["id"]
    r = c.post(f"/api/league/{key}/find_trades", json={"team_id": me}).json()
    assert r["trades"], "expected some trades"
    mine = {p["id"] for p in lg["teams"][0]["players"]}
    for t in r["trades"]:
        # win-win by default: both teams gain, and neither gives away much more value
        assert t["gain"] >= 0.05 and t["partner_gain"] >= 0.05   # rounded to 2 dp
        assert t["partner_net"] >= -0.20 - 1e-9 and t["my_net"] >= -0.20 - 1e-9
        assert {p["id"] for p in t["give"]} <= mine
        assert not ({p["id"] for p in t["get"]} & mine)
        assert t["partner_id"] != me


def test_priorities_untouchables_shop_and_targets():
    key, lg = _league()
    team = lg["teams"][0]; me = team["id"]
    ids = [p["id"] for p in team["players"]]
    need = c.post(f"/api/league/{key}/find_trades", json={"team_id": me, "weights": {"blk": 2, "reb": 2, "stl": 2}}).json()
    top = need["trades"][0]["cat_delta"]
    assert top["blk"] + top["reb"] + top["stl"] > 0
    keep = ids[:3]
    r = c.post(f"/api/league/{key}/find_trades", json={"team_id": me, "untouchable": keep, "fairness": "any"}).json()
    assert all(not ({p["id"] for p in t["give"]} & set(keep)) for t in r["trades"])
    shop = ids[5]
    r = c.post(f"/api/league/{key}/find_trades", json={"team_id": me, "shop": [shop], "fairness": "any"}).json()
    assert r["trades"] and all(shop in {p["id"] for p in t["give"]} for t in r["trades"])
    other = lg["teams"][3]
    tgt = other["players"][0]["id"]
    r = c.post(f"/api/league/{key}/find_trades", json={"team_id": me, "targets": [tgt], "fairness": "any"}).json()
    assert all(tgt in {p["id"] for p in t["get"]} and t["partner_id"] == other["id"] for t in r["trades"])
    bad = c.post(f"/api/league/{key}/find_trades", json={"team_id": me, "weights": {c_: 0 for c_ in lg["cats"]}})
    assert bad.status_code == 400


def test_fair_by_value_mode_and_shopping_interest():
    key, lg = _league()
    team = lg["teams"][0]; me = team["id"]
    r = c.post(f"/api/league/{key}/find_trades", json={"team_id": me, "fairness": "fair"}).json()
    assert all(t["partner_net"] >= -0.10 - 1e-9 for t in r["trades"])
    shop = team["players"][2]["id"]
    r = c.post(f"/api/league/{key}/find_trades", json={"team_id": me, "shop": [shop]}).json()
    assert len(r["interest"]) == 1 and r["interest"][0]["player"]["id"] == shop
    gains = [t["gain"] for t in r["interest"][0]["teams"]]
    assert len(gains) == len(lg["teams"]) - 1 and gains == sorted(gains, reverse=True)
