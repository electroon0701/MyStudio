
from pathlib import Path
import sqlite3
import hashlib
import json
import re
import traceback
import os
from datetime import datetime

from charset_normalizer import from_bytes
from sudachipy import tokenizer, dictionary
from docx import Document
import pymupdf


# ==========================================
# BLESSINGWORLD - LEGACY -
# LEGACY IMPORTER v2.6
# ==========================================

import config

BASE_DIR = config.BASE_DIR
ORIGINALS_DIR = config.ORIGINALS_DIR
DATABASE_PATH = config.DATABASE_PATH
LOG_DIR = config.LOG_DIR

MAX_CHARS = 1200

SUPPORTED_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".docx", ".pdf"
}

TOKENIZER = dictionary.Dictionary().create()
SPLIT_MODE = tokenizer.Tokenizer.SplitMode.A


# ==========================================
# 1. 基本処理
# ==========================================

def calculate_hash(data):
    return hashlib.sha256(data).hexdigest()


def decode_file(data):
    result = from_bytes(data).best()

    if result is None:
        raise ValueError("文字コードを判定できません")

    text = str(result)

    if "\x00" in text:
        raise ValueError("テキストファイルとして読み込めないデータです")

    return text


def tokenize_text(text):
    tokens = []

    excluded_pos = {
        "助詞", "助動詞", "補助記号", "記号"
    }

    for morpheme in TOKENIZER.tokenize(text, SPLIT_MODE):
        pos = morpheme.part_of_speech()[0]

        if pos in excluded_pos:
            continue

        word = morpheme.normalized_form().strip()

        if word:
            tokens.append(word)

    return " ".join(tokens)


# ==========================================
# 2. 文書の分割
# ==========================================

def split_long_paragraph(paragraph):
    paragraph = paragraph.strip()

    if not paragraph:
        return []

    if len(paragraph) <= MAX_CHARS:
        return [paragraph]

    sentences = re.split(r"(?<=[。！？!?])", paragraph)

    chunks = []
    current = ""

    for sentence in sentences:
        sentence = sentence.strip()

        if not sentence:
            continue

        if len(current) + len(sentence) > MAX_CHARS:
            if current:
                chunks.append(current)

            if len(sentence) > MAX_CHARS:
                for i in range(0, len(sentence), MAX_CHARS):
                    chunks.append(sentence[i:i + MAX_CHARS])
                current = ""
            else:
                current = sentence
        else:
            current += sentence

    if current:
        chunks.append(current)

    return chunks


def split_document(paragraphs):
    passages = []

    for paragraph in paragraphs:
        if paragraph:
            passages.extend(split_long_paragraph(paragraph))

    return passages


# ==========================================
# 3. ファイル形式別の文章抽出
# ==========================================

def extract_txt(path):
    return decode_file(path.read_bytes()).splitlines()


def extract_docx(path):
    document = Document(str(path))
    paragraphs = []

    for paragraph in document.paragraphs:
        text = paragraph.text.strip()

        if text:
            paragraphs.append(text)

    for table in document.tables:
        for row in table.rows:
            cells = []

            for cell in row.cells:
                cell_text = " ".join(
                    p.text.strip()
                    for p in cell.paragraphs
                    if p.text.strip()
                )

                if cell_text:
                    cells.append(cell_text)

            if cells:
                paragraphs.append(" | ".join(cells))

    return paragraphs


def extract_pdf(path):
    paragraphs = []

    with pymupdf.open(str(path)) as document:
        if document.is_encrypted:
            raise ValueError("暗号化されたPDFは読み取れません")

        for page_number, page in enumerate(document, start=1):
            text = page.get_text("text")

            if not text or not text.strip():
                continue

            if text.count("\ufffd") >= 3:
                raise ValueError(
                    f"PDFの文字化けを検出しました: {page_number}ページ"
                )

            paragraphs.append(
                f"【PDFページ {page_number}】\n{text.strip()}"
            )

    return paragraphs


def extract_file(path):
    extension = path.suffix.lower()

    if extension in {".txt", ".md", ".markdown"}:
        return extract_txt(path)

    if extension == ".docx":
        return extract_docx(path)

    if extension == ".pdf":
        return extract_pdf(path)

    raise ValueError(f"未対応のファイル形式です: {extension}")


# ==========================================
# 4. データベース接続と検証
# ==========================================

def connect_database():
    return config.connect_database(readonly=False)


