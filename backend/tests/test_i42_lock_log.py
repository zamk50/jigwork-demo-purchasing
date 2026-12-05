"""#42: ロックが掛かったこととロック中の試みを、ログで見分けられる(FR-025・FR-026。方式設計の「例外とログ」)。

決まった語は要件の文字列をここに直に書く。実装の定数を参照しないのは、定数の書き誤りを見つけるためである。
ログは caplog でロガー app から受け、ロガー app.auth の行だけを見る。行の水準は記録の levelname で確かめる。
ロックの行は WARNING で、ロックの終わる時刻を「終わる時刻=」に続けて UTC で秒まで(秒より細かい部分は切り上げ)書く。
"""

import logging
import secrets
from datetime import UTC, datetime, timedelta, timezone
from typing import cast

import httpx
import psycopg
import pytest
from psycopg import sql
from sqlalchemy import select

from app.api.deps import AppContext
from app.auth.service import LOCK_DURATION
from app.db.models import User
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

# 要件の受入基準 FR-025-AC-01 の例: 試みの時刻と、ログに書くロックの終わる時刻(30 分後を秒に切り上げ)
START = datetime(2026, 12, 2, 1, 0, 0, 400000, tzinfo=UTC)
LOCK_END_IN_LOG = "終わる時刻=2026-12-02T01:30:01+00:00"

EMPLOYEE_NO = "000001"
EMPLOYEE_NO_IN_LOG = "'000001'"
NO_ROLE_EMPLOYEE_NO = "000003"


def _auth_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == "app.auth"]


def _auth_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in _auth_records(caplog)]


def _login(client: httpx.Client, employee_no: str, password: str) -> httpx.Response:
    return client.post("/api/auth/login", json={"employee_no": employee_no, "password": password})


def _attempt(
    client: httpx.Client, caplog: pytest.LogCaptureFixture, employee_no: str, password: str
) -> tuple[httpx.Response, list[logging.LogRecord]]:
    """1 回ログインを試み、応答と、その試みで出た app.auth の記録を返す。"""
    before = len(_auth_records(caplog))
    response = _login(client, employee_no, password)
    return response, _auth_records(caplog)[before:]


def _messages(records: list[logging.LogRecord]) -> list[str]:
    return [record.getMessage() for record in records]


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
            response, records = _attempt(client, caplog, EMPLOYEE_NO, wrong)
            _assert_failed(response)
            assert _indexes(_messages(records), LOCKED_NOW_WORD) == [], _messages(records)

        response, records = _attempt(client, caplog, EMPLOYEE_NO, wrong)

    _assert_failed(response)
    messages = _messages(records)
    locked = _indexes(messages, LOCKED_NOW_WORD)
    assert len(locked) == 1, messages
    assert EMPLOYEE_NO_IN_LOG in messages[locked[0]], messages
    assert LOCK_END_IN_LOG in messages[locked[0]], messages
    assert records[locked[0]].levelname == "WARNING", messages
    failed = _indexes(messages, FAILED_WORD)
    assert len(failed) == 1, messages
    assert records[failed[0]].levelname == "INFO", messages
    assert LOCKED_NOW_WORD not in messages[failed[0]], messages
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

        clock.advance(timedelta(minutes=1))
        attempts = [_attempt(client, caplog, EMPLOYEE_NO, attempt_password) for attempt_password in (password, wrong)]

    for response, records in attempts:
        _assert_failed(response)
        messages = _messages(records)
        rejected = _indexes(messages, WHILE_LOCKED_WORD)
        assert len(rejected) == 1, messages
        assert EMPLOYEE_NO_IN_LOG in messages[rejected[0]], messages
        assert LOCK_END_IN_LOG in messages[rejected[0]], messages
        assert records[rejected[0]].levelname == "WARNING", messages
        failed = _indexes(messages, FAILED_WORD)
        assert len(failed) == 1, messages
        assert records[failed[0]].levelname == "INFO", messages
        assert WHILE_LOCKED_WORD not in messages[failed[0]], messages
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
        response, records = _attempt(client, caplog, employee_no, password)

    _assert_failed(response)
    messages = _messages(records)
    assert len(messages) == 1, messages
    assert FAILED_WORD in messages[0], messages
    assert records[0].levelname == "INFO", messages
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
        response, records = _attempt(client, caplog, EMPLOYEE_NO, password)

    assert response.status_code == 200, response.text
    assert response.json()["employee_no"] == EMPLOYEE_NO
    messages = _messages(records)
    assert _indexes(messages, WHILE_LOCKED_WORD) == [], messages


