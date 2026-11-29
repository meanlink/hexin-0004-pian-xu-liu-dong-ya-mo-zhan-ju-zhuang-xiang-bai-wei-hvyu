from conftest import inspect as call_inspect
from conftest import open_round, record

from castfit.receiving import clearance_of, risk_model, scuff_risk


def make_round(module, quota=2, chest="讲具箱 A", site="东城职校 14:30"):
    return open_round(module, chest=chest, site=site, quota=quota)


def test_open_round_lists_packed_casts_and_plans_by_clearance(receiving, db_session):
    receiving._test_session = db_session
    # 没有历史结论：缺擦伤/完好样本，按余量最小先派。
    result = make_round(receiving, quota=2)
    assert result["state"] == "open"
    assert result["basis"] == "clearance"
    assert result["quota"] == 2
    planned = result["planned"]
    assert planned == ["E-14", "E-21"]  # 两件都排入，仅限名额
    assert result["next"] == planned[0]
    assert result["used"] == 0 and result["remaining"] == 2


def test_opening_only_plans_quota_number_of_items(receiving, db_session):
    receiving._test_session = db_session
    result = make_round(receiving, quota=1)
    assert result["planned"] == ["E-14"]
    assert len(result["items"]) == 1


def test_submitting_claim_counts_one_quota_and_is_idempotent(receiving, db_session):
    receiving._test_session = db_session
    result = make_round(receiving, quota=2)
    planned = result["planned"]

    first = call_inspect(receiving, result["code"], planned[0], "scuffed", request_id="req-1")
    assert first["used"] == 1
    assert first["remaining"] == 1
    assert first["next"] == planned[1]

    # 断网重试：同一 request_id 不再扣名额，也不重复派件。
    retry = call_inspect(receiving, result["code"], planned[0], "scuffed", request_id="req-1")
    assert retry["used"] == 1
    assert retry["remaining"] == 1

    # 同一件再派一次也不会占第二份名额。
    again = call_inspect(receiving, result["code"], planned[0], "intact")
    assert again["used"] == 1


def test_quota_full_stops_dispatch(receiving, db_session):
    receiving._test_session = db_session
    result = make_round(receiving, quota=1)
    first = result["planned"][0]
    # 同箱还有一件没排进这一趟（名额只有 1）。
    spare = next(row["cast_code"] for row in receiving.chest_members(db_session, "讲具箱 A")
                 if row["cast_code"] != first)

    done = call_inspect(receiving, result["code"], first, "intact")
    assert done["full"] is True and done["remaining"] == 0
    assert done["planned"] == []

    # 名额满后再派完好件会被拒绝。
    import pytest
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as excinfo:
        call_inspect(receiving, result["code"], spare, "intact")
    assert excinfo.value.status_code == 409

    # 但同一件擦伤仍应照记，不占名额。
    late = call_inspect(receiving, result["code"], spare, "scuffed", request_id="late")
    assert late["used"] == 1
    row = next(item for item in late["items"] if item["cast_code"] == spare)
    assert row["outcome"] == "scuffed" and row["counted"] is False


def test_incidental_scuff_uses_spare_quota(receiving, db_session):
    receiving._test_session = db_session
    result = make_round(receiving, quota=2)
    planned = result["planned"]

    # 先领一件，还空一份名额。
    call_inspect(receiving, result["code"], planned[0], "intact", request_id="a")
    # 临时查到一件未派件的擦伤：有空额就扣一份。
    incidental = call_inspect(receiving, result["code"], planned[1], "scuffed",
                              request_id="b")
    assert incidental["used"] == 2
    assert incidental["full"] is True
    scuffed = [item for item in incidental["items"] if item["cast_code"] == planned[1]]
    assert scuffed and scuffed[0]["outcome"] == "scuffed"
    assert scuffed[0]["counted"] is True


def test_incidental_scuff_recorded_even_when_full(receiving, db_session):
    receiving._test_session = db_session
    result = make_round(receiving, quota=2)
    first, second = result["planned"][0], result["planned"][1]
    call_inspect(receiving, result["code"], first, "intact", request_id="x")
    call_inspect(receiving, result["code"], second, "intact", request_id="y")
    assert call_inspect(receiving, result["code"], second, "intact")["full"]

    # 名额已满：临时发现的擦伤仍要记下，但不占名额。
    late = call_inspect(receiving, result["code"], first, "scuffed", request_id="z")
    assert late["used"] == 2
    scuffed = [item for item in late["items"] if item["cast_code"] == first]
    assert scuffed[0]["outcome"] == "scuffed"
    assert scuffed[0]["counted"] is True  # 本来就是已领件，照查只更新结论


