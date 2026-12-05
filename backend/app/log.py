"""ログの出し方(方式設計の「横断の方式」の「例外とログ」)。

ログは標準出力に出す。ログインの成否と社員番号は残し、パスワードとログインの状態の印は残さない。
数字 6 桁の形でない社員番号は、値を出さずに「形の誤り」とだけ書く。
アプリのロガーは "app" の下に置く(例 app.auth)。

ログインの行(ロガー app.auth)の決まった語は 4 つである(FR-025・FR-026。Issue 42 の決定 D-02)。
- 「ログインに成功した」「ログインに失敗した」は INFO で出す。
- 「ログインをロックした」「ロック中のログインを拒んだ」は WARNING で出し、終わる時刻を続ける。
文の形と終わる時刻の書き方は、方式設計 docs/internal/architecture.md の「例外とログ」に書く。
"""

import logging
import sys

APP_LOGGER = "app"


class _StdoutHandler(logging.Handler):
    """書くたびに今の標準出力へ出す(起動の後に標準出力が差し替わっても、そちらへ出す)。"""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            sys.stdout.write(f"{self.format(record)}\n")
            sys.stdout.flush()
        except Exception:
            self.handleError(record)


_STDOUT_HANDLER = _StdoutHandler()
_STDOUT_HANDLER.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))


def configure_logging() -> None:
    """アプリのロガーが標準出力に INFO 以上を出すようにする。何度呼んでも 1 つだけ付ける。"""
    logger = logging.getLogger(APP_LOGGER)
    if logger.level == logging.NOTSET:
        logger.setLevel(logging.INFO)
    if _STDOUT_HANDLER not in logger.handlers:
        logger.addHandler(_STDOUT_HANDLER)