def validate_database(conn):
    required_columns = {
        "sources": {
            "source_id", "source_type", "title",
            "original_filename", "source_hash",
            "relative_path", "byte_size"
        },
        "passages": {
            "passage_id", "source_id", "sequence_no",
            "content", "channel", "occurred_at"
        },
        "passages_ja_fts": {
            "tokens", "passage_id"
        }
    }

    for table, expected in required_columns.items():
        rows = conn.execute(
            f'PRAGMA table_info("{table}")'
        ).fetchall()

        actual = {row[1] for row in rows}
        missing = expected - actual

        if missing:
            raise RuntimeError(
                f"{table} に必要なカラムがありません: "
                f"{', '.join(sorted(missing))}"
            )

    for table in ("passages_fts", "passages_ja_fts"):
        conn.execute(f"SELECT * FROM {table} LIMIT 0")

    print("[CHECK] データベース構造: OK")


# ==========================================
# 5. 日本語インデックスの整合性
# ==========================================

def repair_missing_indexes(conn):
    conn.execute("BEGIN IMMEDIATE")

    try:
        duplicate = conn.execute("""
            SELECT passage_id, COUNT(*)
            FROM passages_ja_fts
            GROUP BY passage_id
            HAVING COUNT(*) > 1
            LIMIT 1
        """).fetchone()

        if duplicate:
            raise RuntimeError(
                f"日本語検索インデックスに重複があります: {duplicate[0]}"
            )

        # 存在しないpassageを指すFTS行も検出
        orphan = conn.execute("""
            SELECT f.passage_id
            FROM passages_ja_fts f
            LEFT JOIN passages p
                ON p.passage_id = f.passage_id
            WHERE p.passage_id IS NULL
            LIMIT 1
        """).fetchone()

        if orphan:
            raise RuntimeError(
                f"孤立した日本語検索インデックスがあります: {orphan[0]}"
            )

        missing_rows = conn.execute("""
            SELECT p.passage_id, p.content
            FROM passages p
            WHERE NOT EXISTS (
                SELECT 1
                FROM passages_ja_fts f
                WHERE f.passage_id = p.passage_id
            )
            ORDER BY p.passage_id
        """).fetchall()

        repaired = 0

        for passage_id, content in missing_rows:
            conn.execute("""
                INSERT INTO passages_ja_fts(tokens, passage_id)
                VALUES (?, ?)
            """, (
                tokenize_text(content),
                passage_id
            ))

            repaired += 1

        conn.commit()
        return repaired

    except Exception:
        conn.rollback()
        raise


# ==========================================
# 6. ファイルの安全確認
# ==========================================

def contains_symlink(path):
    current = path

    while current != ORIGINALS_DIR:
        if current.is_symlink():
            return True

        current = current.parent

    return False


def is_duplicate(conn, file_hash):
    return conn.execute("""
        SELECT 1
        FROM sources
        WHERE source_hash = ?
        LIMIT 1
    """, (file_hash,)).fetchone() is not None


# ==========================================
# 7. 通常ファイルの取り込み
# ==========================================

