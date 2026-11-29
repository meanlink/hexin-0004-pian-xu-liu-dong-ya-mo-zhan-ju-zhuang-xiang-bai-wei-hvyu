"""接箱抽检：按箱次开抽检、定名额与拆检顺序、登记实查结论并核算名额。

业务约定（对应需求原文）：

* 接箱页面按箱开抽检：一个「箱次」对应一只讲具箱的一次到箱。开箱次时确定名额，
  并把当时箱内每件复制件的「装箱余量」（四道切面余量的最小值）做快照。
* 用**其它箱次**当时的（装箱余量, 实查结论）估计擦伤风险，风险高的先派；
  若样本里缺擦伤件或缺完好件，无从估计，改按装箱余量升序先派余量最小的。
* 开箱次时按风险排出这趟要拆的件（取风险最高的「名额」件），并把它们记为待领。
* 领检与报伤在同一次提交里完成；同一件在一个箱次内只派一次、只占一份名额，
  名额满后停止派检。
* 临时查到未派件的擦伤照记；若还有空额就扣一份名额，名额已满则只记录不再占额。
  已领（已占名额）的件照常复查，只更新结论，不重复扣名额。
* 实查记录绑定箱次而非当前箱位：教具拆下又装回、甚至换箱重装后，迟到的实查
  记录仍然归原箱次（只要针对原箱次提交即可，箱位变化不影响归位）。
* 所有写请求用调用方提供的 request_id 幂等，断网重试不会重复扣名额。
"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from castfit.geometry import DIMENSIONS
from castfit.stores import all_casts, all_slots, find
from infra.auth import access
from infra.db import tx

router = APIRouter(prefix="/receiving")

# 估计风险时余量差的平滑尺度（毫米），余量读数精确到 0.1 mm。
KERNEL_MM = 0.5


class RoundInput(BaseModel):
    chest: str = Field(min_length=2, max_length=50)
    site: str = Field(min_length=2, max_length=100)
    quota: int = Field(ge=1, le=99)
    request_id: str | None = Field(default=None, max_length=64)


class InspectInput(BaseModel):
    cast_code: str = Field(min_length=2, max_length=30)
    outcome: Literal["intact", "scuffed"]
    request_id: str | None = Field(default=None, max_length=64)


def clearance_of(cast, slot):
    """装箱余量：四道切面余量里最窄的一处。"""
    return round(min(slot[name] - cast[name] for name in DIMENSIONS), 3)


def risk_model(rows):
    """用其它箱次的（余量, 结论）做擦伤风险模型；缺任一类样本则返回 None。"""
    scuffed = [clearance for clearance, outcome in rows if outcome == "scuffed"]
    intact = [clearance for clearance, outcome in rows if outcome == "intact"]
    if not scuffed or not intact:
        return None
    return scuffed, intact


def scuff_risk(clearance, model):
    """按余量做核加权：邻近擦伤件越多、越近，估计风险越高。"""
    scuffed, intact = model

    def weight(reference):
        return 1.0 / (abs(clearance - reference) + KERNEL_MM)

    hit = sum(weight(reference) for reference in scuffed)
    total = hit + sum(weight(reference) for reference in intact)
    return hit / total


def rank_candidates(candidates, history):
    """返回按派检顺序排列的 [(候选, 风险或 None)], 以及是否有风险样本。"""
    model = risk_model(history)
    if model is None:
        # 缺擦伤件或缺完好样本：无从估计，先派余量最小的。
        ordered = sorted(candidates, key=lambda row: (row["clearance_mm"], row["cast_code"]))
        return [(row, None) for row in ordered], False
    scored = [(row, scuff_risk(row["clearance_mm"], model)) for row in candidates]
    scored.sort(key=lambda pair: (-pair[1], pair[0]["clearance_mm"], pair[0]["cast_code"]))
    return [(row, round(risk, 4)) for row, risk in scored], True


def _packed_slots(db):
    return [slot for slot in all_slots(db) if slot["occupied_by"]]


def _released_seals(db):
    """已拆箱但还没重新装填的件：回到 `previous_slot` 所示箱位。"""
    return db.all("""SELECT s.cast_code, s.previous_slot, f.chest
                     FROM fill_seals s INNER JOIN foam_slots f ON f.code=s.previous_slot
                     WHERE s.state='released' AND s.previous_slot IS NOT NULL""")


def _cast_index(db):
    return {cast["code"]: cast for cast in all_casts(db)}


def chest_members(db, chest):
    """某只箱当前装载的复制件及装箱余量。

    先取仍在箱内的装填（`fill_seals.slot_code`），再把刚从该箱拆下、尚未重新装填
    的件（`state='released'` 且 `previous_slot` 在该箱）补上——接箱抽检往往在拆箱
    之后才做，这时箱位已经空了，但箱次成员应保持不变。
    """
    casts = _cast_index(db)
    rows, seen = [], set()
    for slot in _packed_slots(db):
        if slot["chest"] != chest:
            continue
        cast = casts.get(slot["occupied_by"])
        if not cast or cast["code"] in seen:
            continue
        seen.add(cast["code"])
        rows.append({"cast_code": cast["code"], "slot_code": slot["code"],
                     "clearance_mm": clearance_of(cast, slot)})
    for seal in _released_seals(db):
        if seal["chest"] != chest or seal["cast_code"] in seen:
            continue
        cast = casts.get(seal["cast_code"])
        slot = find(db, "foam_slots", seal["previous_slot"])
        if not cast or not slot:
            continue
        seen.add(seal["cast_code"])
        rows.append({"cast_code": cast["code"], "slot_code": slot["code"],
                     "clearance_mm": clearance_of(cast, slot)})
    rows.sort(key=lambda row: row["cast_code"])
    return rows


def chest_of(db, cast_code):
    for slot in _packed_slots(db):
        if slot["occupied_by"] == cast_code:
            return slot["chest"]
    for seal in _released_seals(db):
        if seal["cast_code"] == cast_code:
            return seal["chest"]
    return None


def history_rows(db, exclude_round):
    """其它箱次已经落定的实查结论，用来估擦伤风险。"""
    rows = db.all("""SELECT clearance_mm, outcome FROM receive_items
                     WHERE outcome IS NOT NULL AND round_code<>%s""", (exclude_round,))
    return [(row["clearance_mm"], row["outcome"]) for row in rows]


def _used(db, round_code):
    return int(db.one("""SELECT COUNT(*) AS n FROM receive_items
                         WHERE round_code=%s AND counted=TRUE""", (round_code,))["n"])


def _next_rank(db, round_code):
    row = db.one("""SELECT COALESCE(MAX(risk_rank), 0) AS n FROM receive_items
                    WHERE round_code=%s""", (round_code,))
    return int(row["n"]) + 1


def detail(db, code):
    round_row = find(db, "receive_rounds", code)
    if not round_row:
        raise HTTPException(404, f"箱次 {code} 无记录")
    items = db.all("""SELECT i.*, c.title FROM receive_items i
                      INNER JOIN teaching_casts c ON c.code=i.cast_code
                      WHERE i.round_code=%s ORDER BY i.risk_rank, i.cast_code""", (code,))
    for item in items:
        item["claimed"] = bool(item["claimed"])
        item["counted"] = bool(item["counted"])
    used = sum(1 for item in items if item["counted"])
    remaining = max(0, int(round_row["quota"]) - used)
    # 这趟要拆的件：按派检顺序排在前面、还没领检（未登记结论）的件，够名额为止。
    pending = [item for item in items if not item["counted"] and item["outcome"] is None]
    planned = pending[:remaining]
    members = [row["cast_code"] for row in chest_members(db, round_row["chest"])]
    recorded = {item["cast_code"] for item in items}
    return {**round_row, "quota": int(round_row["quota"]),
            "items": items, "used": used, "remaining": remaining,
            "full": remaining == 0,
            "planned": [item["cast_code"] for item in planned],
            "next": planned[0]["cast_code"] if planned else None,
            # 这箱当前装载、可临时补记的未派检件（含刚拆下未重装的件）。
            "candidates": [code for code in members if code not in recorded],
            "basis": "risk" if any(item["risk"] is not None for item in items)
                     else "clearance"}


def _next_round_code(db):
    row = db.one("SELECT COUNT(*) AS n FROM receive_rounds")
    number = int(row["n"]) + 1
    while db.one("SELECT code FROM receive_rounds WHERE code=%s", (f"RC-{number:04d}",)):
        number += 1
    return f"RC-{number:04d}"


def _same_request(db, round_code, request_id):
    if not request_id:
        return False
    return bool(db.one("""SELECT cast_code FROM receive_items
                          WHERE round_code=%s AND request_id=%s""",
                       (round_code, request_id)))


def _insert(db, code, candidate, rank, risk, *, claimed, counted, origin,
            outcome, request_id):
    db.execute("""INSERT INTO receive_items(round_code,cast_code,slot_code,clearance_mm,
                  risk,risk_rank,claimed,counted,origin,outcome,request_id)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
               (code, candidate["cast_code"], candidate["slot_code"],
                candidate["clearance_mm"], risk, rank, claimed, counted,
                origin, outcome, request_id))


