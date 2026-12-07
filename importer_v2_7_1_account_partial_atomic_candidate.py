"""
BLESSINGWORLD - LEGACY - Discord Importer v2.7 account-partial

v2.6を土台に、Discordチャンネルの原資料IDと取り込みスナップショットを分離する。
既存のimporter_v2_6.pyと同じフォルダーに配置して使用する。

安全設計:
- DBの既定値は従来どおりテストDB。
- 本番DBへの切り替えは BLESSINGWORLD_DB の明示指定が必要。
- 投稿・添付は、エクスポートから見えなくなっただけでは削除しない。
- 添付はDiscord添付IDで照合し、URL変更と順序変更を別々に履歴保存する。
- チャンネルID不一致、index不整合、曖昧な原資料対応は停止する。
- 今回は特定アカウントの部分エクスポート専用。空チャンネルはスキップし、不在投稿を削除しない。
- 既存のsources / passages / Discord履歴は削除しない。
"""

import sqlite3
from pathlib import Path
import json
import re
import os
import traceback
from urllib.parse import urlsplit

import importer_v2_6 as base

def _ensure_legacy_discord_tables_without_commit(conn):
    """既存構造を維持しながら履歴管理機能を追加する。"""

    conn.execute("""
        CREATE TABLE IF NOT EXISTS discord_channels (
            channel_id TEXT PRIMARY KEY,
            channel_type TEXT,
            channel_name TEXT,
            guild_id TEXT,
            guild_name TEXT,
            channel_folder TEXT,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS discord_messages (
            channel_id TEXT NOT NULL,
            message_id TEXT NOT NULL,
            occurred_at TEXT,
            contents TEXT,
            passage_id INTEGER,
            source_id INTEGER NOT NULL,
            PRIMARY KEY (channel_id, message_id),
            FOREIGN KEY (channel_id)
                REFERENCES discord_channels(channel_id),
            FOREIGN KEY (passage_id)
                REFERENCES passages(passage_id),
            FOREIGN KEY (source_id)
                REFERENCES sources(source_id)
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS discord_attachments (
            attachment_id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id TEXT NOT NULL,
            message_id TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            url TEXT NOT NULL,
            UNIQUE (channel_id, message_id, ordinal),
            FOREIGN KEY (channel_id, message_id)
                REFERENCES discord_messages(channel_id, message_id)
                ON DELETE CASCADE
        )
    """)

    columns = {
        row[1]
        for row in conn.execute(
            "PRAGMA table_info(discord_messages)"
        )
    }

    if "last_seen_source_id" not in columns:
        conn.execute("""
            ALTER TABLE discord_messages
            ADD COLUMN last_seen_source_id INTEGER
        """)

    if "is_deleted" not in columns:
        conn.execute("""
            ALTER TABLE discord_messages
            ADD COLUMN is_deleted INTEGER NOT NULL DEFAULT 0
        """)

    if "deleted_in_source_id" not in columns:
        conn.execute("""
            ALTER TABLE discord_messages
            ADD COLUMN deleted_in_source_id INTEGER
        """)

    conn.execute("""
        UPDATE discord_messages
        SET last_seen_source_id = source_id
        WHERE last_seen_source_id IS NULL
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS discord_message_revisions (
            revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id TEXT NOT NULL,
            message_id TEXT NOT NULL,
            changed_in_source_id INTEGER,
            revision_type TEXT NOT NULL,
            old_occurred_at TEXT,
            old_contents TEXT,
            old_passage_id INTEGER,
            old_source_id INTEGER,
            recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(changed_in_source_id)
                REFERENCES sources(source_id)
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS discord_attachment_revisions (
            revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id TEXT NOT NULL,
            message_id TEXT NOT NULL,
            attachment_id INTEGER,
            ordinal INTEGER,
            action TEXT NOT NULL,
            old_url TEXT,
            new_url TEXT,
            changed_in_source_id INTEGER,
            recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(changed_in_source_id)
                REFERENCES sources(source_id)
        )
    """)

    indexes = [
        """
        CREATE INDEX IF NOT EXISTS
        idx_discord_messages_timestamp
        ON discord_messages(occurred_at)
        """,
        """
        CREATE INDEX IF NOT EXISTS
        idx_discord_messages_passage
        ON discord_messages(passage_id)
        """,
        """
        CREATE INDEX IF NOT EXISTS
        idx_discord_messages_last_seen
        ON discord_messages(last_seen_source_id)
        """,
        """
        CREATE INDEX IF NOT EXISTS
        idx_discord_message_revisions_message
        ON discord_message_revisions(channel_id, message_id)
        """,
        """
        CREATE INDEX IF NOT EXISTS
        idx_discord_attachment_revisions_message
        ON discord_attachment_revisions(channel_id, message_id)
        """
    ]

    for sql in indexes:
        conn.execute(sql)



VERSION = "2.7.1-account-partial"


def _columns(conn, table):
    return {row[1] for row in conn.execute(
        f'PRAGMA table_info("{table}")'
    )}


def _add_column(conn, table, column, declaration):
    if column not in _columns(conn, table):
        conn.execute(
            f'ALTER TABLE "{table}" ADD COLUMN "{column}" {declaration}'
        )