def import_file(conn, path):
    if contains_symlink(path):
        raise ValueError("シンボリックリンクを含むパスです")

    if not path.is_file():
        return "EMPTY"

    data = path.read_bytes()

    if not data:
        return "EMPTY"

    file_hash = calculate_hash(data)

    relative_path = path.relative_to(
        ORIGINALS_DIR
    ).as_posix()

    if is_duplicate(conn, file_hash):
        return "SKIP"

    passages = split_document(extract_file(path))

    if not passages:
        return "EMPTY"

    extension = path.suffix.lower()

    source_types = {
        ".txt": "txt",
        ".md": "markdown",
        ".markdown": "markdown",
        ".docx": "docx",
        ".pdf": "pdf",
    }

    source_type = source_types.get(extension)

    if source_type is None:
        raise ValueError("未対応のファイル形式です")

    conn.execute("BEGIN IMMEDIATE")

    try:
        cursor = conn.execute("""
            INSERT INTO sources (
                source_type,
                title,
                original_filename,
                source_hash,
                relative_path,
                byte_size
            )
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            source_type,
            path.stem,
            path.name,
            file_hash,
            relative_path,
            len(data)
        ))

        source_id = cursor.lastrowid

        for sequence_no, content in enumerate(passages, start=1):
            cursor = conn.execute("""
                INSERT INTO passages (
                    source_id,
                    sequence_no,
                    content
                )
                VALUES (?, ?, ?)
            """, (
                source_id,
                sequence_no,
                content
            ))

            conn.execute("""
                INSERT INTO passages_ja_fts(tokens, passage_id)
                VALUES (?, ?)
            """, (
                tokenize_text(content),
                cursor.lastrowid
            ))

        conn.commit()
        return "OK"

    except Exception:
        conn.rollback()
        raise


# ==========================================
# 8. ログ保存
# ==========================================

def save_log(lines):
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    log_path = LOG_DIR / f"import_{timestamp}.log"

    log_path.write_text(
        "\n".join(lines),
        encoding="utf-8"
    )

    return log_path


# ==========================================
# 9. Discordデータ構造
# ==========================================

def ensure_discord_tables(conn):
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

    conn.commit()


# ==========================================
# 10. Discord JSON処理
# ==========================================

def read_json_file(path):
    raw = path.read_bytes()

    if not raw:
        raise ValueError(f"JSONファイルが空です: {path.name}")

    try:
        value = json.loads(raw.decode("utf-8-sig"))

    except UnicodeDecodeError as error:
        raise ValueError(
            f"JSONがUTF-8ではありません: {path.name}"
        ) from error

    except json.JSONDecodeError as error:
        raise ValueError(
            f"JSONの形式が正しくありません: {path.name} "
            f"(行 {error.lineno}, 列 {error.colno})"
        ) from error

    return value, raw


def get_guild_fields(guild):
    if isinstance(guild, dict):
        guild_id = guild.get("id")
        guild_name = guild.get("name")

    elif isinstance(guild, str):
        guild_id = None
        guild_name = guild

    else:
        guild_id = None
        guild_name = None

    return (
        str(guild_id) if guild_id is not None else None,
        str(guild_name) if guild_name is not None else None,
    )


def normalize_discord_messages(value):
    if not isinstance(value, list):
        raise ValueError("messages.jsonの最上位が配列ではありません")

    seen_ids = set()

    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValueError(
                f"{index + 1}番目の投稿がオブジェクトではありません"
            )

        if item.get("ID") is None:
            raise ValueError(
                f"{index + 1}番目の投稿にIDがありません"
            )

        message_id = str(item["ID"])

        if message_id in seen_ids:
            raise ValueError(
                f"messages.json内に重複IDがあります: {message_id}"
            )

        seen_ids.add(message_id)

    return value


def normalize_discord_attachments(item):
    attachments = item.get("Attachments")

    if attachments is None or attachments == "":
        return []

    if isinstance(attachments, str):
        attachments = [attachments]

    if not isinstance(attachments, list):
        raise ValueError(
            f"Attachmentsの形式が不正です: {item.get('ID')}"
        )

    urls = []

    for attachment in attachments:
        if isinstance(attachment, str):
            url = attachment

        elif isinstance(attachment, dict):
            url = (
                attachment.get("url")
                or attachment.get("URL")
            )

        else:
            url = None

        if url is None:
            continue

        if not isinstance(url, str):
            raise ValueError("添付URLが文字列ではありません")

        url = url.strip()

        if url:
            urls.append(url)

    return urls


# ==========================================
# 11. Discord passage・履歴管理
# ==========================================

def insert_discord_passage(
    conn,
    source_id,
    sequence_no,
    contents,
    channel_name,
    timestamp
):
    if not contents.strip():
        return None

    cursor = conn.execute("""
        INSERT INTO passages (
            source_id,
            sequence_no,
            content,
            channel,
            occurred_at
        )
        VALUES (?, ?, ?, ?, ?)
    """, (
        source_id,
        sequence_no,
        contents.strip(),
        channel_name,
        timestamp,
    ))

    passage_id = cursor.lastrowid

    conn.execute("""
        INSERT INTO passages_ja_fts(tokens, passage_id)
        VALUES (?, ?)
    """, (
        tokenize_text(contents),
        passage_id
    ))

    return passage_id


def record_message_revision(
    conn,
    channel_id,
    message_id,
    source_id,
    revision_type,
    old_timestamp,
    old_contents,
    old_passage_id,
    old_source_id
):
    conn.execute("""
        INSERT INTO discord_message_revisions (
            channel_id,
            message_id,
            changed_in_source_id,
            revision_type,
            old_occurred_at,
            old_contents,
            old_passage_id,
            old_source_id
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        channel_id,
        message_id,
        source_id,
        revision_type,
        old_timestamp,
        old_contents,
        old_passage_id,
        old_source_id,
    ))


# ==========================================
# 12. 添付ファイル同期
# ==========================================

