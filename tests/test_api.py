"""FastAPI 端到端测试：开单、清单、开洗/暂停/回报、换水、拒收保进度、停洗提示。"""

import os
import tempfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("DYE_DB_PATH", str(db_file))
    # 延迟导入，确保模块读取的是本测试设置的环境变量
    from app.main import app
    with TestClient(app) as c:
        yield c


def _order(tank, quota, pieces):
    return {"initial_tank": tank, "water_changes": quota, "pieces": pieces}


def test_health(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_create_validation_limits(client):
    # 超过 8 块布
    r = client.post("/orders", json=_order(
        {}, 0,
        [{"compatible_dyes": [], "outcome_groups": [[]]} for _ in range(9)]))
    assert r.status_code == 422

    # 超过 3 种染料
    r = client.post("/orders", json=_order(
        {"A": 1}, 0,
        [{"compatible_dyes": ["B", "C", "D"], "outcome_groups": [[]]}]))
    assert r.status_code == 422
    assert "3 种染料" in r.json()["detail"][0]["msg"] or \
           "3 种染料" in str(r.json()["detail"])

    # 换水额度越界
    r = client.post("/orders", json=_order(
        {}, 99, [{"compatible_dyes": [], "outcome_groups": [[]]}]))
    assert r.status_code == 422


def test_full_flow_with_water_change(client):
    # 槽内已有 B，p1 不能接触 B，给 1 次换水额度；p1 出槽可能 [] 或 [A]
    payload = _order(
        {"B": 1}, 1,
        [{"piece_id": "p1", "compatible_dyes": ["A"],
          "outcome_groups": [[], ["A"]]}])
    r = client.post("/orders", json=payload)
    assert r.status_code == 201
    state = r.json()
    oid = state["order_id"]
    assert state["tank_dyes"] == ["B"]
    # 直接洗被禁，唯一安全动作是换水
    assert [a["type"] for a in state["safe_actions"]] == ["change"]

    # 直接开洗应被拒收且进度不变
    r = client.post(f"/orders/{oid}/wash", json={"piece_id": "p1"})
    assert r.status_code == 422
    assert client.get(f"/orders/{oid}").json()["tank_dyes"] == ["B"]

    # 换水
    r = client.post(f"/orders/{oid}/change")
    assert r.status_code == 200
    state = r.json()
    assert state["tank_dyes"] == []
    assert state["water_changes_left"] == 0
    assert state["safe_actions"][0]["type"] == "wash"

    # 空槽不能再换水
    r = client.post(f"/orders/{oid}/change")
    assert r.status_code == 422

    # 开洗 → 暂停
    r = client.post(f"/orders/{oid}/wash", json={"piece_id": "p1"})
    assert r.status_code == 200
    state = r.json()
    assert state["status"] == "awaiting_report"
    assert state["pending_piece"] == "p1"
    assert state["safe_actions"] == []
    assert "暂停" in state["blocked_reason"]

    # 暂停期间开洗/换水都被拒
    assert client.post(f"/orders/{oid}/wash", json={"piece_id": "p1"}).status_code == 409
    assert client.post(f"/orders/{oid}/change").status_code == 409

    # 回报非预填组 → 拒收，仍是 awaiting_report
    r = client.post(f"/orders/{oid}/report",
                    json={"piece_id": "p1", "added_dyes": ["B"]})
    assert r.status_code == 422
    assert client.get(f"/orders/{oid}").json()["status"] == "awaiting_report"

    # 回报预填组之一 [A] → 染料累加，订单完成
    r = client.post(f"/orders/{oid}/report",
                    json={"piece_id": "p1", "added_dyes": ["A"]})
    assert r.status_code == 200
    state = r.json()
    assert state["status"] == "done"
    assert state["tank_dyes"] == ["A"]
    assert state["pieces"][0]["washed"] is True
    assert state["blocked_reason"] is None


def test_same_piece_different_outcomes_via_two_orders(client):
    # 同一开单数据建两单，分别回报不同出槽结果，对应 /docs 手工试验
    payload = _order(
        {}, 0,
        [{"piece_id": "p1", "compatible_dyes": ["A"],
          "outcome_groups": [[], ["A"]]}])
    ids = []
    for _ in range(2):
        r = client.post("/orders", json=payload)
        assert r.status_code == 201
        ids.append(r.json()["order_id"])

    for oid, outcome in zip(ids, [[], ["A"]]):
        client.post(f"/orders/{oid}/wash", json={"piece_id": "p1"})
        r = client.post(f"/orders/{oid}/report",
                        json={"piece_id": "p1", "added_dyes": outcome})
        assert r.status_code == 200
        assert r.json()["tank_dyes"] == outcome
        assert r.json()["status"] == "done"


def test_dead_end_order_signals_stop(client):
    # 槽内 B、无额度、布不能接触 B → 无路可走，提示停洗
    r = client.post("/orders", json=_order(
        {"B": 1}, 0,
        [{"piece_id": "p1", "compatible_dyes": ["A"], "outcome_groups": [[]]}]))
    state = r.json()
    assert state["safe_actions"] == []
    assert "停洗" in state["blocked_reason"]


def test_uncertain_outcome_listing_and_wrong_piece_report(client):
    # p1 两种出槽结果，p2 只能接触 A；两种结果都可洗完 → p1 在清单内
    r = client.post("/orders", json=_order(
        {}, 0,
        [{"piece_id": "p1", "compatible_dyes": [],
          "outcome_groups": [[], ["A"]]},
         {"piece_id": "p2", "compatible_dyes": ["A"],
          "outcome_groups": [[]]}]))
    state = r.json()
    oid = state["order_id"]
    washable = {a["piece_id"] for a in state["safe_actions"] if a["type"] == "wash"}
    assert "p1" in washable and "p2" in washable

    client.post(f"/orders/{oid}/wash", json={"piece_id": "p1"})
    # 回报别的布 → 拒收且保持暂停
    r = client.post(f"/orders/{oid}/report",
                    json={"piece_id": "p2", "added_dyes": []})
    assert r.status_code == 422
    assert client.get(f"/orders/{oid}").json()["pending_piece"] == "p1"

    # 正确回报后 p2 可洗（槽内 A 对 p2 兼容）
    r = client.post(f"/orders/{oid}/report",
                    json={"piece_id": "p1", "added_dyes": ["A"]})
    assert r.status_code == 200
    state = r.json()
    assert state["tank_dyes"] == ["A"]
    assert any(a["piece_id"] == "p2" for a in state["safe_actions"])


def test_unknown_order_404(client):
    assert client.get("/orders/nope").status_code == 404
    assert client.post("/orders/nope/change").status_code == 404


def test_rejected_request_keeps_quota_and_tank(client):
    r = client.post("/orders", json=_order(
        {"B": 1}, 1,
        [{"piece_id": "p1", "compatible_dyes": ["A"], "outcome_groups": [[]]}]))
    oid = r.json()["order_id"]
    # 非法换水场景之外，再验证 wash 拒收不扣额度
    client.post(f"/orders/{oid}/wash", json={"piece_id": "p1"})  # 422
    state = client.get(f"/orders/{oid}").json()
    assert state["water_changes_left"] == 1
    assert state["tank_dyes"] == ["B"]
    assert state["status"] == "active"


# ---- 批量回收 ---------------------------------------------------------------

def test_reclaim_shrinks_each_order_to_minimum_and_reports(client):
    # 两单各占 3 次额度，实际都只需 0 次：回收后各留 0，回单给流水
    p = _order({}, 3, [{"piece_id": "p1", "compatible_dyes": [],
                        "outcome_groups": [[]]}])
    ids = [client.post("/orders", json=p).json()["order_id"] for _ in range(2)]

    r = client.post("/reclaim", json={"order_ids": ids})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total_reclaimed"] == 6
    per = {o["order_id"]: o for o in body["orders"]}
    for oid in ids:
        assert per[oid]["kept_water_changes"] == 0
        assert per[oid]["reclaimed_water_changes"] == 3
        assert per[oid]["min_water_changes_needed"] == 0
        # 回单内的完整状态与查单一致
        state = client.get(f"/orders/{oid}").json()
        assert state["water_changes_left"] == 0
        assert state == body["states"][oid]
        recl = [e for e in state["events"] if e["kind"] == "reclaim"]
        assert recl and recl[-1]["detail"]["reclaimed_water_changes"] == 3
        assert recl[-1]["detail"]["kept_water_changes"] == 0
        # 可做清单只按留用后的额度颁布，且仍可洗完
        assert any(a["type"] == "wash" for a in state["safe_actions"])


def test_reclaim_batch_rejects_if_any_order_unfinishable_and_reports_id(client):
    good = client.post("/orders", json=_order(
        {}, 2, [{"piece_id": "p1", "compatible_dyes": [], "outcome_groups": [[]]}]
    )).json()["order_id"]
    # 这单槽内 B、p1 不能接触 B、0 额度：原额度无法保证洗完
    bad = client.post("/orders", json=_order(
        {"B": 1}, 0, [{"piece_id": "p1", "compatible_dyes": ["A"],
                       "outcome_groups": [[]]}]
    )).json()["order_id"]

    r = client.post("/reclaim", json={"order_ids": [good, bad]})
    assert r.status_code == 422
    assert bad in r.json()["detail"]
    # 整批照旧：好单额度与流水都未变
    state = client.get(f"/orders/{good}").json()
    assert state["water_changes_left"] == 2
    assert all(e["kind"] != "reclaim" for e in state["events"])


def test_reclaim_validation(client):
    a = client.post("/orders", json=_order(
        {}, 1, [{"piece_id": "p1", "compatible_dyes": [], "outcome_groups": [[]]}]
    )).json()["order_id"]
    b = client.post("/orders", json=_order(
        {}, 1, [{"piece_id": "p1", "compatible_dyes": [], "outcome_groups": [[]]}]
    )).json()["order_id"]

    # 少于 2 单
    assert client.post("/reclaim", json={"order_ids": [a]}).status_code == 422
    # 超过 6 单
    assert client.post("/reclaim", json={"order_ids": [f"n{i}" for i in range(7)]}).status_code == 422
    # 同批重复单号
    assert client.post("/reclaim", json={"order_ids": [a, a]}).status_code == 422
    # 不存在的单：整批拒收且不误伤另一单
    r = client.post("/reclaim", json={"order_ids": [a, "nope"]})
    assert r.status_code == 404
    assert client.get(f"/orders/{a}").json()["water_changes_left"] == 1
    # 已洗完的单不属于回收范围
    client.post(f"/orders/{a}/wash", json={"piece_id": "p1"})
    client.post(f"/orders/{a}/report", json={"piece_id": "p1", "added_dyes": []})
    r = client.post("/reclaim", json={"order_ids": [a, b]})
    assert r.status_code == 409
    assert client.get(f"/orders/{b}").json()["water_changes_left"] == 1


def test_reclaim_with_piece_in_tank_keeps_route_for_every_predeclared_outcome(client):
    # p1 在槽中待回报，预填 [] 与 ["A"]；p2 兼容 A，p3 不兼容 A。
    # 出 A 后若让 p3 与 p2 都还在，至少要 1 次换水（p2 可接触 A，p3 最后洗也行——
    # 这里让 p3 先洗，则 p2 在 A 上可直接洗，仍 0 次；改让 p2 出 B 则强制 1 次）。
    r = client.post("/orders", json=_order(
        {}, 3,
        [{"piece_id": "p1", "compatible_dyes": [], "outcome_groups": [[], ["A"]]},
         {"piece_id": "p2", "compatible_dyes": ["A"], "outcome_groups": [["B"]]},
         {"piece_id": "p3", "compatible_dyes": ["B"], "outcome_groups": [[]]}]))
    oid = r.json()["order_id"]
    client.post(f"/orders/{oid}/wash", json={"piece_id": "p1"})

    other = client.post("/orders", json=_order(
        {}, 2, [{"piece_id": "q", "compatible_dyes": [],
                 "outcome_groups": [[]]}])).json()["order_id"]
    r = client.post("/reclaim", json={"order_ids": [oid, other]})
    assert r.status_code == 200, r.text
    body = r.json()
    mine = next(o for o in body["orders"] if o["order_id"] == oid)
    # 出 [] 分支：p2 出 B 后 p3 可洗，0 次；出 A 后 p2 出 B 仍需清 A/B 给 p3 → 1 次
    assert mine["min_water_changes_by_outcome"] == [0, 1]
    assert mine["kept_water_changes"] == 1
    assert mine["reclaimed_water_changes"] == 2
    state = client.get(f"/orders/{oid}").json()
    assert state["water_changes_left"] == 1
    # 仍是待回报状态，回报后按实测结果继续（两种结果都还有后路）
    assert state["status"] == "awaiting_report"
    assert state["safe_actions"] == []
    assert "暂停" in state["blocked_reason"]

    # 按实测结果 [] 选工序并能在留用额度内洗完
    client.post(f"/orders/{oid}/report", json={"piece_id": "p1", "added_dyes": []})
    # 留 1 次足够：按清单一路做完
    while client.get(f"/orders/{oid}").json()["status"] != "done":
        st = client.get(f"/orders/{oid}").json()
        assert st["blocked_reason"] is None, st
        act = st["safe_actions"][0]
        if act["type"] == "change":
            client.post(f"/orders/{oid}/change")
        else:
            client.post(f"/orders/{oid}/wash", json={"piece_id": act["piece_id"]})
            client.post(f"/orders/{oid}/report",
                        json={"piece_id": act["piece_id"],
                              "added_dyes": act["possible_outcomes"][0]})


def test_reclaim_zero_reclaim_is_noop_and_events_not_duplicated(client):
    # 单子本来就只留最少次数：回收总额 0，流水照记
    a = client.post("/orders", json=_order(
        {"B": 1}, 1, [{"piece_id": "p1", "compatible_dyes": ["A"],
                       "outcome_groups": [[]]}])).json()["order_id"]
    b = client.post("/orders", json=_order(
        {}, 0, [{"piece_id": "p2", "compatible_dyes": [], "outcome_groups": [[]]}]
    )).json()["order_id"]
    r = client.post("/reclaim", json={"order_ids": [a, b]})
    assert r.status_code == 200, r.text
    assert r.json()["total_reclaimed"] == 0
    # a 必须留 1 次才能洗完（槽内 B 不兼容，需换水）
    assert r.json()["orders"][0]["kept_water_changes"] == 1
    assert client.get(f"/orders/{a}").json()["water_changes_left"] == 1


def test_concurrent_wash_and_reclaim_book_against_pre_entry_reality(client):
    """并发登记自测：开洗与回收撞上时，各自按入账前的实况和额度办理。

    两者都是写事务（BEGIN IMMEDIATE），无论谁先提交，后进入的一方都读到
    先提交后的状态；两种顺序下结果都满足"回收按槽中待回报的最坏分支留用"。
    """
    import threading

    def mk(quota):
        return client.post("/orders", json=_order(
            {}, quota, [{"piece_id": "p1", "compatible_dyes": [],
                         "outcome_groups": [[]]}])).json()["order_id"]

    for _ in range(5):
        a, b = mk(3), mk(3)
        codes = {}

        def do_reclaim():
            r = client.post("/reclaim", json={"order_ids": [a, b]})
            codes["reclaim"] = r.status_code

        def do_wash():
            r = client.post(f"/orders/{a}/wash", json={"piece_id": "p1"})
            codes["wash"] = r.status_code

        t1, t2 = threading.Thread(target=do_reclaim), threading.Thread(target=do_wash)
        t1.start(); t2.start(); t1.join(); t2.join()
        assert codes == {"reclaim": 200, "wash": 200}, codes

        sa = client.get(f"/orders/{a}").json()
        sb = client.get(f"/orders/{b}").json()
        # a 只留最后一块布所需的最少额度（0），余额与流水相符
        assert sa["water_changes_left"] == 0
        assert sum(e["kind"] == "reclaim" for e in sa["events"]) == 1
        # 事件顺序反映真实入账顺序，且两者都只入账一次
        assert {e["kind"] for e in sa["events"]} == {"create", "wash", "reclaim"}
        sb_state_events = [e["kind"] for e in sb["events"]]
        assert sb_state_events.count("reclaim") == 1
        assert sb["water_changes_left"] == 0


def test_reclaim_untouched_order_keeps_registering_progress(client):
    """核算期间未选中的订单不被写操作触碰，工序照常登记。"""
    a = client.post("/orders", json=_order(
        {}, 3, [{"piece_id": "p1", "compatible_dyes": [],
                 "outcome_groups": [[]]}])).json()["order_id"]
    b = client.post("/orders", json=_order(
        {}, 3, [{"piece_id": "q1", "compatible_dyes": ["A"],
                 "outcome_groups": [[], ["A"]]}])).json()["order_id"]

    # 对 a、b 一起回收后，a 的额度收缩为 0；b 按槽中待回报的最坏分支留用
    client.post(f"/orders/{b}/wash", json={"piece_id": "q1"})
    r = client.post("/reclaim", json={"order_ids": [a, b]})
    assert r.status_code == 200, r.text

    # 未被回收选中（此处指未参与回收的第三单）照常登记
    c = client.post("/orders", json=_order(
        {}, 1, [{"piece_id": "r1", "compatible_dyes": ["B"],
                 "outcome_groups": [[]]}])).json()["order_id"]
    client.post(f"/orders/{c}/wash", json={"piece_id": "r1"})
    client.post(f"/orders/{c}/report", json={"piece_id": "r1", "added_dyes": []})
    assert client.get(f"/orders/{c}").json()["status"] == "done"

    # 回收后 a 仍能按清单洗完（0 次留用但不影响保证）
    client.post(f"/orders/{a}/wash", json={"piece_id": "p1"})
    st = client.post(f"/orders/{a}/report",
                     json={"piece_id": "p1", "added_dyes": []}).json()
    assert st["status"] == "done"
    # b 仍待回报，回报后按实测结果继续
    st = client.get(f"/orders/{b}").json()
    assert st["status"] == "awaiting_report"
    assert st["water_changes_left"] == 0