def _source_candidates(conn, channel_folder):
    rows = conn.execute("""
        SELECT source_id, relative_path, imported_at
        FROM sources
        WHERE source_type = 'discord'
          AND relative_path IS NOT NULL
    """).fetchall()

    candidates = []
    for source_id, relative_path, imported_at in rows:
        try:
            parent_name = Path(relative_path).parent.name
        except Exception:
            continue
        if parent_name == channel_folder:
            candidates.append((source_id, relative_path, imported_at))

    return candidates


def _resolve_legacy_source(conn, channel_id, channel_folder):
    """
    旧DBからチャンネルの原資料を特定する。
    1) discord_messages.source_id が一意ならそれを採用
    2) 空チャンネル等はrelative_pathで候補を探す
    3) 旧版の重複候補は最も早い imported_at が一意の場合のみ採用
    """
    message_sources = {
        row[0] for row in conn.execute("""
            SELECT DISTINCT source_id
            FROM discord_messages
            WHERE channel_id = ?
        """, (channel_id,))
    }

    candidates = _source_candidates(conn, channel_folder)
    candidate_ids = {row[0] for row in candidates}

    if len(message_sources) > 1:
        raise RuntimeError(
            f"チャンネル {channel_id}: 投稿が複数の原資料IDを参照しています"
        )

    if message_sources:
        source_id = next(iter(message_sources))
        if source_id not in candidate_ids:
            raise RuntimeError(
                f"チャンネル {channel_id}: 投稿の原資料IDと相対パスが一致しません"
            )
        return source_id

    if not candidates:
        return None

    if len(candidates) == 1:
        return candidates[0][0]

    # 複数候補のうち imported_at が欠けているものは順序を証明できない。
    if any(not row[2] or not str(row[2]).strip() for row in candidates):
        raise RuntimeError(
            f"チャンネル {channel_id}: 原資料候補の登録日時が不足しており、自動判定できません"
        )

    # v2.6で作られた重複候補は、通常、旧レコードのimported_atが先行する。
    # 同時刻の候補が複数ある場合は推測せず停止する。
    ordered = sorted(
        candidates,
        key=lambda row: (row[2] or "")
    )
    earliest_time = ordered[0][2]
    earliest = [row for row in ordered if row[2] == earliest_time]

    if len(earliest) != 1:
        raise RuntimeError(
            f"チャンネル {channel_id}: 原資料候補が複数あり、自動判定できません"
        )

    return earliest[0][0]


