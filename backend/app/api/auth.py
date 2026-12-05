"""口: ログイン・ログアウト・ログイン中の利用者(方式設計の「API」「認証と認可の方式」)。

- ログインの状態の印は、クッキー session で受け渡す。属性は HttpOnly・SameSite=Lax・Path=/ で、設定で Secure も付ける。
- ログイン・ログアウトは Content-Type が application/json の要求だけを受ける(要求の偽造への備え)。
- 401 などの想定した誤りは、例外にせず応答として返す(要求ごとのトランザクションで、その前の書き込みを確定するため)。
- ログには、数字 6 桁の形の社員番号だけを書く。形の誤りは値を出さず「形の誤り」とだけ書く
  (社員番号の欄にパスワードを入れて呼ばれても、ログに残さないため)。
- ロックの行(FR-025・FR-026。Issue 42 の決定 D-02): 「<決まった語> 社員番号=<社員番号> 終わる時刻=<時刻>」の形で、
  水準は WARNING である。同じ試みの「ログインに失敗した」の行(INFO)の後に出す。
- 終わる時刻は lock_end_for_log で書く(Issue 42 の決定 D-03)。UTC に直し、秒より細かい部分を切り上げ、
  ISO 8601 の時差つきで秒まで書く。保存するロックの終わる時刻は切り上げない。
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated, assert_never

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.api.deps import CurrentClock, CurrentPasswordHasher, CurrentSettings, DbSession, DummyPasswordHash
from app.api.errors import VALIDATION_ERROR_RESPONSES, ErrorResponse
from app.auth.service import (
    LOGIN_FAILED_MESSAGE,
    LoginFailed,
    LoginLockedNow,
    LoginSucceeded,
    LoginUser,
    LoginWhileLocked,
    authenticate,
    delete_expired_sessions,
    end_session,
    hash_token,
    is_well_formed_employee_no,
    load_login_user,
    new_token,
    resume_session,
    start_session,
)
from app.settings import AppSettings

logger = logging.getLogger("app.auth")

SESSION_COOKIE = "session"
LOGIN_REQUIRED_MESSAGE = "ログインしてください"
JSON_REQUIRED_MESSAGE = "JSON(Content-Type: application/json)で送ってください"

# ログインの行の決まった語(方式設計の「例外とログ」。FR-025・FR-026)
LOGIN_FAILED_LOG = "ログインに失敗した"
LOGIN_SUCCEEDED_LOG = "ログインに成功した"
LOGIN_LOCKED_NOW_LOG = "ログインをロックした"
LOGIN_WHILE_LOCKED_LOG = "ロック中のログインを拒んだ"

router = APIRouter(prefix="/api", responses=VALIDATION_ERROR_RESPONSES)


class LoginRequest(BaseModel):
    """ログインの要求。社員番号の形(数字 6 桁)の誤りも、ほかの失敗と同じ 401 にする(FR-024)。"""

    employee_no: str
    password: str


class RoleResponse(BaseModel):
    """役割 1 つ。"""

    code: str
    name: str


class MeResponse(BaseModel):
    """ログイン中の利用者(FR-009・FR-014)。役割は役割の並び順。"""

    employee_no: str
    name: str
    department: str
    roles: list[RoleResponse]


def require_json(request: Request) -> None:
    """Content-Type が application/json でなければ 415 で断る。"""
    content_type = request.headers.get("content-type", "")
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail=JSON_REQUIRED_MESSAGE)


SessionToken = Annotated[str | None, Cookie(alias=SESSION_COOKIE)]


def get_login_user(
    db: DbSession, clock: CurrentClock, settings: CurrentSettings, token: SessionToken = None
) -> LoginUser | None:
    """クッキーの印からログイン中の利用者を引く。ログインしていなければ None を返す。"""
    if not token:
        return None
    user = resume_session(db, hash_token(settings.session_secret.get_secret_value(), token), clock.now())
    if user is None:
        return None
    return load_login_user(db, user)


OptionalLoginUser = Annotated[LoginUser | None, Depends(get_login_user)]


def _error(status_code: int, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=ErrorResponse(detail=detail).model_dump())


def _me(user: LoginUser) -> MeResponse:
    return MeResponse(
        employee_no=user.employee_no,
        name=user.name,
        department=user.department,
        roles=[RoleResponse(code=role.code, name=role.name) for role in user.roles],
    )


def _employee_no_for_log(employee_no: str) -> str:
    """ログに書く社員番号。数字 6 桁の形でなければ、値を出さずに「形の誤り」とする。"""
    return repr(employee_no) if is_well_formed_employee_no(employee_no) else "形の誤り"


def lock_end_for_log(locked_until: datetime) -> str:
    """ログに書くロックの終わる時刻。UTC に直し、秒より細かい部分を切り上げ、ISO 8601 の時差つきで秒まで書く。

    秒より細かい部分がなければ、そのまま書く。時差のない時刻は ValueError にする。
    """
    if locked_until.tzinfo is None or locked_until.utcoffset() is None:
        raise ValueError("ロックの終わる時刻は時差つきで渡す")
    utc = locked_until.astimezone(UTC)
    if utc.microsecond:
        utc = utc.replace(microsecond=0) + timedelta(seconds=1)
    return utc.isoformat(timespec="seconds")


def _set_session_cookie(response: Response, settings: AppSettings, token: str) -> None:
    response.set_cookie(SESSION_COOKIE, token, path="/", httponly=True, samesite="lax", secure=settings.cookie_secure)


@router.post(
    "/auth/login",
    response_model=MeResponse,
    responses={401: {"model": ErrorResponse}, 415: {"model": ErrorResponse}},
    dependencies=[Depends(require_json)],
)
def login(
    body: LoginRequest,
    response: Response,
    db: DbSession,
    clock: CurrentClock,
    settings: CurrentSettings,
    hasher: CurrentPasswordHasher,
    dummy_password_hash: DummyPasswordHash,
) -> MeResponse | JSONResponse:
    """ログインする。成功ならログインの状態を作り、印をクッキーで返す。

    失敗(登録のない社員番号・数字 6 桁でない社員番号・誤ったパスワード・ロック中・役割なし)は、
    どれも 401 と共通の文で返す。誤った回数とロックの書き込みは、401 を返しても確定する。

    試みの結果の 4 つの型を match で残さず分ける(Issue 42 の決定 D-01)。
    失敗はどれも「ログインに失敗した」の行を INFO で出す。
    その試みでロックしたときは「ログインをロックした」、ロック中の試みは「ロック中のログインを拒んだ」の行を、
    続けて WARNING で出す。ロックの行は終わる時刻を持つ(Issue 42 の決定 D-02・D-03)。
    """
    now = clock.now()
    delete_expired_sessions(db, now)
    result = authenticate(db, hasher, dummy_password_hash, body.employee_no, body.password, now)
    employee_no_for_log = _employee_no_for_log(body.employee_no)
    match result:
        case LoginSucceeded(user=user):
            token = new_token()
            start_session(db, user, hash_token(settings.session_secret.get_secret_value(), token), now)
            _set_session_cookie(response, settings, token)
            logger.info("%s 社員番号=%s", LOGIN_SUCCEEDED_LOG, employee_no_for_log)
            return _me(load_login_user(db, user))
        case LoginFailed():
            logger.info("%s 社員番号=%s", LOGIN_FAILED_LOG, employee_no_for_log)
            return _error(status.HTTP_401_UNAUTHORIZED, LOGIN_FAILED_MESSAGE)
        case LoginLockedNow(locked_until=locked_until):
            logger.info("%s 社員番号=%s", LOGIN_FAILED_LOG, employee_no_for_log)
            logger.warning(
                "%s 社員番号=%s 終わる時刻=%s",
                LOGIN_LOCKED_NOW_LOG,
                employee_no_for_log,
                lock_end_for_log(locked_until),
            )
            return _error(status.HTTP_401_UNAUTHORIZED, LOGIN_FAILED_MESSAGE)
        case LoginWhileLocked(locked_until=locked_until):
            logger.info("%s 社員番号=%s", LOGIN_FAILED_LOG, employee_no_for_log)
            logger.warning(
                "%s 社員番号=%s 終わる時刻=%s",
                LOGIN_WHILE_LOCKED_LOG,
                employee_no_for_log,
                lock_end_for_log(locked_until),
            )
            return _error(status.HTTP_401_UNAUTHORIZED, LOGIN_FAILED_MESSAGE)
        case _:
            assert_never(result)


@router.post(
    "/auth/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={415: {"model": ErrorResponse}},
    dependencies=[Depends(require_json)],
)
def logout(db: DbSession, settings: CurrentSettings, token: SessionToken = None) -> Response:
    """ログアウトする。その印のログインの状態を消し、クッキーを消す。ログインの状態がなくても 204。"""
    if token:
        end_session(db, hash_token(settings.session_secret.get_secret_value(), token))
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="lax", secure=settings.cookie_secure)
    return response


@router.get("/me", response_model=MeResponse, responses={401: {"model": ErrorResponse}})
def me(user: OptionalLoginUser) -> MeResponse | JSONResponse:
    """ログイン中の利用者を返す。ログインしていなければ 401。"""
    if user is None:
        return _error(status.HTTP_401_UNAUTHORIZED, LOGIN_REQUIRED_MESSAGE)
    return _me(user)
