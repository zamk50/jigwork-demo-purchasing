"""#42: ロックが掛かったこととロック中の試みを、ログで見分けられる(FR-025・FR-026。方式設計の「例外とログ」)。

決まった語は要件の文字列をここに直に書く。実装の定数を参照しないのは、定数の書き誤りを見つけるためである。
ログは caplog でロガー app から受け、ロガー app.auth の行だけを見る。
"""

import logging
import secrets
from datetime import UTC, datetime

import httpx
import psycopg
import pytest

from app.auth.service import LOCK_DURATION
from tests.api_client import api_client
from tests.apps import make_app, make_settings
from tests.clock import ManualClock
from tests.seeding import SeededDatabase

# 要件の決まった語(FR-025・FR-026)と、今の失敗の行の語
LOCKED_NOW_WORD = "ログインをロックした"
WHILE_LOCKED_WORD = "ロック中のログインを拒んだ"
FAILED_WORD = "ログインに失敗した"

# FR-002-AC-01 の共通の文
LOGIN_FAILED_MESSAGE = "社員番号かパスワードが違います"

# 要件の値(FR-003)
MAX_FAILURES = 5

START = datetime(2026, 4, 1, 9, 0, tzinfo=UTC)
EMPLOYEE_NO = "000001"
EMPLOYEE_NO_IN_LOG = "'000001'"
NO_ROLE_EMPLOYEE_NO = "000003"


def _auth_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == "app.auth"]


def _login(client: httpx.Client, employee_no: str, password: str) -> httpx.Response:
    return client.post("/api/auth/login", json={"employee_no": employee_no, "password": password})


def _attempt(
    client: httpx.Client, caplog: pytest.LogCaptureFixture, employee_no: str, password: str
) -> tuple[httpx.Response, list[str]]:
    """1 回ログインを試み、応答と、その試みで出た app.auth の行を返す。"""
    before = len(_auth_messages(caplog))
    response = _login(client, employee_no, password)
    return response, _auth_messages(caplog)[before:]


def _assert_failed(response: httpx.Response) -> None:
    assert response.status_code == 401, response.text
    assert response.json() == {"detail": LOGIN_FAILED_MESSAGE}


def _wrong_password(seeded_database: SeededDatabase) -> str:
    wrong = secrets.token_urlsafe(16)
    assert wrong not in seeded_database.passwords.values()
    return wrong


def _remove_roles(database_url: str, employee_no: str) -> None:
    conninfo = database_url.replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(conninfo) as conn:
        conn.execute(
            "DELETE FROM user_roles WHERE user_id = (SELECT id FROM users WHERE employee_no = %s)", (employee_no,)
        )


def _indexes(messages: list[str], word: str) -> list[int]:
    return [i for i, message in enumerate(messages) if word in message]


def test_i42_tc01_fifth_failure_logs_the_lock(
    seeded_database: SeededDatabase, caplog: pytest.LogCaptureFixture
) -> None:
    clock = ManualClock(START)
    app = make_app(make_settings(seeded_database.url), clock=clock)
    wrong = _wrong_password(seeded_database)

    with caplog.at_level(logging.INFO, logger="app"), api_client(app) as client:
        for _ in range(MAX_FAILURES - 1):
            response, messages = _attempt(client, caplog, EMPLOYEE_NO, wrong)
            _assert_failed(response)
            assert _indexes(messages, LOCKED_NOW_WORD) == [], messages

        response, messages = _attempt(client, caplog, EMPLOYEE_NO, wrong)

    _assert_failed(response)
    locked = _indexes(messages, LOCKED_NOW_WORD)
    assert len(locked) == 1, messages
    assert EMPLOYEE_NO_IN_LOG in messages[locked[0]], messages
    failed = _indexes(messages, FAILED_WORD)
    assert len(failed) == 1, messages
    assert failed[0] < locked[0], messages
    assert _indexes(messages, WHILE_LOCKED_WORD) == [], messages