def ensure_v27_tables(conn):
    # v2.6のテーブル作成・列追加も含め、v2.7移行全体を一括で保護する。
    # 呼び出し元が既にトランザクション中ならSAVEPOINTを使用する。
    owns_transaction = not conn.in_transaction
    savepoint_name = "ensure_v27_tables"
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute(f"SAVEPOINT {savepoint_name}")

    try:
        _ensure_legacy_discord_tables_without_commit(conn)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS discord_channel_sources (
                channel_id TEXT PRIMARY KEY,
                source_id INTEGER NOT NULL UNIQUE,
                mapped_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(channel_id)
                    REFERENCES discord_channels(channel_id),
                FOREIGN KEY(source_id)
                    REFERENCES sources(source_id)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS discord_import_snapshots (
                snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id TEXT NOT NULL,
                source_id INTEGER NOT NULL,
                snapshot_hash TEXT NOT NULL,
                imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                message_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'observed',
                FOREIGN KEY(channel_id)
                    REFERENCES discord_channels(channel_id),
                FOREIGN KEY(source_id)
                    REFERENCES sources(source_id)
            )
        """)

        _add_column(
            conn, "discord_messages",
            "last_seen_snapshot_id",
            "INTEGER REFERENCES discord_import_snapshots(snapshot_id)"
        )
        _add_column(
            conn, "discord_messages",
            "deleted_in_snapshot_id",
            "INTEGER REFERENCES discord_import_snapshots(snapshot_id)"
        )
        _add_column(
            conn, "discord_message_revisions",
            "changed_in_snapshot_id",
            "INTEGER REFERENCES discord_import_snapshots(snapshot_id)"
        )
        _add_column(
            conn, "discord_attachment_revisions",
            "changed_in_snapshot_id",
            "INTEGER REFERENCES discord_import_snapshots(snapshot_id)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS discord_attachment_items (
                item_id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                discord_attachment_id TEXT NOT NULL UNIQUE,
                url TEXT NOT NULL,
                first_seen_source_id INTEGER,
                last_seen_source_id INTEGER,
                first_seen_snapshot_id INTEGER,
                last_seen_snapshot_id INTEGER,
                legacy_attachment_id INTEGER,
                legacy_ordinal INTEGER,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(channel_id, message_id, ordinal),
                FOREIGN KEY(channel_id, message_id)
                    REFERENCES discord_messages(channel_id, message_id),
                FOREIGN KEY(first_seen_source_id) REFERENCES sources(source_id),
                FOREIGN KEY(last_seen_source_id) REFERENCES sources(source_id),
                FOREIGN KEY(first_seen_snapshot_id)
                    REFERENCES discord_import_snapshots(snapshot_id),
                FOREIGN KEY(last_seen_snapshot_id)
                    REFERENCES discord_import_snapshots(snapshot_id)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS discord_attachment_legacy_migrations (
                legacy_attachment_id INTEGER PRIMARY KEY,
                channel_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                legacy_ordinal INTEGER NOT NULL,
                original_url TEXT NOT NULL,
                parsed_count INTEGER NOT NULL,
                migrated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS discord_attachment_item_revisions (
                revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
                discord_attachment_id TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                action TEXT NOT NULL,
                old_url TEXT,
                new_url TEXT,
                changed_in_source_id INTEGER,
                changed_in_snapshot_id INTEGER,
                recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(changed_in_source_id) REFERENCES sources(source_id),
                FOREIGN KEY(changed_in_snapshot_id)
                    REFERENCES discord_import_snapshots(snapshot_id)
            )
        """)

        # 既存DBにも後方互換で順序変更履歴用の列を追加する。
        _add_column(
            conn, "discord_attachment_item_revisions",
            "old_ordinal", "INTEGER"
        )
        _add_column(
            conn, "discord_attachment_item_revisions",
            "new_ordinal", "INTEGER"
        )

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_discord_snapshots_channel
            ON discord_import_snapshots(channel_id, snapshot_id)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_discord_snapshots_hash
            ON discord_import_snapshots(channel_id, snapshot_hash)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_discord_attachment_items_message
            ON discord_attachment_items(channel_id, message_id, ordinal)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_discord_attachment_item_revisions
            ON discord_attachment_item_revisions(channel_id, message_id)
        """)

        # 旧添付レコードは原文のまま残し、添付1個ごとの新テーブルへ複製する。
        _migrate_legacy_attachments(conn)

        # 既存チャンネルを一度だけ対応付ける。既存レコードは変更・削除しない。
        channels = conn.execute("""
            SELECT channel_id, channel_folder
            FROM discord_channels
            WHERE channel_folder IS NOT NULL
        """).fetchall()

        for channel_id, channel_folder in channels:
            mapped = conn.execute("""
                SELECT source_id
                FROM discord_channel_sources
                WHERE channel_id = ?
            """, (channel_id,)).fetchone()

            if mapped:
                continue

            source_id = _resolve_legacy_source(
                conn, channel_id, channel_folder
            )
            if source_id is None:
                continue

            already_used = conn.execute("""
                SELECT channel_id
                FROM discord_channel_sources
                WHERE source_id = ?
            """, (source_id,)).fetchone()

            if already_used:
                raise RuntimeError(
                    f"原資料ID {source_id} が複数チャンネルに対応しています"
                )

            conn.execute("""
                INSERT INTO discord_channel_sources(channel_id, source_id)
                VALUES (?, ?)
            """, (channel_id, source_id))

        if owns_transaction:
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint_name}")
    except Exception:
        if owns_transaction:
            conn.rollback()
        else:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint_name}")
            conn.execute(f"RELEASE SAVEPOINT {savepoint_name}")
        raise



def _get_or_create_source(conn, channel_id, channel_dir, channel_data,
                          channel_raw, messages_raw, snapshot_hash):
    mapped = conn.execute("""
        SELECT source_id
        FROM discord_channel_sources
        WHERE channel_id = ?
    """, (channel_id,)).fetchone()

    if mapped:
        return mapped[0]

    channel_folder = channel_dir.name
    source_id = _resolve_legacy_source(
        conn, channel_id, channel_folder
    )

    if source_id is None:
        channel_name = channel_data.get("name")
        relative_path = (
            channel_dir.relative_to(base.ORIGINALS_DIR)
            / "messages.json"
        ).as_posix()

        # source_hashは論理原資料の重複判定には使わない。
        # スナップショットのハッシュは専用テーブルに保存する。
        cursor = conn.execute("""
            INSERT INTO sources (
                source_type, title, original_filename,
                source_hash, relative_path, byte_size
            )
            VALUES ('discord', ?, 'messages.json', NULL, ?, ?)
        """, (
            str(channel_name or channel_id),
            relative_path,
            len(channel_raw) + len(messages_raw),
        ))
        source_id = cursor.lastrowid

    conn.execute("""
        INSERT INTO discord_channel_sources(channel_id, source_id)
        VALUES (?, ?)
    """, (channel_id, source_id))

    return source_id


def _record_revision(conn, channel_id, message_id, source_id,
                     snapshot_id, revision_type, old):
    conn.execute("""
        INSERT INTO discord_message_revisions (
            channel_id, message_id, changed_in_source_id,
            revision_type, old_occurred_at, old_contents,
            old_passage_id, old_source_id, changed_in_snapshot_id
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        channel_id, message_id, source_id, revision_type,
        old[0], old[1], old[2], old[3], snapshot_id
    ))


def _attachment_urls(value):
    """Markdownリンクと通常URLを、原文中の出現順で抽出する。"""
    if value is None or value == "":
        return []
    if isinstance(value, dict):
        value = value.get("url") or value.get("URL") or ""
    if not isinstance(value, (str, list)):
        raise ValueError("Attachmentsの形式が不正です")

    values = value if isinstance(value, list) else [value]
    urls = []
    # Markdownリンクを先に一まとまりで認識し、表示文字列内のURLを重複取得しない。
    pattern = re.compile(r"\[[^\]]*\]\((https?://[^)\s]+)\)|https?://[^\s<>()]+")

    for item in values:
        if isinstance(item, dict):
            item = item.get("url") or item.get("URL") or ""
        if not isinstance(item, str):
            raise ValueError("添付情報が文字列またはURL項目ではありません")
        for match in pattern.finditer(item):
            url = match.group(1) if match.group(1) is not None else match.group(0)
            url = url.strip().rstrip(".,;]")
            url = url.replace(r"\&", "&").replace("&amp;", "&")
            if url and url not in urls:
                urls.append(url)
    return urls

