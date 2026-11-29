"""端到端：走 FastAPI 路由、鉴权和 Pydantic 校验，落 SQLite 适配库。"""
import contextlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from sqlite_session import connect  # noqa: E402


@pytest.fixture
def client(monkeypatch):
    import infra.audit as audit_module
    import infra.auth as auth_module
    import infra.db as db_module
    from castfit import receiving as receiving_module
    from castfit.demo import seed
    from infra.security import password_hash

    session = connect()
    seed(session)
    for role in ("viewer", "operator", "admin"):
        session.execute("INSERT INTO users(email,password_hash,role) VALUES (%s,%s,%s)",
                        (f"{role}@demo.test", password_hash("Demo2026!"), role))

    @contextlib.contextmanager
    def fake_tx():
        yield session

    monkeypatch.setattr(db_module, "tx", fake_tx)
    monkeypatch.setattr(auth_module, "tx", fake_tx)
    monkeypatch.setattr(audit_module, "tx", fake_tx)
    monkeypatch.setattr(receiving_module, "tx", fake_tx)

    from main import app
    return TestClient(app)


def login(client, email="operator@demo.test"):
    response = client.post("/auth/login", json={"email": email, "password": "Demo2026!"})
    assert response.status_code == 200, response.text
    return {"Authorization": "Bearer " + response.json()["token"]}


def test_viewer_can_read_rounds_but_not_open(client):
    viewer = login(client, "viewer@demo.test")
    assert client.get("/receiving", headers=viewer).json() == []
    response = client.post("/receiving", headers=viewer,
                           json={"chest": "讲具箱 A", "site": "东城职校 14:30", "quota": 2})
    assert response.status_code == 403


def test_operator_full_flow_and_retry(client):
    headers = login(client)
    opened = client.post("/receiving", headers=headers, json={
        "chest": "讲具箱 A", "site": "东城职校 14:30", "quota": 2, "request_id": "open-1"})
    assert opened.status_code == 201, opened.text
    round_row = opened.json()
    code = round_row["code"]
    assert round_row["planned"]  # 有这趟要拆的件

    # 重复开箱（断网重试）返回同一个箱次。
    again = client.post("/receiving", headers=headers, json={
        "chest": "讲具箱 A", "site": "东城职校 14:30", "quota": 2, "request_id": "open-1"})
    assert again.json()["code"] == code

    first = round_row["planned"][0]
    inspected = client.post(f"/receiving/{code}/inspect", headers=headers, json={
        "cast_code": first, "outcome": "scuffed", "request_id": "i-1"})
    assert inspected.status_code == 200, inspected.text
    assert inspected.json()["used"] == 1

    retried = client.post(f"/receiving/{code}/inspect", headers=headers, json={
        "cast_code": first, "outcome": "scuffed", "request_id": "i-1"})
    assert retried.json()["used"] == 1

    listed = client.get("/receiving", headers=headers).json()
    assert listed[0]["code"] == code
    assert listed[0]["used"] == 1
