from pathlib import Path
import sqlite3
from sudachipy import dictionary, tokenizer

import config

BASE_DIR = config.BASE_DIR
DATABASE_PATH = config.DATABASE_PATH

# SudachiPyの新しいAPIを使用
sudachi = dictionary.Dictionary().tokenizer()
mode = tokenizer.Tokenizer.SplitMode.A

DEFAULT_LIMIT = 10
CONTEXT_RADIUS = 2


def tokenize_query(text):
    """検索語をSudachiPyで解析する。"""
    words = []

    for morpheme in sudachi.tokenize(text, mode):
        pos = morpheme.part_of_speech()[0]

        if pos in ("助詞", "助動詞", "補助記号", "記号"):
            continue

        word = morpheme.normalized_form().strip()

        if word:
            words.append(word)

    return list(dict.fromkeys(words))


def table_exists(conn, table_name):
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,)
    ).fetchone()
    return row is not None


def format_timestamp(value):
    """保存値をそのまま尊重し、表示用に空値だけを補う。"""
    return value if value else "記録なし"


def get_attachments(conn, channel_id, message_id):
    """新しい添付テーブルを優先し、旧DBにも対応する。"""
    if not channel_id or not message_id:
        return []

    if table_exists(conn, "discord_attachment_items"):
        return conn.execute(
            """
            SELECT url
            FROM discord_attachment_items
            WHERE channel_id = ? AND message_id = ?
            ORDER BY ordinal
            """,
            (channel_id, message_id)
        ).fetchall()

    if table_exists(conn, "discord_attachments"):
        return conn.execute(
            """
            SELECT url
            FROM discord_attachments
            WHERE channel_id = ? AND message_id = ?
            ORDER BY ordinal
            """,
            (channel_id, message_id)
        ).fetchall()

    return []

def get_context(conn, channel_id, target_message_id, radius=CONTEXT_RADIUS):
    """
    同じチャンネルの前後メッセージを取得する。
    公式データのTimestampを基準に並べる。時刻がない記録は末尾側になる。
    """
    if not channel_id or not target_message_id:
        return []

    rows = conn.execute(
        """
        SELECT
            dm.message_id,
            dm.occurred_at,
            dm.contents,
            dc.channel_name
        FROM discord_messages AS dm
        LEFT JOIN discord_channels AS dc
            ON dc.channel_id = dm.channel_id
        WHERE dm.channel_id = ?
        ORDER BY
            CASE WHEN dm.occurred_at IS NULL OR dm.occurred_at = '' THEN 1 ELSE 0 END,
            dm.occurred_at,
            dm.message_id
        """,
        (channel_id,)
    ).fetchall()

    target_index = next(
        (i for i, row in enumerate(rows)
         if row["message_id"] == target_message_id),
        None
    )

    if target_index is None:
        return []

    start = max(0, target_index - radius)
    end = min(len(rows), target_index + radius + 1)
    return rows[start:end]


def build_search_expression(words):
    return " AND ".join(
        '"' + word.replace('"', '""') + '"'
        for word in words
    )


def get_source_locations(conn, source_id, fallback_path=None):
    """同一資料の保存場所をすべて返す。旧DBでは旧パスを使用する。"""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_locations'"
    ).fetchone()
    if exists:
        rows = conn.execute(
            "SELECT relative_path FROM source_locations "
            "WHERE source_id = ? ORDER BY relative_path",
            (source_id,)
        ).fetchall()
        locations = [row[0] for row in rows if row[0]]
        if locations:
            return locations
    return [fallback_path] if fallback_path else []


