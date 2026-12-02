"""FastAPI 续洗服务。

接口
----
POST /orders                 开单（记录槽内染料与换水额度，全单 <=8 块布、<=3 种染料）
GET  /orders/{order_id}      查看进度与当下可做动作清单
POST /orders/{order_id}/wash      开洗某块布（必须在清单内；入槽后暂停）
POST /orders/{order_id}/report    回报出槽结果（须匹配预填某组，新增染料累加进槽）
POST /orders/{order_id}/change    换水（有残留、有额度且在清单内）
POST /reclaim                一批回收换水次数（2～6 个不同未洗完单号）
GET  /healthz                健康检查

所有会改进度的请求先在事务内按"当前清单"校验，任一条件不满足则抛 4xx 并回滚，
拒收的请求保留原进度。布入槽（awaiting_report）期间开洗/换水一律暂停。
回收只把每单余额收缩到"保证洗完的最少次数"，多出的次数一次性腾出；
与开洗/换水/回报并发时，各写接口各自在 BEGIN IMMEDIATE 事务中按入账前
的实况与额度办理。
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any, Dict, List

from fastapi import FastAPI, HTTPException

from . import db
from .planner import Planner, add_groups, normalize_tank
from .schemas import OrderIn, ReclaimIn, ReclaimOut, ReportIn, WashIn


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="旧染布续洗服务",
    description="逐块漂洗，有限换水额度；清单只列无论出槽结果如何都能在额度内洗完的动作。",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/healthz")
def healthz() -> Dict[str, str]:
    return {"status": "ok"}


# ---- 状态组装 ---------------------------------------------------------------

def _build_state(conn, order_id: str) -> Dict[str, Any]:
    row = db.get_order_row(conn, order_id)
    if row is None:
        raise HTTPException(status_code=404, detail="订单不存在")
    piece_rows = db.get_pieces(conn, order_id)

    planner = Planner({r["piece_id"]: db.row_to_spec(r) for r in piece_rows})
    tank = db.row_to_tank(row)
    quota = row["quota_left"]
    remaining = frozenset(r["piece_id"] for r in piece_rows if not r["washed"])

    pieces_view: List[Dict[str, Any]] = []
    for r in piece_rows:
        spec = db.row_to_spec(r)
        pieces_view.append({
            "piece_id": spec.piece_id,
            "compatible_dyes": sorted(spec.compatible),
            "outcome_groups": [list(g) for g in spec.groups],
            "washed": bool(r["washed"]),
        })

    blocked_reason: str | None = None
    safe_actions: List[Dict[str, Any]] = []
    if row["status"] == "awaiting_report":
        blocked_reason = (
            f"布 {row['pending_piece']} 已入槽，暂停开洗和换水，"
            "请先调用 /report 回报该布的出槽结果"
        )
    elif remaining:
        safe_actions = list(planner.safe_actions(tank, quota, remaining))
        if not safe_actions:
            blocked_reason = "未洗完且无路可走：停洗（当前没有任何能保证在额度内洗完的动作）"
    # remaining 为空即 done，清单为空属正常

    events = [
        {"at": e["at"], "kind": e["kind"], "detail": json.loads(e["detail"])}
        for e in db.get_events(conn, order_id)
    ]

    return {
        "order_id": order_id,
        "status": row["status"],
        "tank_dyes": list(tank),
        "water_changes_left": quota,
        "pending_piece": row["pending_piece"],
        "pieces": pieces_view,
        "remaining_piece_ids": sorted(remaining),
        "safe_actions": safe_actions,
        "blocked_reason": blocked_reason,
        "events": events,
    }


# ---- 开单 -------------------------------------------------------------------

@app.post("/orders", status_code=201)
def create_order(payload: OrderIn) -> Dict[str, Any]:
    tank = normalize_tank(payload.initial_tank)
    specs = payload.to_specs()
    with db.transaction(immediate=True) as conn:
        order_id = db.create_order(conn, tank, payload.water_changes, specs)
        return _build_state(conn, order_id)


# ---- 查询 -------------------------------------------------------------------

@app.get("/orders/{order_id}")
def get_order(order_id: str) -> Dict[str, Any]:
    with db.transaction() as conn:
        return _build_state(conn, order_id)


# ---- 开洗 -------------------------------------------------------------------

@app.post("/orders/{order_id}/wash")
def wash(order_id: str, payload: WashIn) -> Dict[str, Any]:
    with db.transaction(immediate=True) as conn:
        row = db.get_order_row(conn, order_id)
        if row is None:
            raise HTTPException(404, "订单不存在")
        if row["status"] == "awaiting_report":
            raise HTTPException(
                409, f"布 {row['pending_piece']} 在槽中，暂停开洗，请先回报出槽结果")
        if row["status"] == "done":
            raise HTTPException(409, "订单已洗完，无需再洗")

        piece_rows = db.get_pieces(conn, order_id)
        piece_map = {r["piece_id"]: r for r in piece_rows}
        target = piece_map.get(payload.piece_id)
        if target is None:
            raise HTTPException(404, f"订单内没有布 {payload.piece_id}")
        if target["washed"]:
            raise HTTPException(409, f"布 {payload.piece_id} 已经洗过")

        planner = Planner({r["piece_id"]: db.row_to_spec(r) for r in piece_rows})
        tank = db.row_to_tank(row)
        remaining = frozenset(r["piece_id"] for r in piece_rows if not r["washed"])
        safe = planner.safe_actions(tank, row["quota_left"], remaining)
        if not any(a["type"] == "wash" and a["piece_id"] == payload.piece_id
                   for a in safe):
            # 区分两种拒收原因，便于排障；进度不变
            spec = db.row_to_spec(target)
            if any(dye not in spec.compatible for dye in tank):
                raise HTTPException(
                    422,
                    f"不能洗 {payload.piece_id}：槽内存在它不能接触的染料 "
                    f"{sorted({d for d in tank if d not in spec.compatible})}；"
                    "且该动作不在当前可做清单内，进度未改动")
            raise HTTPException(
                422,
                f"洗 {payload.piece_id} 不在当前可做清单内：存在某种出槽结果会导致"
                "无法在剩余换水额度内洗完，进度未改动")

        conn.execute(
            "UPDATE orders SET status = 'awaiting_report', pending_piece = ?, "
            "updated_at = ? WHERE order_id = ?",
            (payload.piece_id, db._now(), order_id),
        )
        db.log_event(conn, order_id, "wash", {"piece_id": payload.piece_id,
                                              "tank_before": list(tank)})
        return _build_state(conn, order_id)


# ---- 回报 -------------------------------------------------------------------

@app.post("/orders/{order_id}/report")
def report(order_id: str, payload: ReportIn) -> Dict[str, Any]:
    with db.transaction(immediate=True) as conn:
        row = db.get_order_row(conn, order_id)
        if row is None:
            raise HTTPException(404, "订单不存在")
        if row["status"] != "awaiting_report":
            raise HTTPException(409, "当前没有入槽待回报的布，回报被拒收（进度未改动）")
        if payload.piece_id != row["pending_piece"]:
            raise HTTPException(
                422,
                f"当前在槽的是布 {row['pending_piece']}，不能替布 "
                f"{payload.piece_id} 回报；进度未改动")

        piece_rows = db.get_pieces(conn, order_id)
        target = next((r for r in piece_rows if r["piece_id"] == payload.piece_id), None)
        spec = db.row_to_spec(target)
        observed = normalize_tank(payload.added_dyes)

        if observed not in spec.groups:
            raise HTTPException(
                422,
                f"回报 {list(observed)} 与布 {payload.piece_id} 预填的任何一组都不相同"
                f"（预填：{[list(g) for g in spec.groups]}），拒收且进度未改动")

        tank = db.row_to_tank(row)
        new_tank = add_groups(tank, observed)
        db.update_tank(conn, order_id, new_tank)
        conn.execute(
            "UPDATE pieces SET washed = 1 WHERE order_id = ? AND piece_id = ?",
            (order_id, payload.piece_id),
        )
        remaining = [r for r in piece_rows
                     if not r["washed"] and r["piece_id"] != payload.piece_id]
        new_status = "done" if not remaining else "active"
        conn.execute(
            "UPDATE orders SET status = ?, pending_piece = NULL, updated_at = ? "
            "WHERE order_id = ?",
            (new_status, db._now(), order_id),
        )
        db.log_event(conn, order_id, "report", {
            "piece_id": payload.piece_id,
            "added_dyes": list(observed),
            "tank_after": list(new_tank),
        })
        return _build_state(conn, order_id)


# ---- 换水 -------------------------------------------------------------------

@app.post("/orders/{order_id}/change")
def change_water(order_id: str) -> Dict[str, Any]:
    with db.transaction(immediate=True) as conn:
        row = db.get_order_row(conn, order_id)
        if row is None:
            raise HTTPException(404, "订单不存在")
        if row["status"] == "awaiting_report":
            raise HTTPException(
                409, f"布 {row['pending_piece']} 在槽中，暂停换水，请先回报出槽结果")
        if row["status"] == "done":
            raise HTTPException(409, "订单已洗完，无需换水")

        tank = db.row_to_tank(row)
        if not tank:
            raise HTTPException(422, "槽内没有残留染料，不能换水（进度未改动）")
        if row["quota_left"] <= 0:
            raise HTTPException(422, "换水额度已用完（进度未改动）")

        piece_rows = db.get_pieces(conn, order_id)
        planner = Planner({r["piece_id"]: db.row_to_spec(r) for r in piece_rows})
        remaining = frozenset(r["piece_id"] for r in piece_rows if not r["washed"])
        safe = planner.safe_actions(tank, row["quota_left"], remaining)
        if not any(a["type"] == "change" for a in safe):
            raise HTTPException(
                422, "换水不在当前可做清单内：换水后仍无法保证在额度内洗完，"
                     "已拒收且进度未改动")

        db.update_tank(conn, order_id, ())
        conn.execute(
            "UPDATE orders SET quota_left = quota_left - 1, updated_at = ? "
            "WHERE order_id = ?",
            (db._now(), order_id),
        )
        db.log_event(conn, order_id, "change", {
            "cleared_dyes": list(tank),
            "quota_left": row["quota_left"] - 1,
        })
        return _build_state(conn, order_id)


# ---- 批量回收额度 -------------------------------------------------------------

@app.post("/reclaim", response_model=ReclaimOut)
def reclaim_water_changes(payload: ReclaimIn) -> ReclaimOut:
    """一次回收 2～6 个不同未洗完单号多占的换水次数。

    对每单：按入账前（本事务开始时）的实况与额度计算"保证洗完的最少次数"，
    留用该次数、其余一次性回收；各单余额与 reclaimed 流水在同一事务内入账。
    有布在槽待回报时，按该布每种预填结果各自的最少额度取最大值留用，
    回报后再按实测结果由实时清单选工序。
    只要有一单用原剩余额度都无法保证洗完，整批拒收并报出单号；
    整批内含不存在或已洗完的单号同样报出该单号并整批照旧。
    未选中的订单不被任何写操作触碰，其工序照常登记。
    """
    with db.transaction(immediate=True) as conn:
        plans: List[Dict[str, Any]] = []
        failures: List[str] = []

        # 第一遍：只读核算；任何一单存在问题都先记下，全部核算完再整批拒收
        problems: List[tuple[str, int, str]] = []
        for oid in payload.order_ids:
            row = db.get_order_row(conn, oid)
            if row is None:
                problems.append((oid, 404, f"订单 {oid} 不存在"))
                continue
            if row["status"] == "done":
                problems.append((oid, 409, f"订单 {oid} 已洗完，不属于未洗完单号"))
                continue

            piece_rows = db.get_pieces(conn, oid)
            planner = Planner({r["piece_id"]: db.row_to_spec(r) for r in piece_rows})
            tank = db.row_to_tank(row)
            remaining = frozenset(r["piece_id"] for r in piece_rows if not r["washed"])
            pending = None
            branch_need: List[int | None] = []
            if row["status"] == "awaiting_report":
                pending = db.row_to_spec(
                    next(r for r in piece_rows if r["piece_id"] == row["pending_piece"]))
                branch_need = planner.min_quota_for_pending(tank, pending, remaining)

            keep = planner.quota_for_balance(
                tank, row["quota_left"], remaining, pending=pending)
            if keep is None:
                failures.append(oid)
                continue

            plans.append({
                "order_id": oid,
                "quota_before": row["quota_left"],
                "keep": keep,
                "reclaim": row["quota_left"] - keep,
                "by_outcome": branch_need,
            })

        if problems:
            oid, status, msg = problems[0]
            listed = "、".join(o for o, _, _ in problems)
            raise HTTPException(
                status,
                f"{msg}；整批回收拒收（涉及：{listed}），所有单进度与额度未改动")
        if failures:
            raise HTTPException(
                422,
                "以下订单用原剩余额度也无法保证洗完，整批回收拒收，"
                f"所有单进度与额度未改动：{'、'.join(failures)}")

        # 第二遍：同一事务内逐单入账余额与流水
        for plan in plans:
            oid = plan["order_id"]
            conn.execute(
                "UPDATE orders SET quota_left = ?, updated_at = ? WHERE order_id = ?",
                (plan["keep"], db._now(), oid),
            )
            db.log_event(conn, oid, "reclaim", {
                "quota_before": plan["quota_before"],
                "kept_water_changes": plan["keep"],
                "reclaimed_water_changes": plan["reclaim"],
                "min_water_changes_needed": plan["keep"],
                "min_water_changes_by_outcome": plan["by_outcome"],
            })

        total = sum(p["reclaim"] for p in plans)
        states = {p["order_id"]: _build_state(conn, p["order_id"]) for p in plans}
        return ReclaimOut(
            orders=[
                {
                    "order_id": p["order_id"],
                    "kept_water_changes": p["keep"],
                    "reclaimed_water_changes": p["reclaim"],
                    "min_water_changes_needed": p["keep"],
                    "min_water_changes_by_outcome": p["by_outcome"],
                }
                for p in plans
            ],
            total_reclaimed=total,
            states=states,
        )