def test_open_round_after_unpack_still_knows_chest_members(receiving, db_session):
    # 接箱时箱位往往已经拆空：E-14/E-21 的装填签是 released，只留 previous_slot。
    db_session.execute("UPDATE fill_seals SET previous_slot=slot_code, slot_code=NULL, "
                       "state='released' WHERE cast_code IN ('E-14','E-21')")
    result = make_round(receiving, quota=2)
    members = {row["cast_code"] for row in receiving.chest_members(db_session, "讲具箱 A")}
    assert {"E-14", "E-21"} <= members
    assert set(result["planned"]) <= members
    assert result["planned"]  # 拆空的箱次也有件可派


def test_history_from_other_rounds_drives_risk_ranking(receiving, db_session):
    receiving._test_session = db_session
    # 先用别的箱次留下结论：小余量易擦、大余量完好。
    from castfit.receiving import _insert

    _insert(db_session, "SEED-1", {"cast_code": "E-12", "slot_code": "L-A2",
                                   "clearance_mm": 1.0}, 1, None,
            claimed=True, counted=True, origin="incidental", outcome="scuffed", request_id=None)
    _insert(db_session, "SEED-2", {"cast_code": "E-13", "slot_code": "L-A3",
                                   "clearance_mm": 9.0}, 2, None,
            claimed=True, counted=True, origin="incidental", outcome="intact", request_id=None)
    db_session.execute("INSERT INTO receive_rounds(code,chest,site,quota,state) "
                       "VALUES ('SEED-1','x','y',1,'closed')")
    db_session.execute("INSERT INTO receive_rounds(code,chest,site,quota,state) "
                       "VALUES ('SEED-2','x','y',1,'closed')")

    result = make_round(receiving, quota=2)
    assert result["basis"] == "risk"
    # E-14 余量更小、更接近擦伤样本，应排在 E-21 前面。
    assert result["planned"] == ["E-14", "E-21"]
    risk_by_code = {item["cast_code"]: item["risk"] for item in result["items"]}
    assert risk_by_code["E-14"] > risk_by_code["E-21"]


def test_risk_helpers_fallback_and_scoring():
    assert risk_model([(1.0, "scuffed")]) is None  # 缺完好样本
    assert risk_model([(1.0, "intact")]) is None   # 缺擦伤样本
    model = risk_model([(1.0, "scuffed"), (9.0, "intact")])
    assert scuff_risk(1.0, model) > scuff_risk(9.0, model)


def test_clearance_of_is_narrowest_edge():
    cast = {"span_mm": 52, "depth_mm": 39, "crown_mm": 18, "heel_mm": 14}
    slot = {"span_mm": 56, "depth_mm": 45, "crown_mm": 22, "heel_mm": 17}
    assert clearance_of(cast, slot) == 3.0


def test_late_record_returns_to_original_round_after_repack(receiving, db_session):
    receiving._test_session = db_session
    result = make_round(receiving, quota=2)
    planned = result["planned"]
    code = result["code"]

    # 领检一件后，教具拆下又装回同一箱（甚至换了托槽），迟到的记录照记原箱次。
    call_inspect(receiving, code, planned[0], "intact", request_id="r1")
    db_session.execute("UPDATE fill_seals SET slot_code=NULL, state='released' "
                       "WHERE cast_code=%s", (planned[0],))
    # 换到另一箱重新装填。
    db_session.execute("UPDATE fill_seals SET slot_code='L-B1', state='staged' "
                       "WHERE cast_code=%s", (planned[0],))
    late = record(receiving, planned[0], "scuffed", request_id="r2")
    assert late["code"] == code
    assert late["used"] == 1  # 迟到的记录不重复占名额
    row = [item for item in late["items"] if item["cast_code"] == planned[0]][0]
    assert row["outcome"] == "scuffed"


def test_record_before_claim_goes_to_original_round_after_repack(receiving, db_session):
    receiving._test_session = db_session
    result = make_round(receiving, quota=2)
    code = result["code"]
    target = result["planned"][0]

    # 还没登记，先拆箱换到别的箱次。
    db_session.execute("UPDATE fill_seals SET slot_code=NULL, state='released' "
                       "WHERE cast_code=%s", (target,))
    db_session.execute("UPDATE fill_seals SET slot_code='L-B1', state='staged' "
                       "WHERE cast_code=%s", (target,))
    late = record(receiving, target, "scuffed", request_id="late")
    assert late["code"] == code
    assert late["used"] == 1