def reconcile_attachments(
    conn,
    channel_id,
    message_id,
    source_id,
    new_urls
):
    rows = conn.execute("""
        SELECT attachment_id, ordinal, url
        FROM discord_attachments
        WHERE channel_id = ?
          AND message_id = ?
        ORDER BY ordinal
    """, (
        channel_id,
        message_id
    )).fetchall()

    old_by_ordinal = {
        row[1]: {
            "attachment_id": row[0],
            "url": row[2],
        }
        for row in rows
    }

    new_by_ordinal = {
        ordinal: url
        for ordinal, url in enumerate(new_urls, start=1)
    }

    added = 0
    changed = 0
    removed = 0

    for ordinal, new_url in new_by_ordinal.items():
        old = old_by_ordinal.get(ordinal)

        if old is None:
            cursor = conn.execute("""
                INSERT INTO discord_attachments (
                    channel_id, message_id, ordinal, url
                )
                VALUES (?, ?, ?, ?)
            """, (
                channel_id,
                message_id,
                ordinal,
                new_url,
            ))

            conn.execute("""
                INSERT INTO discord_attachment_revisions (
                    channel_id, message_id, attachment_id,
                    ordinal, action, old_url, new_url,
                    changed_in_source_id
                )
                VALUES (?, ?, ?, ?, 'add', NULL, ?, ?)
            """, (
                channel_id,
                message_id,
                cursor.lastrowid,
                ordinal,
                new_url,
                source_id,
            ))

            added += 1

        elif old["url"] != new_url:
            conn.execute("""
                UPDATE discord_attachments
                SET url = ?
                WHERE attachment_id = ?
            """, (
                new_url,
                old["attachment_id"],
            ))

            conn.execute("""
                INSERT INTO discord_attachment_revisions (
                    channel_id, message_id, attachment_id,
                    ordinal, action, old_url, new_url,
                    changed_in_source_id
                )
                VALUES (?, ?, ?, ?, 'change', ?, ?, ?)
            """, (
                channel_id,
                message_id,
                old["attachment_id"],
                ordinal,
                old["url"],
                new_url,
                source_id,
            ))

            changed += 1

    # エクスポートにない添付も削除しない。削除扱いの履歴も作成しない。

    return added, changed, removed


# ==========================================
# 13. Discordチャンネル取り込み
# ==========================================