def _apply_inspection(db, round_row, body):
    """把一条实查记录落到指定箱次，返回该箱次详情。"""
    code = round_row["code"]
    # 串行化同一箱次的名额核算。
    round_row = find(db, "receive_rounds", code, lock=True)
    if _same_request(db, code, body.request_id):
        # 断网重试：这一次提交已经落账，原样返回，不再扣名额。
        return detail(db, code)

    item = db.one("""SELECT * FROM receive_items
                     WHERE round_code=%s AND cast_code=%s FOR UPDATE""",
                  (code, body.cast_code))
    if item:
        # 记录绑定箱次，不绑当前箱位：教具拆完又装、迟到的记录仍归本箱次。
        if item["counted"] or item["outcome"] is not None:
            # 已领件照查；名额已满时补记的擦伤也只更新结论，不重复占名额。
            db.execute("""UPDATE receive_items
                          SET outcome=%s, request_id=COALESCE(request_id,%s),
                              updated_at=CURRENT_TIMESTAMP
                          WHERE round_code=%s AND cast_code=%s""",
                       (body.outcome, body.request_id, code, body.cast_code))
            return detail(db, code)
        # 待领件：本次提交即领检（或报伤），占一份名额。
        if _used(db, code) < round_row["quota"]:
            db.execute("""UPDATE receive_items
                          SET claimed=TRUE, counted=TRUE, outcome=%s,
                              request_id=COALESCE(request_id,%s),
                              updated_at=CURRENT_TIMESTAMP
                          WHERE round_code=%s AND cast_code=%s""",
                       (body.outcome, body.request_id, code, body.cast_code))
        elif body.outcome == "scuffed":
            # 名额已满：擦伤照记，但不再占名额。
            db.execute("""UPDATE receive_items
                          SET outcome=%s, request_id=COALESCE(request_id,%s),
                              updated_at=CURRENT_TIMESTAMP
                          WHERE round_code=%s AND cast_code=%s""",
                       (body.outcome, body.request_id, code, body.cast_code))
        else:
            raise HTTPException(409, "抽检名额已满，停止派检")
        return detail(db, code)

    if round_row["state"] != "open":
        raise HTTPException(409, "箱次已结束，只能补记已派检件的实查结论")
    if chest_of(db, body.cast_code) != round_row["chest"]:
        raise HTTPException(409, "该复制件不在本箱次")

    candidate = next((row for row in chest_members(db, round_row["chest"])
                      if row["cast_code"] == body.cast_code), None)
    if candidate is None:
        raise HTTPException(409, "该复制件不在本箱次")

    rank = _next_rank(db, code)
    model = risk_model(history_rows(db, code))
    risk = round(scuff_risk(candidate["clearance_mm"], model), 4) if model else None
    if _used(db, code) < round_row["quota"]:
        # 临时查到未领件：有空额就扣一份名额。
        _insert(db, code, candidate, rank, risk, claimed=True, counted=True, origin="incidental",
                outcome=body.outcome, request_id=body.request_id)
    elif body.outcome == "scuffed":
        # 名额已满：擦伤照记，但不再占名额。
        _insert(db, code, candidate, rank, risk, claimed=False, counted=False, origin="incidental",
                outcome=body.outcome, request_id=body.request_id)
    else:
        raise HTTPException(409, "抽检名额已满，停止派检")
    return detail(db, code)