def test_i42_tc09_while_locked_line_is_utc_when_db_timezone_differs(
    seeded_database: SeededDatabase, postgres_database: str, caplog: pytest.LogCaptureFixture
) -> None:
    # テストのデータベースはテストごとに作って消すので、掛けた時差はほかのテストに残らない
    conninfo = seeded_database.url.replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(conninfo, autocommit=True) as conn:
        conn.execute(sql.SQL("ALTER DATABASE {} SET timezone = 'Asia/Tokyo'").format(sql.Identifier(postgres_database)))
    # 時差は掛けた後に開く接続にだけ効くので、アプリは掛けた後に作る
    clock = ManualClock(START)
    app = make_app(make_settings(seeded_database.url), clock=clock)
    context = cast(AppContext, app.state.context)
    wrong = _wrong_password(seeded_database)

    with caplog.at_level(logging.INFO, logger="app"), api_client(app) as client:
        for _ in range(MAX_FAILURES):
            _assert_failed(_login(client, EMPLOYEE_NO, wrong))

        # アプリの接続で読んだ終わる時刻が +09:00 で返ること(時差が効いていること)を先に確かめる
        with context.session_factory() as session:
            locked_until = session.scalar(select(User.locked_until).where(User.employee_no == EMPLOYEE_NO))
        assert locked_until is not None
        assert locked_until.utcoffset() == timedelta(hours=9), locked_until

        clock.advance(timedelta(minutes=1))
        response, records = _attempt(client, caplog, EMPLOYEE_NO, wrong)

    _assert_failed(response)
    messages = _messages(records)
    rejected = _indexes(messages, WHILE_LOCKED_WORD)
    assert len(rejected) == 1, messages
    assert LOCK_END_IN_LOG in messages[rejected[0]], messages
    assert "+09:00" not in messages[rejected[0]], messages


JST = timezone(timedelta(hours=9))


@pytest.mark.parametrize(
    ("locked_until", "expected"),
    [
        # 端数なし: 1 秒足さない
        (datetime(2026, 12, 2, 1, 30, 0, tzinfo=UTC), "2026-12-02T01:30:00+00:00"),
        # 端数あり: 秒に切り上げる
        (datetime(2026, 12, 2, 1, 30, 0, 1, tzinfo=UTC), "2026-12-02T01:30:01+00:00"),
        (datetime(2026, 12, 2, 1, 30, 0, 400000, tzinfo=UTC), "2026-12-02T01:30:01+00:00"),
        (datetime(2026, 12, 2, 1, 30, 0, 999999, tzinfo=UTC), "2026-12-02T01:30:01+00:00"),
        # 切り上げで日をまたぐ
        (datetime(2026, 12, 2, 23, 59, 59, 500000, tzinfo=UTC), "2026-12-03T00:00:00+00:00"),
        # UTC 以外の時差は UTC に直す
        (datetime(2026, 12, 2, 10, 30, 0, 400000, tzinfo=JST), "2026-12-02T01:30:01+00:00"),
    ],
)
def test_i42_tc10_lock_end_for_log(locked_until: datetime, expected: str) -> None:
    # 直す前にファイル全体が読み込みで落ちないよう、関数の中で import する
    from app.api.auth import lock_end_for_log

    assert lock_end_for_log(locked_until) == expected


def test_i42_tc10_lock_end_for_log_rejects_naive_time() -> None:
    from app.api.auth import lock_end_for_log

    with pytest.raises(ValueError, match="時差"):
        lock_end_for_log(datetime(2026, 12, 2, 1, 30, 0))