def test_i42_tc02_attempts_while_locked_log_the_rejection(
    seeded_database: SeededDatabase, caplog: pytest.LogCaptureFixture
) -> None:
    clock = ManualClock(START)
    app = make_app(make_settings(seeded_database.url), clock=clock)
    password = seeded_database.passwords[EMPLOYEE_NO]
    wrong = _wrong_password(seeded_database)

    with caplog.at_level(logging.INFO, logger="app"), api_client(app) as client:
        for _ in range(MAX_FAILURES):
            _assert_failed(_login(client, EMPLOYEE_NO, wrong))

        attempts = [_attempt(client, caplog, EMPLOYEE_NO, attempt_password) for attempt_password in (password, wrong)]

    for response, messages in attempts:
        _assert_failed(response)
        rejected = _indexes(messages, WHILE_LOCKED_WORD)
        assert len(rejected) == 1, messages
        assert EMPLOYEE_NO_IN_LOG in messages[rejected[0]], messages
        failed = _indexes(messages, FAILED_WORD)
        assert len(failed) == 1, messages
        assert failed[0] < rejected[0], messages
        assert _indexes(messages, LOCKED_NOW_WORD) == [], messages


@pytest.mark.parametrize(
    "case",
    ["wrong_password", "unknown_employee_no", "malformed_employee_no", "no_roles"],
)
def test_i42_tc03_other_failures_log_only_the_failure(
    seeded_database: SeededDatabase, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    wrong = _wrong_password(seeded_database)
    if case == "wrong_password":
        employee_no, password = EMPLOYEE_NO, wrong
    elif case == "unknown_employee_no":
        employee_no, password = "999999", wrong
    elif case == "malformed_employee_no":
        employee_no, password = "12345a", wrong
    else:
        _remove_roles(seeded_database.url, NO_ROLE_EMPLOYEE_NO)
        employee_no, password = NO_ROLE_EMPLOYEE_NO, seeded_database.passwords[NO_ROLE_EMPLOYEE_NO]
    app = make_app(make_settings(seeded_database.url), clock=ManualClock(START))

    with caplog.at_level(logging.INFO, logger="app"), api_client(app) as client:
        response, messages = _attempt(client, caplog, employee_no, password)

    _assert_failed(response)
    assert len(messages) == 1, messages
    assert FAILED_WORD in messages[0], messages
    assert LOCKED_NOW_WORD not in messages[0], messages
    assert WHILE_LOCKED_WORD not in messages[0], messages


def test_i42_tc05_lock_logs_have_no_password_or_token(
    seeded_database: SeededDatabase, caplog: pytest.LogCaptureFixture
) -> None:
    clock = ManualClock(START)
    app = make_app(make_settings(seeded_database.url), clock=clock)
    password = seeded_database.passwords[EMPLOYEE_NO]
    wrong = _wrong_password(seeded_database)

    with caplog.at_level(logging.INFO, logger="app"), api_client(app) as client:
        for _ in range(MAX_FAILURES):
            _assert_failed(_login(client, EMPLOYEE_NO, wrong))
        _assert_failed(_login(client, EMPLOYEE_NO, password))

        clock.advance(LOCK_DURATION)
        response = _login(client, EMPLOYEE_NO, password)

    assert response.status_code == 200, response.text
    token = response.cookies.get("session")
    assert token

    # ロックの行が出たログで確かめる(ロックの行が無いログで通ることを防ぐ)
    messages = _auth_messages(caplog)
    assert _indexes(messages, LOCKED_NOW_WORD), messages
    assert _indexes(messages, WHILE_LOCKED_WORD), messages

    assert wrong not in caplog.text
    assert password not in caplog.text
    assert token not in caplog.text


def test_i42_tc08_login_at_the_lock_end_logs_no_rejection(
    seeded_database: SeededDatabase, caplog: pytest.LogCaptureFixture
) -> None:
    clock = ManualClock(START)
    app = make_app(make_settings(seeded_database.url), clock=clock)
    password = seeded_database.passwords[EMPLOYEE_NO]
    wrong = _wrong_password(seeded_database)

    with caplog.at_level(logging.INFO, logger="app"), api_client(app) as client:
        for _ in range(MAX_FAILURES):
            _assert_failed(_login(client, EMPLOYEE_NO, wrong))

        clock.advance(LOCK_DURATION)
        assert clock.now() == START + LOCK_DURATION
        response, messages = _attempt(client, caplog, EMPLOYEE_NO, password)

    assert response.status_code == 200, response.text
    assert response.json()["employee_no"] == EMPLOYEE_NO
    assert _indexes(messages, WHILE_LOCKED_WORD) == [], messages