def search(query, limit=DEFAULT_LIMIT, context_radius=CONTEXT_RADIUS):
    words = tokenize_query(query)

    if not words:
        print("検索できる単語がありません。")
        return

    expression = build_search_expression(words)

    conn = config.connect_database(readonly=True)
    conn.row_factory = sqlite3.Row

    try:
        has_discord_tables = (
            table_exists(conn, "discord_messages")
            and table_exists(conn, "discord_channels")
        )

        if has_discord_tables:
            results = conn.execute(
                """
                SELECT
                    p.passage_id,
                    p.sequence_no,
                    p.content,
                    s.title,
                    s.original_filename,
                    s.relative_path,
                    s.source_id,
                    dm.channel_id,
                    dm.message_id,
                    dm.occurred_at,
                    dc.channel_name,
                    dc.guild_name
                FROM passages_ja_fts AS f
                JOIN passages AS p
                    ON p.passage_id = f.passage_id
                JOIN sources AS s
                    ON s.source_id = p.source_id
                LEFT JOIN discord_messages AS dm
                    ON dm.passage_id = p.passage_id
                LEFT JOIN discord_channels AS dc
                    ON dc.channel_id = dm.channel_id
                WHERE passages_ja_fts MATCH ?
                ORDER BY
                    s.source_id,
                    p.sequence_no
                LIMIT ?
                """,
                (expression, limit)
            ).fetchall()
        else:
            results = conn.execute(
                """
                SELECT
                    p.passage_id,
                    p.sequence_no,
                    p.content,
                    s.title,
                    s.original_filename,
                    s.relative_path,
                    s.source_id,
                    NULL AS channel_id,
                    NULL AS message_id,
                    NULL AS occurred_at,
                    NULL AS channel_name,
                    NULL AS guild_name
                FROM passages_ja_fts AS f
                JOIN passages AS p
                    ON p.passage_id = f.passage_id
                JOIN sources AS s
                    ON s.source_id = p.source_id
                WHERE passages_ja_fts MATCH ?
                ORDER BY s.source_id, p.sequence_no
                LIMIT ?
                """,
                (expression, limit)
            ).fetchall()

        print()
        print("====================================")
        print(" BLESSINGWORLD - LEGACY -")
        print(" JAPANESE SEARCH v16")
        print("====================================")
        print(f"検索語: {query}")
        print(f"解析語: {' / '.join(words)}")
        print("検索方式: AND検索")
        print(f"表示件数: {len(results)}")
        print()

        if not results:
            print("該当する文章はありませんでした。")
            return

        for index, row in enumerate(results, start=1):
            is_discord = row["message_id"] is not None

            print("------------------------------------")
            print(f"結果 {index}")
            print(f"資料名: {row['title']}")
            for location in get_source_locations(conn, row["source_id"], row["relative_path"]):
                print(f"保存場所: {location}")
            print(f"段落番号: {row['sequence_no']}")
            print(f"文章ID: {row['passage_id']}")

            if is_discord:
                print("資料種別: Discord")
                print(f"サーバー名: {row['guild_name'] or '記録なし'}")
                print(f"チャンネル名: {row['channel_name'] or row['title']}")
                print(f"投稿日時: {format_timestamp(row['occurred_at'])}")
                print(f"メッセージID: {row['message_id']}")
            else:
                print("資料種別: 通常文書")

            print()
            print(row["content"])
            print()

            if is_discord:
                attachments = get_attachments(
                    conn,
                    row["channel_id"],
                    row["message_id"]
                )

                if attachments:
                    print("添付URL:")
                    for attachment_index, attachment in enumerate(
                        attachments, start=1
                    ):
                        print(f"  {attachment_index}. {attachment['url']}")
                    print()

                context = get_context(
                    conn,
                    row["channel_id"],
                    row["message_id"],
                    context_radius
                )

                if context:
                    print(
                        f"会話の前後関係 "
                        f"（前後各{context_radius}件。取得できた範囲）:"
                    )
                    for message in context:
                        marker = (
                            ">> "
                            if message["message_id"] == row["message_id"]
                            else "   "
                        )
                        timestamp = format_timestamp(
                            message["occurred_at"]
                        )
                        content = message["contents"] or "（本文なし）"
                        print(f"{marker}[{timestamp}] {content}")
                    print()

        print("====================================")

    finally:
        conn.close()


def main():
    print("BLESSINGWORLD - LEGACY -")
    print("日本語検索システム v16")
    print("終了するには exit と入力してください。")
    print("検索結果の会話前後表示は、Discord資料にのみ適用されます。")

    while True:
        query = input("\n検索語 > ").strip()

        if query.lower() in ("exit", "quit", "終了"):
            print("検索を終了します。")
            break

        if not query:
            continue

        try:
            search(query)
        except sqlite3.Error as error:
            print(f"データベースエラー: {error}")
        except Exception as error:
            print(f"検索処理エラー: {error}")


if __name__ == "__main__":
    main()
