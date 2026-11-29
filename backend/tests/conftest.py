import contextlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from castfit.demo import seed  # noqa: E402
from sqlite_session import connect  # noqa: E402


@pytest.fixture
def db_session():
    session = connect()
    seed(session)
    return session


@pytest.fixture
def receiving(db_session, monkeypatch):
    from castfit import receiving as module

    @contextlib.contextmanager
    def fake_tx():
        yield db_session

    monkeypatch.setattr(module, "tx", fake_tx)
    return module


def open_round(module, **kwargs):
    body = module.RoundInput(**kwargs)
    return module.open_round(body)


def inspect(module, code, cast_code, outcome, request_id=None):
    return module.inspect(code, module.InspectInput(
        cast_code=cast_code, outcome=outcome, request_id=request_id))


def record(module, cast_code, outcome, request_id=None):
    return module.record(module.InspectInput(
        cast_code=cast_code, outcome=outcome, request_id=request_id))