@router.get("")
def rounds(user=Depends(access())):
    with tx() as db:
        codes = [row["code"] for row in
                 db.all("SELECT code FROM receive_rounds ORDER BY created_at DESC, code DESC")]
        return [detail(db, code) for code in codes]


@router.get("/{code}")
def read_round(code: str, user=Depends(access())):
    with tx() as db:
        return detail(db, code)


@router.post("", status_code=201)
def open_round(body: RoundInput, user=Depends(access("operator", "admin"))):
    with tx() as db:
        if body.request_id:
            prior = db.one("SELECT code FROM receive_rounds WHERE request_id=%s",
                           (body.request_id,))
            if prior:
                # 断网重试：箱次已经开过，原样返回。
                return detail(db, prior["code"])
        code = _next_round_code(db)
        db.execute("""INSERT INTO receive_rounds(code,chest,site,quota,state,request_id)
                      VALUES (%s,%s,%s,%s,'open',%s)""",
                   (code, body.chest, body.site, body.quota, body.request_id))
        ordered, _ = rank_candidates(chest_members(db, body.chest),
                                     history_rows(db, code))
        # 定这趟要拆的件：风险最高的「名额」件，记入派检顺序，待领。
        for rank, (candidate, risk) in enumerate(ordered[:body.quota], start=1):
            _insert(db, code, candidate, rank, risk, claimed=False, counted=False, origin="planned",
                    outcome=None, request_id=None)
        return detail(db, code)


