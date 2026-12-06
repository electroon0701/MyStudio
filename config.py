"""
BLESSINGWORLD - LEGACY -
共通設定・データベース接続管理

安全方針:
- 既定のDBはテストDB
- DBファイルを暗黙に新規作成しない
- 接続は読み取り専用を標準とする
- 本番DBへの書き込みは二重の明示許可を必要とする
- backups 内のDBへの書き込みは常に禁止
- 通常の書き込みは database 内の *_test.db のみに限定
- 新規DB作成も database 内の *_test.db のみに限定
"""

import os
import sqlite3
from pathlib import Path


# ============================================================
# 1. 共通パス設定
# ============================================================

BASE_DIR = Path(
    os.environ.get(
        "BLESSINGWORLD_HOME",
        str(Path.home() / "Documents" / "BLESSINGWORLD-LEGACY")
    )
).expanduser().resolve()

DATABASE_DIR = (BASE_DIR / "database").resolve()
BACKUP_DIR = (BASE_DIR / "backups").resolve()

PRODUCTION_DATABASE_PATH = (
    DATABASE_DIR / "legacy.db"
).resolve()

DATABASE_PATH = Path(
    os.environ.get(
        "BLESSINGWORLD_DB",
        str(DATABASE_DIR / "legacy_importer_test.db")
    )
).expanduser().resolve()

ORIGINALS_DIR = Path(
    os.environ.get(
        "BLESSINGWORLD_ORIGINALS",
        str(BASE_DIR / "originals")
    )
).expanduser().resolve()

LOG_DIR = Path(
    os.environ.get(
        "BLESSINGWORLD_LOGS",
        str(BASE_DIR / "logs")
    )
).expanduser().resolve()


# ============================================================
# 2. パス判定
# ============================================================

def _normalize_database_path(database_path=None):
    """DBパスを絶対パスに正規化する。"""

    target = (
        database_path
        if database_path is not None
        else DATABASE_PATH
    )

    return Path(target).expanduser().resolve()


def _is_inside_directory(path, directory):
    """path が directory 自身またはその内部にあるか判定する。"""

    try:
        path.relative_to(directory)
        return True
    except ValueError:
        return False


def is_production_database(database_path=None):
    """指定されたDBが本番DBかどうかを判定する。"""

    path = _normalize_database_path(database_path)

    return path == PRODUCTION_DATABASE_PATH


def is_backup_database(database_path=None):
    """指定されたDBがバックアップ領域内にあるか判定する。"""

    path = _normalize_database_path(database_path)

    return _is_inside_directory(path, BACKUP_DIR)


def is_test_database(database_path=None):
    """
    書き込み可能なテストDBか判定する。

    条件:
    - database フォルダー直下
    - ファイル名が *_test.db
    - 本番DBではない
    """

    path = _normalize_database_path(database_path)

    return (
        path.parent == DATABASE_DIR
        and "_test" in path.stem
        and path.suffix == ".db"
        and not is_production_database(path)
    )


def get_database_path():
    """現在設定されているDBの絶対パスを返す。"""

    return DATABASE_PATH


# ============================================================
# 3. 設定表示
# ============================================================

def show_configuration():
    """現在の共通設定を表示する。"""

    if is_production_database():
        database_type = "本番DB"
    elif is_test_database():
        database_type = "テストDB"
    elif is_backup_database():
        database_type = "バックアップDB"
    else:
        database_type = "その他のDB"

    print("===== BLESSINGWORLD - LEGACY - 共通設定 =====")
    print(f"プロジェクト: {BASE_DIR}")
    print(f"データベース: {DATABASE_PATH}")
    print(f"DB種別: {database_type}")
    print(f"原本フォルダー: {ORIGINALS_DIR}")
    print(f"ログフォルダー: {LOG_DIR}")
    print("============================================")


# ============================================================
# 4. 書き込み許可判定
# ============================================================

def _validate_write_permission(
    path,
    create=False,
    allow_production_write=False
):
    """書き込み先が安全な対象か検証する。"""

    if is_backup_database(path):
        raise PermissionError(
            "バックアップ領域内のDBへの書き込みは禁止されています。"
        )

    if create:
        if is_production_database(path):
            raise PermissionError(
                "本番DBの新規作成は許可されていません。"
            )

        if not is_test_database(path):
            raise PermissionError(
                "新規DBは database フォルダー直下の "
                "*_test.db に限定されています。"
            )

    if is_production_database(path):
        explicit_environment_permission = (
            os.environ.get(
                "BLESSINGWORLD_ALLOW_PRODUCTION_WRITE"
            ) == "YES"
        )

        if (
            not allow_production_write
            or not explicit_environment_permission
        ):
            raise PermissionError(
                "本番DBへの書き込みを拒否しました。"
                "個別の承認と明示的な許可が必要です。"
            )

        return

    if not is_test_database(path):
        raise PermissionError(
            "通常の書き込みは database フォルダー直下の "
            "*_test.db に限定されています。"
        )


# ============================================================
# 5. SQLite接続
# ============================================================

def connect_database(
    readonly=True,
    create=False,
    allow_production_write=False,
    database_path=None,
    timeout=30
):
    """
    共通SQLite接続関数。

    readonly=True:
        読み取り専用で接続する。

    readonly=False:
        書き込み可能な接続を行う。
        本番DB以外は *_test.db のみに限定する。

    create=True:
        DBファイルが存在しない場合に限り新規作成する。
        database フォルダー直下の *_test.db のみ許可する。

    allow_production_write=True:
        本番DBへの書き込みをコード上で明示許可する。
        さらに環境変数
        BLESSINGWORLD_ALLOW_PRODUCTION_WRITE=YES
        が必要。
    """

    if not isinstance(readonly, bool):
        raise TypeError("readonly は bool で指定してください。")

    if not isinstance(create, bool):
        raise TypeError("create は bool で指定してください。")

    if not isinstance(allow_production_write, bool):
        raise TypeError(
            "allow_production_write は bool で指定してください。"
        )

    if timeout < 0:
        raise ValueError("timeout は 0 以上で指定してください。")

    path = _normalize_database_path(database_path)

    if readonly and create:
        raise ValueError(
            "読み取り専用接続ではDBの新規作成を指定できません。"
        )

    if not path.parent.exists():
        raise FileNotFoundError(
            f"データベースフォルダーが存在しません: {path.parent}"
        )

    if not path.exists() and not create:
        raise FileNotFoundError(
            f"データベースが存在しません: {path}"
        )

    if not readonly:
        _validate_write_permission(
            path,
            create=create,
            allow_production_write=allow_production_write
        )

    if readonly:
        connection_uri = path.as_uri() + "?mode=ro"

        conn = sqlite3.connect(
            connection_uri,
            uri=True,
            timeout=timeout
        )
    else:
        conn = sqlite3.connect(
            path,
            timeout=timeout
        )

    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")

        if readonly:
            conn.execute("PRAGMA query_only = ON")

        return conn

    except Exception:
        conn.close()
        raise


# ============================================================
# 6. 単独実行
# ============================================================

if __name__ == "__main__":
    show_configuration()