def _discord_attachment_id(url):
    """Discord CDN URLの /attachments/{channel}/{attachment}/... からIDを得る。"""
    try:
        parsed = urlsplit(url)
        parts = [part for part in parsed.path.split("/") if part]
    except Exception:
        return None

    if (parsed.scheme in ("http", "https") and parsed.netloc
            and len(parts) >= 3 and parts[0] == "attachments"
            and parts[1].isdigit() and parts[2].isdigit()):
        return parts[2]
    return None


def _normalize_attachments(item):
    urls = _attachment_urls(item.get("Attachments"))
    result = []
    seen = {}

    for url in urls:
        attachment_id = _discord_attachment_id(url)
        if not attachment_id:
            raise ValueError(
                f"Discord添付IDをURLから取得できません: {url[:180]}"
            )
        if attachment_id in seen:
            old_url = seen[attachment_id]
            if old_url != url:
                raise ValueError(
                    f"同じDiscord添付IDに異なるURLがあります: {attachment_id}"
                )
            continue
        seen[attachment_id] = url
        result.append({"discord_attachment_id": attachment_id, "url": url})

    return result


def _migrate_legacy_attachments(conn):
    """旧テーブルを変更せず、URLを添付単位の新テーブルへ一度だけ移行する。"""
    rows = conn.execute("""
        SELECT attachment_id, channel_id, message_id, ordinal, url
        FROM discord_attachments
        ORDER BY channel_id, message_id, ordinal, attachment_id
    """).fetchall()

    archived_count = conn.execute(
        "SELECT COUNT(*) FROM discord_attachment_legacy_migrations"
    ).fetchone()[0]

    if archived_count:
        if archived_count != len(rows):
            raise RuntimeError(
                "旧添付の移行記録が不完全です。自動再移行せず停止しました"
            )
        expected = conn.execute("""
            SELECT COALESCE(SUM(parsed_count), 0)
            FROM discord_attachment_legacy_migrations
        """).fetchone()[0]
        migrated_items = conn.execute("""
            SELECT COUNT(*) FROM discord_attachment_items
            WHERE legacy_attachment_id IS NOT NULL
        """).fetchone()[0]
        if expected != migrated_items:
            raise RuntimeError(
                "旧添付の移行件数と新テーブル件数が一致しません"
            )
        for legacy_id, _channel, _message, _ordinal, raw in rows:
            archived = conn.execute("""
                SELECT original_url FROM discord_attachment_legacy_migrations
                WHERE legacy_attachment_id = ?
            """, (legacy_id,)).fetchone()
            if not archived or archived[0] != raw:
                raise RuntimeError(
                    f"旧添付原文が移行記録と一致しません: attachment_id={legacy_id}"
                )
        return

    if not rows:
        # 既存添付がゼロ件でも、新形式で取り込んだ添付を妨げない。
        return

    plans = []
    seen_ids = {}
    next_ordinals = {}
    for legacy_id, channel_id, message_id, old_ordinal, raw in rows:
        if not isinstance(raw, str) or not raw:
            raise RuntimeError(
                f"旧添付URLが空または文字列ではありません: attachment_id={legacy_id}"
            )
        urls = _attachment_urls(raw)
        if not urls:
            raise RuntimeError(
                f"旧添付URLを抽出できません: attachment_id={legacy_id}"
            )
        message_key = (channel_id, message_id)
        ordinal = next_ordinals.get(message_key, 1)
        source_row = conn.execute("""
            SELECT source_id FROM discord_messages
            WHERE channel_id = ? AND message_id = ?
        """, (channel_id, message_id)).fetchone()
        if source_row is None:
            raise RuntimeError(
                f"旧添付に対応するDiscord投稿がありません: {channel_id}/{message_id}"
            )
        legacy_source_id = source_row[0]
        parsed = []
        local_ids = set()
        for url in urls:
            attachment_id = _discord_attachment_id(url)
            if not attachment_id:
                raise RuntimeError(
                    f"旧添付URLからDiscord添付IDを取得できません: attachment_id={legacy_id}"
                )
            if attachment_id in local_ids or attachment_id in seen_ids:
                previous = seen_ids.get(attachment_id, legacy_id)
                raise RuntimeError(
                    f"旧添付IDが重複しています: {attachment_id} "
                    f"(attachment_id={previous}, {legacy_id})"
                )
            local_ids.add(attachment_id)
            seen_ids[attachment_id] = legacy_id
            parsed.append((ordinal, attachment_id, url))
            ordinal += 1
        next_ordinals[message_key] = ordinal
        plans.append((legacy_id, channel_id, message_id, old_ordinal, raw,
                      legacy_source_id, parsed))

    # 事前検証がすべて通った後にだけ書き込む。呼び出し元のトランザクション内で実行。
    for legacy_id, channel_id, message_id, old_ordinal, raw, legacy_source_id, parsed in plans:
        conn.execute("""
            INSERT INTO discord_attachment_legacy_migrations(
                legacy_attachment_id, channel_id, message_id,
                legacy_ordinal, original_url, parsed_count
            ) VALUES (?, ?, ?, ?, ?, ?)
        """, (legacy_id, channel_id, message_id, old_ordinal, raw, len(parsed)))

        for ordinal, attachment_id, url in parsed:
            conn.execute("""
                INSERT INTO discord_attachment_items(
                    channel_id, message_id, ordinal, discord_attachment_id,
                    url, first_seen_source_id, last_seen_source_id,
                    legacy_attachment_id, legacy_ordinal
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                channel_id, message_id, ordinal, attachment_id,
                url, legacy_source_id, legacy_source_id,
                legacy_id, old_ordinal
            ))


def _reconcile_attachments(conn, channel_id, message_id,
                           source_id, snapshot_id, new_attachments):
    """添付IDで照合し、URL変更・順序変更を別々に履歴保存する。

    エクスポートにない既存添付は削除せず、確認済み添付の後ろに
    既存順を保って残す。ordinalの一意制約を守るため、更新中は
    既存行を一時的な負数へ退避してから最終順を設定する。
    """
    rows = conn.execute("""
        SELECT item_id, ordinal, url, discord_attachment_id
        FROM discord_attachment_items
        WHERE channel_id = ? AND message_id = ?
        ORDER BY ordinal
    """, (channel_id, message_id)).fetchall()

    old_by_id = {}
    for item_id, ordinal, url, stable_id in rows:
        if not stable_id or stable_id in old_by_id:
            raise RuntimeError(
                f"新添付テーブルのDiscord添付IDが空または重複しています: {channel_id}/{message_id}"
            )
        if not isinstance(ordinal, int) or ordinal < 1:
            raise RuntimeError(
                f"添付ordinalが不正です: {channel_id}/{message_id}/{stable_id}"
            )
        old_by_id[stable_id] = {
            "item_id": item_id, "ordinal": ordinal, "url": url
        }

    counts = {
        "attachments_added": 0,
        "attachments_changed": 0,
        "attachments_reordered": 0,
        "attachments_removed": 0,
    }

    incoming = []
    seen_new = set()
    for item in new_attachments:
        url = item["url"]
        stable_id = item["discord_attachment_id"]
        if not stable_id:
            raise RuntimeError("Discord添付IDがない添付を登録しようとしました")
        if stable_id in seen_new:
            continue
        seen_new.add(stable_id)
        incoming.append((stable_id, url))

    # 現在のエクスポートに存在する添付を先に並べ、
    # 見えなくなった添付は過去の相対順を保って後ろに残す。
    final_ids = [stable_id for stable_id, _url in incoming]
    final_ids.extend(
        stable_id for stable_id, old in sorted(
            old_by_id.items(), key=lambda pair: pair[1]["ordinal"]
        ) if stable_id not in seen_new
    )
    desired_ordinal = {
        stable_id: index
        for index, stable_id in enumerate(final_ids, start=1)
    }

    # UNIQUE(channel_id, message_id, ordinal)との一時衝突を避ける。
    # item_idは一意の正数なので、-item_idも行ごとに一意になる。
    if rows:
        conn.execute("""
            UPDATE discord_attachment_items
            SET ordinal = -item_id
            WHERE channel_id = ? AND message_id = ?
        """, (channel_id, message_id))

    for stable_id, url in incoming:
        old = old_by_id.get(stable_id)
        new_ordinal = desired_ordinal[stable_id]

        if old is None:
            conn.execute("""
                INSERT INTO discord_attachment_items(
                    channel_id, message_id, ordinal, discord_attachment_id,
                    url, first_seen_source_id, last_seen_source_id,
                    first_seen_snapshot_id, last_seen_snapshot_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                channel_id, message_id, new_ordinal, stable_id, url,
                source_id, source_id, snapshot_id, snapshot_id
            ))
            conn.execute("""
                INSERT INTO discord_attachment_item_revisions(
                    discord_attachment_id, channel_id, message_id,
                    action, old_url, new_url, old_ordinal, new_ordinal,
                    changed_in_source_id, changed_in_snapshot_id
                ) VALUES (?, ?, ?, 'add', NULL, ?, NULL, ?, ?, ?)
            """, (
                stable_id, channel_id, message_id, url, new_ordinal,
                source_id, snapshot_id
            ))
            counts["attachments_added"] += 1
            continue

        old_ordinal = old["ordinal"]
        if old["url"] != url:
            conn.execute("""
                INSERT INTO discord_attachment_item_revisions(
                    discord_attachment_id, channel_id, message_id,
                    action, old_url, new_url, changed_in_source_id,
                    changed_in_snapshot_id
                ) VALUES (?, ?, ?, 'change', ?, ?, ?, ?)
            """, (
                stable_id, channel_id, message_id, old["url"], url,
                source_id, snapshot_id
            ))
            counts["attachments_changed"] += 1

        if old_ordinal != new_ordinal:
            conn.execute("""
                INSERT INTO discord_attachment_item_revisions(
                    discord_attachment_id, channel_id, message_id,
                    action, old_ordinal, new_ordinal,
                    changed_in_source_id, changed_in_snapshot_id
                ) VALUES (?, ?, ?, 'reorder', ?, ?, ?, ?)
            """, (
                stable_id, channel_id, message_id, old_ordinal,
                new_ordinal, source_id, snapshot_id
            ))
            counts["attachments_reordered"] += 1

        conn.execute("""
            UPDATE discord_attachment_items
            SET ordinal = ?, url = ?, last_seen_source_id = ?,
                last_seen_snapshot_id = ?, updated_at = CURRENT_TIMESTAMP
            WHERE item_id = ?
        """, (
            new_ordinal, url, source_id, snapshot_id, old["item_id"]
        ))

    # 今回のエクスポートにない添付も削除せず、
    # 既存の相対順を保った位置で保持する。
    for stable_id, old in old_by_id.items():
        if stable_id in seen_new:
            continue
        new_ordinal = desired_ordinal[stable_id]
        old_ordinal = old["ordinal"]
        if old_ordinal != new_ordinal:
            conn.execute("""
                INSERT INTO discord_attachment_item_revisions(
                    discord_attachment_id, channel_id, message_id,
                    action, old_ordinal, new_ordinal,
                    changed_in_source_id, changed_in_snapshot_id
                ) VALUES (?, ?, ?, 'reorder', ?, ?, ?, ?)
            """, (
                stable_id, channel_id, message_id, old_ordinal,
                new_ordinal, source_id, snapshot_id
            ))
            counts["attachments_reordered"] += 1
        conn.execute("""
            UPDATE discord_attachment_items
            SET ordinal = ?
            WHERE item_id = ?
        """, (new_ordinal, old["item_id"]))

    return counts