@router.post("/{code}/inspect")
def inspect(code: str, body: InspectInput, user=Depends(access("operator", "admin"))):
    with tx() as db:
        round_row = find(db, "receive_rounds", code, lock=True)
        if not round_row:
            raise HTTPException(404, f"箱次 {code} 无记录")
        return _apply_inspection(db, round_row, body)


@router.post("/record")
def record(body: InspectInput, user=Depends(access("operator", "admin"))):
    """按件补记：优先归它在这只箱次里已派检的件，否则记入当前在箱的开放箱次，
    再退回它原属的箱次，让拆完又装的迟到记录仍落回原箱次。"""
    with tx() as db:
        if body.request_id:
            prior = db.one("SELECT round_code FROM receive_items WHERE request_id=%s",
                           (body.request_id,))
            if prior:
                return detail(db, prior["round_code"])

        chest = chest_of(db, body.cast_code)
        if chest is not None:
            live = db.one("""SELECT * FROM receive_rounds
                             WHERE chest=%s AND state='open'
                             ORDER BY created_at DESC, code DESC""", (chest,))
            if live:
                planned = db.one("""SELECT * FROM receive_items
                                    WHERE round_code=%s AND cast_code=%s""",
                                 (live["code"], body.cast_code))
                # 在开放箱次里已经派检（待领或已领）的件，直接归这一箱次。
                if planned:
                    return _apply_inspection(db, live, body)
        # 教具拆完又装：迟到的实查记录仍归它原属的箱次。
        original = db.one("""SELECT r.* FROM receive_rounds r
                             INNER JOIN receive_items i ON i.round_code=r.code
                             WHERE i.cast_code=%s ORDER BY r.created_at, r.code LIMIT 1""",
                          (body.cast_code,))
        if original:
            return _apply_inspection(db, original, body)
        # 当前箱次没有派检记录：临时发现，归当前开放箱次。
        if chest is not None:
            live = db.one("""SELECT * FROM receive_rounds
                             WHERE chest=%s AND state='open'
                             ORDER BY created_at DESC, code DESC""", (chest,))
            if live:
                return _apply_inspection(db, live, body)
        raise HTTPException(404, "该复制件没有对应箱次")


@router.post("/{code}/close")
def close(code: str, user=Depends(access("admin"))):
    with tx() as db:
        round_row = find(db, "receive_rounds", code, lock=True)
        if not round_row:
            raise HTTPException(404, f"箱次 {code} 无记录")
        if round_row["state"] != "open":
            raise HTTPException(409, "箱次已经结束")
        db.execute("""UPDATE receive_rounds SET state='closed', updated_at=CURRENT_TIMESTAMP
                      WHERE code=%s""", (code,))
        return detail(db, code)