def import_discord_channel(conn, channel_dir):
    channel_path = channel_dir / "channel.json"
    messages_path = channel_dir / "messages.json"

    if not channel_path.is_file() or not messages_path.is_file():
        return "EMPTY", {}

    channel_data, channel_raw = read_json_file(channel_path)
    messages_data, messages_raw = read_json_file(messages_path)

    if not isinstance(channel_data, dict):
        raise ValueError("channel.jsonの最上位はオブジェクトである必要があります")

    messages = normalize_discord_messages(messages_data)

    channel_id = channel_data.get("id")

    if channel_id is None:
        match = re.fullmatch(r"c(\d+)", channel_dir.name)

        if match:
            channel_id = match.group(1)

    if channel_id is None:
        raise ValueError("チャンネルIDがありません")

    channel_id = str(channel_id)

    channel_name = channel_data.get("name")
    channel_type = channel_data.get("type")

    guild_id, guild_name = get_guild_fields(
        channel_data.get("guild")
    )

    channel_value = (
        str(channel_name).strip()
        if channel_name is not None and str(channel_name).strip()
        else None
    )

    # v2.5との互換性を維持するハッシュ方式
    combined_hash = calculate_hash(
        b"BLESSINGWORLD_DISCORD_V1\0"
        + len(channel_raw).to_bytes(8, "big")
        + channel_raw
        + messages_raw
    )

    relative_path = (
        channel_dir.relative_to(ORIGINALS_DIR)
        / "messages.json"
    ).as_posix()

    if is_duplicate(conn, combined_hash):
        return "SKIP", {}

    conn.execute("BEGIN IMMEDIATE")

    try:
        source_cursor = conn.execute("""
            INSERT INTO sources (
                source_type,
                title,
                original_filename,
                source_hash,
                relative_path,
                byte_size
            )
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            "discord",
            str(channel_name or channel_id),
            "messages.json",
            combined_hash,
            relative_path,
            len(channel_raw) + len(messages_raw),
        ))

        source_id = source_cursor.lastrowid

        conn.execute("""
            INSERT INTO discord_channels (
                channel_id,
                channel_type,
                channel_name,
                guild_id,
                guild_name,
                channel_folder,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(channel_id) DO UPDATE SET
                channel_type = excluded.channel_type,
                channel_name = excluded.channel_name,
                guild_id = excluded.guild_id,
                guild_name = excluded.guild_name,
                channel_folder = excluded.channel_folder,
                updated_at = CURRENT_TIMESTAMP
        """, (
            channel_id,
            str(channel_type) if channel_type is not None else None,
            str(channel_name) if channel_name is not None else None,
            guild_id,
            guild_name,
            channel_dir.name,
        ))

        stats = {
            "messages_added": 0,
            "messages_edited": 0,
            "messages_restored": 0,
            "messages_deleted": 0,
            "attachments_added": 0,
            "attachments_changed": 0,
            "attachments_removed": 0,
        }

        current_ids = set()

        next_sequence = conn.execute("""
            SELECT COALESCE(MAX(sequence_no), 0) + 1
            FROM passages
            WHERE source_id = ?
        """, (source_id,)).fetchone()[0]

        for item in messages:
            message_id = str(item["ID"])
            current_ids.add(message_id)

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

            attachment_urls = normalize_discord_attachments(item)

            old = conn.execute("""
                SELECT occurred_at, contents, passage_id,
                       source_id, is_deleted
                FROM discord_messages
                WHERE channel_id = ? AND message_id = ?
            """, (
                channel_id,
                message_id,
            )).fetchone()

            if old is None:
                passage_id = insert_discord_passage(
                    conn,
                    source_id,
                    next_sequence,
                    contents,
                    channel_value,
                    timestamp_value,
                )

                if passage_id is not None:
                    next_sequence += 1

                conn.execute("""
                    INSERT INTO discord_messages (
                        channel_id, message_id, occurred_at,
                        contents, passage_id, source_id,
                        last_seen_source_id, is_deleted,
                        deleted_in_source_id
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL)
                """, (
                    channel_id,
                    message_id,
                    timestamp_value,
                    contents,
                    passage_id,
                    source_id,
                    source_id,
                ))

                stats["messages_added"] += 1

            else:
                old_timestamp = old[0]
                old_contents = old[1] or ""
                old_passage_id = old[2]
                old_source_id = old[3]
                was_deleted = bool(old[4])

                changed = (
                    old_timestamp != timestamp_value
                    or old_contents != contents
                )

                if changed:
                    record_message_revision(
                        conn,
                        channel_id,
                        message_id,
                        source_id,
                        "edit",
                        old_timestamp,
                        old_contents,
                        old_passage_id,
                        old_source_id,
                    )

                    new_passage_id = insert_discord_passage(
                        conn,
                        source_id,
                        next_sequence,
                        contents,
                        channel_value,
                        timestamp_value,
                    )

                    if new_passage_id is not None:
                        next_sequence += 1

                    conn.execute("""
                        UPDATE discord_messages
                        SET occurred_at = ?,
                            contents = ?,
                            passage_id = ?
                        WHERE channel_id = ? AND message_id = ?
                    """, (
                        timestamp_value,
                        contents,
                        new_passage_id,
                        channel_id,
                        message_id,
                    ))

                    stats["messages_edited"] += 1

                if was_deleted:
                    record_message_revision(
                        conn,
                        channel_id,
                        message_id,
                        source_id,
                        "restored",
                        old_timestamp,
                        old_contents,
                        old_passage_id,
                        old_source_id,
                    )

                    stats["messages_restored"] += 1

                conn.execute("""
                    UPDATE discord_messages
                    SET last_seen_source_id = ?,
                        is_deleted = 0,
                        deleted_in_source_id = NULL
                    WHERE channel_id = ? AND message_id = ?
                """, (
                    source_id,
                    channel_id,
                    message_id,
                ))

            added, changed, removed = reconcile_attachments(
                conn,
                channel_id,
                message_id,
                source_id,
                attachment_urls,
            )

            stats["attachments_added"] += added
            stats["attachments_changed"] += changed
            stats["attachments_removed"] += removed

        # エクスポートに存在しない投稿も自動削除扱いにしない。
        conn.commit()
        return "OK", stats

    except Exception:
        conn.rollback()
        raise


# ==========================================
# 14. Discordフォルダーの検出
# ==========================================

def discover_discord_channel_dirs():
    found = []

    for channel_path in ORIGINALS_DIR.rglob("c*"):
        if not channel_path.is_dir():
            continue

        if any(
            part.startswith(".")
            for part in channel_path.relative_to(ORIGINALS_DIR).parts
        ):
            continue

        if (
            (channel_path / "channel.json").is_file()
            and (channel_path / "messages.json").is_file()
        ):
            found.append(channel_path)

    return sorted(found)


# ==========================================
# 15. メイン処理
# ==========================================

def main():
    print()
    print("====================================")
    print()
    print(" BLESSINGWORLD - LEGACY -")
    print()
    print(" LEGACY IMPORTER v2.6")
    print()
    print("====================================")
    print()

    print(f"使用DB: {DATABASE_PATH}")
    print(f"原本フォルダー: {ORIGINALS_DIR}")
    print()

    if not DATABASE_PATH.exists():
        raise FileNotFoundError(
            f"データベースがありません: {DATABASE_PATH}"
        )

    if not ORIGINALS_DIR.exists():
        raise FileNotFoundError(
            f"原本フォルダーがありません: {ORIGINALS_DIR}"
        )

    files = sorted(
        path
        for path in ORIGINALS_DIR.rglob("*")
        if (
            path.is_file()
            and path.suffix.lower() in SUPPORTED_EXTENSIONS
            and not any(
                part.startswith(".")
                for part in path.relative_to(ORIGINALS_DIR).parts
            )
        )
    )

    discord_dirs = discover_discord_channel_dirs()

    print(f"通常ファイル数: {len(files)}")
    print(f"Discordチャンネル数: {len(discord_dirs)}")
    print()

    log_lines = []

    success = 0
    skipped = 0
    empty = 0
    errors = 0
    repaired = 0

    discord_totals = {
        "messages_added": 0,
        "messages_edited": 0,
        "messages_restored": 0,
        "messages_deleted": 0,
        "attachments_added": 0,
        "attachments_changed": 0,
        "attachments_removed": 0,
    }

    conn = connect_database()

    try:
        validate_database(conn)
        ensure_discord_tables(conn)

        repaired = repair_missing_indexes(conn)

        print(f"[REPAIR] 日本語インデックス補完: {repaired}")

        log_lines.append(
            f"インデックス補完: {repaired}"
        )

        for path in files:
            relative = path.relative_to(
                ORIGINALS_DIR
            ).as_posix()

            try:
                result = import_file(conn, path)

                if result == "OK":
                    success += 1
                    message = f"[OK] {relative}"

                elif result == "SKIP":
                    skipped += 1
                    message = f"[SKIP] {relative}"

                else:
                    empty += 1
                    message = f"[EMPTY] {relative}"

                print(message)
                log_lines.append(message)

            except Exception as error:
                errors += 1

                message = f"[ERROR] {relative}: {error}"

                print(message)
                log_lines.append(message)
                log_lines.append(traceback.format_exc())

        for channel_dir in discord_dirs:
            relative = channel_dir.relative_to(
                ORIGINALS_DIR
            ).as_posix()

            try:
                result, stats = import_discord_channel(
                    conn,
                    channel_dir
                )

                if result == "SKIP":
                    skipped += 1
                    message = f"[DISCORD SKIP] {relative}"

                elif result == "EMPTY":
                    empty += 1
                    message = f"[DISCORD EMPTY] {relative}"

                else:
                    success += 1

                    for key in discord_totals:
                        discord_totals[key] += stats[key]

                    message = (
                        f"[DISCORD OK] {relative} "
                        f"(新規 {stats['messages_added']}, "
                        f"編集 {stats['messages_edited']}, "
                        f"復元 {stats['messages_restored']}, "
                        f"削除 {stats['messages_deleted']})"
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
    print(" IMPORT SUMMARY")
    print("====================================")

    print(f"成功: {success}")
    print(f"重複スキップ: {skipped}")
    print(f"空ファイル: {empty}")
    print(f"エラー: {errors}")
    print(f"日本語インデックス補完: {repaired}")

    for key, value in discord_totals.items():
        print(f"{key}: {value}")

    print("====================================")

    log_lines.extend([
        "",
        f"成功: {success}",
        f"重複スキップ: {skipped}",
        f"空ファイル: {empty}",
        f"エラー: {errors}",
        f"日本語インデックス補完: {repaired}",
    ])

    for key, value in discord_totals.items():
        log_lines.append(f"{key}: {value}")

    log_path = save_log(log_lines)

    print()
    print(f"ログ保存先: {log_path}")
    print()


if __name__ == "__main__":
    main()