def import_discord_channel_v27(conn, channel_dir, allow_count_decrease=False, channel_index=None):
    channel_path = channel_dir / "channel.json"
    messages_path = channel_dir / "messages.json"

    if not channel_path.is_file() or not messages_path.is_file():
        return "EMPTY", {}

    channel_data, channel_raw = base.read_json_file(channel_path)
    messages_data, messages_raw = base.read_json_file(messages_path)

    if not isinstance(channel_data, dict):
        raise ValueError("channel.jsonの最上位はオブジェクトである必要があります")

    messages = base.normalize_discord_messages(messages_data)

    folder_match = re.fullmatch(r"c(\d+)", channel_dir.name)
    folder_id = folder_match.group(1) if folder_match else None
    channel_id = channel_data.get("id")
    if channel_id is not None and folder_id is not None:
        if str(channel_id) != folder_id:
            raise ValueError(
                f"チャンネルID不一致: フォルダー={folder_id}, channel.json={channel_id}"
            )
    if channel_id is None:
        channel_id = folder_id
    if channel_id is None:
        raise ValueError("チャンネルIDがありません")
    channel_id = str(channel_id)

    # DB反映前に投稿・添付を全件検証し、正規化済みの取り込み計画を作る。
    prepared_messages = []
    for index, item in enumerate(messages, start=1):
        message_id = str(item["ID"]).strip()
        if not message_id:
            raise ValueError(f"{index}番目の投稿IDが空です")

        timestamp = item.get("Timestamp")
        timestamp_value = (
            str(timestamp).strip()
            if timestamp is not None and str(timestamp).strip()
            else None
        )

        contents = item.get("Contents")
        if contents is None:
            contents = ""
        elif not isinstance(contents, str):
            contents = str(contents)

        prepared_messages.append({
            "message_id": message_id,
            "timestamp": timestamp_value,
            "contents": contents,
            "attachments": _normalize_attachments(item),
        })

    # アカウント限定エクスポートでは、投稿0件のチャンネルは
    # 「対象アカウントの投稿がない」と扱い、DBに触れずにスキップする。
    if not prepared_messages:
        return "EMPTY", {}

    # 完全エクスポートでは件数減少を既定で停止する。
    # 今回のアカウント限定エクスポートでは呼び出し元が明示的に許可する。
    # 明示的に確認した場合だけ allow_count_decrease=True で続行できる。
    latest_count = conn.execute("""
        SELECT message_count
        FROM discord_import_snapshots
        WHERE channel_id = ?
        ORDER BY snapshot_id DESC
        LIMIT 1
    """, (channel_id,)).fetchone()
    if latest_count is not None:
        comparison_count = int(latest_count[0])
    else:
        comparison_count = conn.execute(
            "SELECT COUNT(*) FROM discord_messages WHERE channel_id = ?",
            (channel_id,)
        ).fetchone()[0]

    if len(prepared_messages) < comparison_count and not allow_count_decrease:
        decrease = comparison_count - len(prepared_messages)
        raise RuntimeError(
            f"チャンネル {channel_id}: 投稿件数が {comparison_count} 件から "
            f"{len(prepared_messages)} 件へ減少しています（{decrease}件減）。"
            "エクスポート欠落の可能性があるためDB反映前に停止しました。"
            "内容を確認し、意図的な件数減少と確認できた場合のみ "
            "allow_count_decrease=True を明示してください。"
        )

    channel_name = channel_data.get("name") or (
        channel_index.get(channel_id) if channel_index else None
    )
    # DM/GROUP_DMではchannel.jsonにnameがないため、index.jsonの表示名を補う。
    if channel_name is not None:
        channel_data = dict(channel_data)
        channel_data["name"] = channel_name
    channel_type = channel_data.get("type")
    guild_id, guild_name = base.get_guild_fields(
        channel_data.get("guild")
    )
    channel_value = (
        str(channel_name).strip()
        if channel_name is not None and str(channel_name).strip()
        else None
    )

    snapshot_hash = base.calculate_hash(
        b"BLESSINGWORLD_DISCORD_V1\0"
        + len(channel_raw).to_bytes(8, "big")
        + channel_raw
        + messages_raw
    )

    relative_path = (
        channel_dir.relative_to(base.ORIGINALS_DIR)
        / "messages.json"
    ).as_posix()

    # 同一内容の連続取り込みだけをスキップする。
    latest = conn.execute("""
        SELECT snapshot_hash
        FROM discord_import_snapshots
        WHERE channel_id = ?
        ORDER BY snapshot_id DESC
        LIMIT 1
    """, (channel_id,)).fetchone()

    if latest and latest[0] == snapshot_hash:
        return "SKIP", {}

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""
            INSERT INTO discord_channels(
                channel_id, channel_type, channel_name,
                guild_id, guild_name, channel_folder, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(channel_id) DO UPDATE SET
                channel_type = COALESCE(excluded.channel_type, discord_channels.channel_type),
                channel_name = COALESCE(excluded.channel_name, discord_channels.channel_name),
                guild_id = COALESCE(excluded.guild_id, discord_channels.guild_id),
                guild_name = COALESCE(excluded.guild_name, discord_channels.guild_name),
                channel_folder = excluded.channel_folder,
                updated_at = CURRENT_TIMESTAMP
        """, (
            channel_id,
            str(channel_type) if channel_type is not None else None,
            str(channel_name) if channel_name is not None else None,
            guild_id, guild_name, channel_dir.name
        ))

        source_id = _get_or_create_source(
            conn, channel_id, channel_dir, channel_data,
            channel_raw, messages_raw, snapshot_hash
        )

        cursor = conn.execute("""
            INSERT INTO discord_import_snapshots(
                channel_id, source_id, snapshot_hash,
                message_count, status
            )
            VALUES (?, ?, ?, ?, 'observed')
        """, (channel_id, source_id, snapshot_hash, len(messages)))
        snapshot_id = cursor.lastrowid

        stats = {
            "messages_added": 0,
            "messages_edited": 0,
            "messages_restored": 0,
            "messages_deleted": 0,
            "attachments_added": 0,
            "attachments_changed": 0,
            "attachments_reordered": 0,
            "attachments_removed": 0,
        }

        next_sequence = conn.execute("""
            SELECT COALESCE(MAX(sequence_no), 0) + 1
            FROM passages WHERE source_id = ?
        """, (source_id,)).fetchone()[0]

        for item in prepared_messages:
            message_id = item["message_id"]
            timestamp_value = item["timestamp"]
            contents = item["contents"]
            attachment_urls = item["attachments"]

            old = conn.execute("""
                SELECT occurred_at, contents, passage_id,
                       source_id, is_deleted
                FROM discord_messages
                WHERE channel_id = ? AND message_id = ?
            """, (channel_id, message_id)).fetchone()

            if old is None:
                passage_id = base.insert_discord_passage(
                    conn, source_id, next_sequence, contents,
                    channel_value, timestamp_value
                )
                if passage_id is not None:
                    next_sequence += 1

                conn.execute("""
                    INSERT INTO discord_messages(
                        channel_id, message_id, occurred_at, contents,
                        passage_id, source_id, last_seen_source_id,
                        is_deleted, deleted_in_source_id,
                        last_seen_snapshot_id, deleted_in_snapshot_id
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, NULL)
                """, (
                    channel_id, message_id, timestamp_value, contents,
                    passage_id, source_id, source_id, snapshot_id
                ))
                stats["messages_added"] += 1

            else:
                old_timestamp, old_contents, old_passage_id, old_source_id, was_deleted = old
                old_contents = old_contents or ""

                changed = (
                    old_timestamp != timestamp_value
                    or old_contents != contents
                )
                source_changed = old_source_id != source_id

                if changed or source_changed:
                    _record_revision(
                        conn, channel_id, message_id, source_id,
                        snapshot_id,
                        "edit" if changed else "source_changed",
                        (old_timestamp, old_contents,
                         old_passage_id, old_source_id)
                    )

                if changed:

                    new_passage_id = base.insert_discord_passage(
                        conn, source_id, next_sequence, contents,
                        channel_value, timestamp_value
                    )
                    if new_passage_id is not None:
                        next_sequence += 1

                    conn.execute("""
                        UPDATE discord_messages
                        SET occurred_at = ?, contents = ?, passage_id = ?
                        WHERE channel_id = ? AND message_id = ?
                    """, (
                        timestamp_value, contents, new_passage_id,
                        channel_id, message_id
                    ))
                    stats["messages_edited"] += 1

                if was_deleted:
                    _record_revision(
                        conn, channel_id, message_id, source_id,
                        snapshot_id, "restored",
                        (old_timestamp, old_contents,
                         old_passage_id, old_source_id)
                    )
                    stats["messages_restored"] += 1

                conn.execute("""
                    UPDATE discord_messages
                    SET source_id = ?,
                        last_seen_source_id = ?,
                        last_seen_snapshot_id = ?,
                        is_deleted = 0,
                        deleted_in_source_id = NULL,
                        deleted_in_snapshot_id = NULL
                    WHERE channel_id = ? AND message_id = ?
                """, (
                    source_id, source_id, snapshot_id,
                    channel_id, message_id
                ))

            attachment_stats = _reconcile_attachments(
                conn, channel_id, message_id,
                source_id, snapshot_id, attachment_urls
            )
            for key, value in attachment_stats.items():
                stats[key] += value

        # 投稿一覧から見えなくなっただけでは削除と判定しない。
        # 削除の確定は、別途根拠を確認した明示的な操作でのみ行う。

        conn.commit()
        return "OK", stats

    except Exception:
        conn.rollback()
        raise


def _load_channel_index(channel_dirs):
    """今回のMessages/index.jsonを検証してチャンネル表示名を取得する。"""
    if not channel_dirs:
        return {}

    parents = {path.parent for path in channel_dirs}
    if len(parents) != 1:
        raise RuntimeError("チャンネルフォルダーの親ディレクトリーが統一されていません")

    index_path = next(iter(parents)) / "index.json"
    if not index_path.is_file():
        raise FileNotFoundError(f"index.jsonがありません: {index_path}")

    index_data, _raw = base.read_json_file(index_path)
    if not isinstance(index_data, dict):
        raise ValueError("index.jsonの最上位はオブジェクトである必要があります")

    index = {}
    for key, value in index_data.items():
        channel_id = str(key)
        if not isinstance(value, str):
            raise ValueError(f"index.jsonのチャンネル名が文字列ではありません: {channel_id}")
        index[channel_id] = value

    folder_ids = set()
    for path in channel_dirs:
        match = re.fullmatch(r"c(\d+)", path.name)
        if not match:
            raise ValueError(f"チャンネルフォルダー名が不正です: {path.name}")
        folder_ids.add(match.group(1))

    if folder_ids != set(index):
        missing = sorted(folder_ids - set(index))
        extra = sorted(set(index) - folder_ids)
        raise RuntimeError(
            f"index.jsonとチャンネルフォルダーが一致しません: "
            f"index欠落={len(missing)}件、index余分={len(extra)}件"
        )

    return index


def main():
    """Discord専用の安全な取り込み入口。通常ファイルは処理しない。"""

    print(f"\\n BLESSINGWORLD - LEGACY - DISCORD IMPORTER v{VERSION}\\n")
    print(f"使用DB: {base.DATABASE_PATH}")
    print(f"原本フォルダー: {base.ORIGINALS_DIR}\\n")

    if not base.DATABASE_PATH.exists():
        raise FileNotFoundError(
            f"データベースがありません: {base.DATABASE_PATH}"
        )

    if not base.ORIGINALS_DIR.exists():
        raise FileNotFoundError(
            f"原本フォルダーがありません: {base.ORIGINALS_DIR}"
        )

    conn = base.connect_database()

    log_lines = []
    success = 0
    skipped = 0
    empty = 0
    errors = 0

    totals = {
        "messages_added": 0,
        "messages_edited": 0,
        "messages_restored": 0,
        "messages_deleted": 0,
        "attachments_added": 0,
        "attachments_changed": 0,
        "attachments_reordered": 0,
        "attachments_removed": 0,
    }

    try:
        base.validate_database(conn)
        ensure_v27_tables(conn)

        channel_dirs = base.discover_discord_channel_dirs()
        channel_index = _load_channel_index(channel_dirs)

        print(f"Discordチャンネル数: {len(channel_dirs)}\\n")
        print("取り込みモード: 特定アカウントの部分エクスポート（不在投稿は削除しない）\\n")
        log_lines.append(
            f"Discordチャンネル数: {len(channel_dirs)}"
        )
        log_lines.append(
            "取り込みモード: 特定アカウントの部分エクスポート"
        )

        for channel_dir in channel_dirs:
            relative = channel_dir.relative_to(
                base.ORIGINALS_DIR
            ).as_posix()

            try:
                result, stats = import_discord_channel_v27(
                    conn,
                    channel_dir,
                    allow_count_decrease=True,
                    channel_index=channel_index,
                )

                if result == "SKIP":
                    skipped += 1
                    message = f"[DISCORD SKIP] {relative}"

                elif result == "EMPTY":
                    empty += 1
                    message = f"[DISCORD EMPTY] {relative}"

                else:
                    success += 1

                    for key in totals:
                        totals[key] += stats.get(key, 0)

                    message = (
                        f"[DISCORD OK] {relative} "
                        f"(新規 {stats.get('messages_added', 0)}, "
                        f"編集 {stats.get('messages_edited', 0)}, "
                        f"復元 {stats.get('messages_restored', 0)}, "
                        f"削除 {stats.get('messages_deleted', 0)})"
                    )

                print(message)
                log_lines.append(message)

            except Exception as error:
                errors += 1
                message = f"[DISCORD ERROR] {relative}: {error}"

                print(message)
                log_lines.append(message)
                log_lines.append(traceback.format_exc())

    finally:
        conn.close()

    print()
    print("====================================")
    print(" DISCORD IMPORT SUMMARY")
    print("====================================")
    print(f"成功: {success}")
    print(f"スキップ: {skipped}")
    print(f"空データ: {empty}")
    print(f"エラー: {errors}")

    log_lines.extend([
        "",
        f"成功: {success}",
        f"スキップ: {skipped}",
        f"空データ: {empty}",
        f"エラー: {errors}",
    ])

    for key, value in totals.items():
        print(f"{key}: {value}")
        log_lines.append(f"{key}: {value}")

    print("====================================")

    log_path = base.save_log(log_lines)
    print(f"\\nログ保存先: {log_path}")


if __name__ == "__main__":
    main()
