#!/usr/bin/env python3
"""BLESSINGWORLD - LEGACY - source_locations の明示的な初期移行。

通常ファイル取込とは独立して実行する。既存データの削除・更新は行わない。
"""
import sqlite3
import config


DDL = """
CREATE TABLE IF NOT EXISTS source_locations (
    location_id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL,
    relative_path TEXT NOT NULL,
    original_filename TEXT NOT NULL,
    source_type TEXT NOT NULL,
    byte_size INTEGER,
    first_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(source_id, relative_path),
    FOREIGN KEY(source_id) REFERENCES sources(source_id) ON DELETE RESTRICT
)
"""

def migrate(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(DDL)
        conn.execute("""
            INSERT OR IGNORE INTO source_locations (
                source_id, relative_path, original_filename,
                source_type, byte_size
            )
            SELECT source_id, relative_path,
                   COALESCE(original_filename, ''),
                   source_type, byte_size
            FROM sources
            WHERE source_type <> 'discord'
              AND relative_path IS NOT NULL
              AND relative_path <> ''
        """)
        inserted = conn.execute("SELECT changes()").fetchone()[0]
        conn.commit()
        return inserted
    except Exception:
        conn.rollback()
        raise

def main():
    print("===== source_locations 初期移行 =====")
    print(f"対象DB: {config.DATABASE_PATH}")
    if not config.DATABASE_PATH.exists():
        raise FileNotFoundError(f"DBがありません: {config.DATABASE_PATH}")
    if config.is_production_database():
        raise PermissionError("本番DBでは実行できません。")
    if not config.is_test_database():
        raise PermissionError("database/*_test*.db 以外では実行できません。")
    print("書込先: テストDB")
    answer = input("このテストDBに出典場所テーブルを作成しますか？ [yes]: ")
    if answer.strip().lower() != "yes":
        print("中止しました。")
        return
    conn = config.connect_database(readonly=False)
    try:
        count = migrate(conn)
        print(f"初期登録した出典場所: {count}")
        print("移行完了。既存 sources / passages / FTS は変更していません。")
    finally:
        conn.close()

if __name__ == "__main__":
    main()
