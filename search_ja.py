from pathlib import Path
import sqlite3

import config

BASE_DIR = config.BASE_DIR
DATABASE_PATH = config.DATABASE_PATH

# SudachiPyの形態素解析設定
from sudachipy import dictionary, tokenizer

sudachi = dictionary.Dictionary().tokenizer()
mode = tokenizer.Tokenizer.SplitMode.A

DEFAULT_LIMIT = 10
CONTEXT_RADIUS = 2
MAX_LIMIT = 500
MAX_CONTEXT_RADIUS = 20


def tokenize_query(text):
    """検索語をSudachiPyで解析し、重複語を除いて返す。"""
    if not isinstance(text, str):
        return []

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
    """指定テーブルの存在を確認する。"""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,)
    ).fetchone()
    return row is not None


def format_timestamp(value):
    """保存値を変更せず、表示時の空値だけを補う。"""
    return value if value else "記録なし"


def build_search_expression(words, operator="AND"):
    """FTS5用の安全な検索式を作る。"""
    if operator not in ("AND", "OR"):
        raise ValueError("operatorは 'AND' または 'OR' を指定してください。")

    escaped = []
    for word in words:
        # 各語を引用符で囲み、FTS演算子として解釈されないようにする。
        escaped.append('"' + word.replace('"', '""') + '"')

    return f" {operator} ".join(escaped)


def get_attachment_records(conn, channel_id, message_id):
    """添付URLと安定ID・取得元情報を返す。旧DBにも対応する。"""
    if not channel_id or not message_id:
        return []

    if table_exists(conn, "discord_attachment_items"):
        columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info('discord_attachment_items')"
            )
        }
        wanted = (
            "item_id", "discord_attachment_id", "ordinal", "url",
            "first_seen_source_id", "last_seen_source_id",
            "first_seen_snapshot_id", "last_seen_snapshot_id",
            "created_at", "updated_at"
        )
        selected = [name for name in wanted if name in columns]
        if "url" in selected:
            order = "ordinal" if "ordinal" in columns else "url"
            tie = ", item_id" if "item_id" in columns else ""
            rows = conn.execute(
                f"""
                SELECT {', '.join(selected)}
                FROM discord_attachment_items
                WHERE channel_id = ? AND message_id = ?
                ORDER BY {order}{tie}
                """,
                (channel_id, message_id)
            ).fetchall()
            return [dict(row) for row in rows if row["url"]]

    if table_exists(conn, "discord_attachments"):
        columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info('discord_attachments')"
            )
        }
        wanted = ("attachment_id", "ordinal", "url")
        selected = [name for name in wanted if name in columns]
        if "url" in selected:
            order = "ordinal" if "ordinal" in columns else "url"
            tie = ", attachment_id" if "attachment_id" in columns else ""
            rows = conn.execute(
                f"""
                SELECT {', '.join(selected)}
                FROM discord_attachments
                WHERE channel_id = ? AND message_id = ?
                ORDER BY {order}{tie}
                """,
                (channel_id, message_id)
            ).fetchall()
            return [dict(row) for row in rows if row["url"]]

    return []


def get_attachments(conn, channel_id, message_id):
    """従来CLIとの互換用に添付URLだけを返す。"""
    return [
        item["url"]
        for item in get_attachment_records(conn, channel_id, message_id)
        if item.get("url")
    ]


def _context_rows(conn, channel_id, sql, params):
    """会話前後取得用の共通処理。"""
    rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def get_context(conn, channel_id, target_message_id, radius=CONTEXT_RADIUS):
    """
    対象投稿の前後を取得する。
    チャンネル全件をPythonに読み込まず、SQLで必要範囲だけ取得する。
    並び順は従来どおり、日時あり→日時なし、日時、message_id。
    """
    if not channel_id or not target_message_id:
        return []

    if not isinstance(radius, int) or radius < 0:
        raise ValueError("radiusは0以上の整数で指定してください。")
    radius = min(radius, MAX_CONTEXT_RADIUS)

    message_columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info('discord_messages')")
    }
    deleted_select = (
        "dm.is_deleted" if "is_deleted" in message_columns
        else "0 AS is_deleted"
    )

    target = conn.execute(
        f"""
        SELECT
            dm.message_id,
            dm.occurred_at,
            dm.contents,
            {deleted_select},
            dc.channel_name
        FROM discord_messages AS dm
        LEFT JOIN discord_channels AS dc
            ON dc.channel_id = dm.channel_id
        WHERE dm.channel_id = ? AND dm.message_id = ?
        """,
        (channel_id, target_message_id)
    ).fetchone()

    if target is None:
        return []

    target = dict(target)
    if radius == 0:
        return [target]

    timestamp = target["occurred_at"]
    before = []
    after = []
    if timestamp:
        # 対象より前の日時あり投稿を新しい順に取得し、最後に反転する。
        before = _context_rows(
            conn,
            channel_id,
            f"""
            SELECT
                dm.message_id, dm.occurred_at, dm.contents,
                {deleted_select}, dc.channel_name
            FROM discord_messages AS dm
            LEFT JOIN discord_channels AS dc
                ON dc.channel_id = dm.channel_id
            WHERE dm.channel_id = ?
              AND dm.occurred_at IS NOT NULL
              AND dm.occurred_at != ''
              AND (
                    dm.occurred_at < ?
                    OR (dm.occurred_at = ? AND dm.message_id < ?)
              )
            ORDER BY dm.occurred_at DESC, dm.message_id DESC
            LIMIT ?
            """,
            (channel_id, timestamp, timestamp, target_message_id, radius)
        )
        before.reverse()

        # 対象より後の日時あり投稿を取得する。
        after = _context_rows(
            conn,
            channel_id,
            f"""
            SELECT
                dm.message_id, dm.occurred_at, dm.contents,
                {deleted_select}, dc.channel_name
            FROM discord_messages AS dm
            LEFT JOIN discord_channels AS dc
                ON dc.channel_id = dm.channel_id
            WHERE dm.channel_id = ?
              AND dm.occurred_at IS NOT NULL
              AND dm.occurred_at != ''
              AND (
                    dm.occurred_at > ?
                    OR (dm.occurred_at = ? AND dm.message_id > ?)
              )
            ORDER BY dm.occurred_at, dm.message_id
            LIMIT ?
            """,
            (channel_id, timestamp, timestamp, target_message_id, radius)
        )

        # 日時なし投稿は従来の並び順では日時あり投稿の後ろ。
        if len(after) < radius:
            remaining = radius - len(after)
            null_rows = _context_rows(
                conn,
                channel_id,
                f"""
                SELECT
                    dm.message_id, dm.occurred_at, dm.contents,
                    {deleted_select}, dc.channel_name
                FROM discord_messages AS dm
                LEFT JOIN discord_channels AS dc
                    ON dc.channel_id = dm.channel_id
                WHERE dm.channel_id = ?
                  AND (dm.occurred_at IS NULL OR dm.occurred_at = '')
                ORDER BY dm.message_id
                LIMIT ?
                """,
                (channel_id, remaining)
            )
            after.extend(null_rows)
    else:
        # 対象の日時がない場合、日時あり投稿はすべて対象より前。
        # 日時あり投稿と、対象より前の日時なし投稿を合わせて
        # 従来の並び順（日時あり→日時なし）で直近radius件を取得する。
        before = _context_rows(
            conn,
            channel_id,
            f"""
            SELECT
                dm.message_id, dm.occurred_at, dm.contents,
                {deleted_select}, dc.channel_name
            FROM discord_messages AS dm
            LEFT JOIN discord_channels AS dc
                ON dc.channel_id = dm.channel_id
            WHERE dm.channel_id = ?
              AND (
                    (dm.occurred_at IS NOT NULL AND dm.occurred_at != '')
                    OR (
                        (dm.occurred_at IS NULL OR dm.occurred_at = '')
                        AND dm.message_id < ?
                    )
              )
            ORDER BY
                CASE WHEN dm.occurred_at IS NULL OR dm.occurred_at = '' THEN 1 ELSE 0 END DESC,
                dm.occurred_at DESC,
                dm.message_id DESC
            LIMIT ?
            """,
            (channel_id, target_message_id, radius)
        )
        before.reverse()

        # 日時なしグループ内ではmessage_id順。
        after = _context_rows(
            conn,
            channel_id,
            f"""
            SELECT
                dm.message_id, dm.occurred_at, dm.contents,
                {deleted_select}, dc.channel_name
            FROM discord_messages AS dm
            LEFT JOIN discord_channels AS dc
                ON dc.channel_id = dm.channel_id
            WHERE dm.channel_id = ?
              AND (dm.occurred_at IS NULL OR dm.occurred_at = '')
              AND dm.message_id > ?
            ORDER BY dm.message_id
            LIMIT ?
            """,
            (channel_id, target_message_id, radius)
        )

    return before + [target] + after



def get_passage_context(conn, source_id, target_passage_id,
                        target_sequence_no, radius=CONTEXT_RADIUS):
    """
    通常文書の同一資料内で、対象passageの前後を取得する。
    sequence_noの欠番は許容し、実在するpassageだけを返す。
    """
    if source_id is None or target_passage_id is None:
        return []
    if not isinstance(radius, int) or radius < 0:
        raise ValueError("radiusは0以上の整数で指定してください。")
    radius = min(radius, MAX_CONTEXT_RADIUS)

    target = conn.execute(
        """
        SELECT passage_id, source_id, sequence_no, speaker, channel,
               occurred_at, in_world_time, content
        FROM passages
        WHERE source_id = ? AND passage_id = ?
        """,
        (source_id, target_passage_id)
    ).fetchone()

    if target is None:
        return []

    target = dict(target)
    target["is_target"] = True
    if radius == 0:
        return [target]

    before = conn.execute(
        """
        SELECT passage_id, source_id, sequence_no, speaker, channel,
               occurred_at, in_world_time, content
        FROM passages
        WHERE source_id = ?
          AND (
                sequence_no < ?
                OR (sequence_no = ? AND passage_id < ?)
          )
        ORDER BY sequence_no DESC, passage_id DESC
        LIMIT ?
        """,
        (
            source_id, target_sequence_no, target_sequence_no,
            target_passage_id, radius
        )
    ).fetchall()

    after = conn.execute(
        """
        SELECT passage_id, source_id, sequence_no, speaker, channel,
               occurred_at, in_world_time, content
        FROM passages
        WHERE source_id = ?
          AND (
                sequence_no > ?
                OR (sequence_no = ? AND passage_id > ?)
          )
        ORDER BY sequence_no, passage_id
        LIMIT ?
        """,
        (
            source_id, target_sequence_no, target_sequence_no,
            target_passage_id, radius
        )
    ).fetchall()

    before = [dict(row) for row in reversed(before)]
    after = [dict(row) for row in after]
    for row in before + after:
        row["is_target"] = False

    return before + [target] + after


def build_source_groups(results):
    """
    検索結果をsource_id単位で整理する。
    グループ化は検索結果の整理であり、資料間の意味的関連を断定しない。
    result_indicesはresponse['results']内の0始まり位置。
    """
    groups = {}
    for index, record in enumerate(results):
        source_id = record.get("source_id")
        key = source_id if source_id is not None else (
            "unknown", record.get("title"), record.get("source_kind")
        )

        if key not in groups:
            groups[key] = {
                "source_id": source_id,
                "title": record.get("title"),
                "source_type": record.get("source_type"),
                "source_kind": record.get("source_kind"),
                "source_hash": record.get("source_hash"),
                "source_byte_size": record.get("source_byte_size"),
                "source_imported_at": record.get("source_imported_at"),
                "source_locations": list(record.get("source_locations") or []),
                "result_count": 0,
                "result_indices": [],
                "passage_ids": [],
                "best_relevance_score": record.get("relevance_score"),
            }

        group = groups[key]
        group["result_count"] += 1
        group["result_indices"].append(index)
        group["passage_ids"].append(record.get("passage_id"))

        score = record.get("relevance_score")
        if score is not None and (
            group["best_relevance_score"] is None
            or score < group["best_relevance_score"]
        ):
            group["best_relevance_score"] = score

    return list(groups.values())

def get_source_locations(conn, source_id, fallback_path=None):
    """同一資料の保存場所をすべて返す。旧DBではsources.relative_pathを使う。"""
    if table_exists(conn, "source_locations"):
        rows = conn.execute(
            """
            SELECT relative_path
            FROM source_locations
            WHERE source_id = ?
            ORDER BY relative_path
            """,
            (source_id,)
        ).fetchall()
        locations = [row["relative_path"] for row in rows if row["relative_path"]]
        if locations:
            return locations

    return [fallback_path] if fallback_path else []


def _validate_search_options(limit, context_radius, operator):
    if not isinstance(limit, int) or limit < 1:
        raise ValueError("limitは1以上の整数で指定してください。")
    if limit > MAX_LIMIT:
        raise ValueError(f"limitは最大{MAX_LIMIT}件です。")
    if not isinstance(context_radius, int) or context_radius < 0:
        raise ValueError("context_radiusは0以上の整数で指定してください。")
    if context_radius > MAX_CONTEXT_RADIUS:
        raise ValueError(
            f"context_radiusは最大{MAX_CONTEXT_RADIUS}件です。"
        )
    if operator not in ("AND", "OR"):
        raise ValueError("operatorは 'AND' または 'OR' を指定してください。")



def _normalize_filter_values(value, name, value_type=str):
    """検索フィルターを検証し、値のリストに統一する。"""
    if value is None:
        return []

    if isinstance(value, (str, int)) and value_type is str:
        values = [value]
    elif isinstance(value, int) and not isinstance(value, bool):
        values = [value]
    elif isinstance(value, (list, tuple, set)):
        values = list(value)
    else:
        raise ValueError(f"{name}は単一値またはリストで指定してください。")

    normalized = []
    for item in values:
        if value_type is int:
            if isinstance(item, bool):
                raise ValueError(f"{name}には正の整数を指定してください。")
            try:
                converted = int(item)
            except (TypeError, ValueError):
                raise ValueError(f"{name}には正の整数を指定してください。")
            if converted < 1:
                raise ValueError(f"{name}には正の整数を指定してください。")
        else:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"{name}に空でない文字列を指定してください。")
            converted = item.strip()
            if name == "source_types":
                converted = converted.lower()

        if converted not in normalized:
            normalized.append(converted)

    return normalized


def _normalize_posted_bound(value, upper=False):
    """投稿日時境界を検証する。日付だけの終了指定は翌日未満にする。"""
    if value is None:
        return None, None

    if not isinstance(value, str) or not value.strip():
        raise ValueError("投稿日時はISO形式の文字列で指定してください。")

    value = value.strip()

    try:
        if len(value) == 10:
            from datetime import date, timedelta
            parsed_date = date.fromisoformat(value)
            if upper:
                return (
                    (parsed_date + timedelta(days=1)).isoformat(),
                    "<"
                )
            return (parsed_date.isoformat() + " 00:00:00", ">=")

        from datetime import datetime
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (parsed.isoformat(sep=" "), "<=" if upper else ">=")

    except ValueError as error:
        raise ValueError(
            "投稿日時は YYYY-MM-DD またはISO日時で指定してください。"
        ) from error


def _expand_confirmed_aliases(conn, query):
    """検索語に含まれる確認済み別名だけを正式名称に置き換える。"""
    if not isinstance(query, str) or not query:
        return query, []

    if not (
        table_exists(conn, "entity_aliases")
        and table_exists(conn, "entities")
    ):
        return query, []

    rows = conn.execute("""
        SELECT ea.alias, e.canonical_name
        FROM entity_aliases AS ea
        JOIN entities AS e
            ON e.entity_id = ea.entity_id
        WHERE ea.alias_status = 'confirmed'
          AND ea.alias IS NOT NULL
          AND ea.alias <> ''
          AND e.canonical_name IS NOT NULL
          AND e.canonical_name <> ''
        ORDER BY LENGTH(ea.alias) DESC, ea.alias ASC
    """).fetchall()

    expanded = query
    expansions = []

    for row in rows:
        alias = row["alias"]
        canonical = row["canonical_name"]

        if alias in expanded and alias != canonical:
            expanded = expanded.replace(alias, canonical)
            expansions.append({
                "alias": alias,
                "canonical_name": canonical
            })

    return expanded, expansions


def _build_search_filters(
    conn,
    source_types,
    source_ids,
    channel_ids,
    posted_from,
    posted_to
):
    """安全なSQL条件と、ハイブリッド検索用の対象段落集合を作る。"""
    has_discord = (
        table_exists(conn, "discord_messages")
        and table_exists(conn, "discord_channels")
    )

    if (channel_ids or posted_from or posted_to) and not has_discord:
        raise ValueError(
            "チャンネル・投稿日時フィルターにはDiscordテーブルが必要です。"
        )

    conditions = []
    parameters = []

    if source_types:
        placeholders = ",".join("?" for _ in source_types)
        conditions.append(f"s.source_type IN ({placeholders})")
        parameters.extend(source_types)

    if source_ids:
        placeholders = ",".join("?" for _ in source_ids)
        conditions.append(f"s.source_id IN ({placeholders})")
        parameters.extend(source_ids)

    if channel_ids:
        placeholders = ",".join("?" for _ in channel_ids)
        conditions.append(f"dm.channel_id IN ({placeholders})")
        parameters.extend(channel_ids)

    if posted_from and posted_from[0] is not None:
        conditions.append("dm.occurred_at >= ?")
        parameters.append(posted_from[0])

    if posted_to and posted_to[0] is not None:
        conditions.append(f"dm.occurred_at {posted_to[1]} ?")
        parameters.append(posted_to[0])

    if not (
        source_types or source_ids or channel_ids
        or (posted_from and posted_from[0] is not None)
        or (posted_to and posted_to[0] is not None)
    ):
        return conditions, parameters, None

    discord_join = (
        """
        LEFT JOIN discord_messages AS dm
            ON dm.passage_id = p.passage_id
        """
        if has_discord
        else ""
    )

    where_sql = (
        "WHERE " + " AND ".join(conditions)
        if conditions
        else ""
    )

    rows = conn.execute(
        f"""
        SELECT p.passage_id
        FROM passages AS p
        JOIN sources AS s
            ON s.source_id = p.source_id
        {discord_join}
        {where_sql}
        """,
        parameters
    ).fetchall()

    eligible_ids = {int(row[0]) for row in rows}

    return conditions, parameters, eligible_ids


def search_records(
    query,
    limit=DEFAULT_LIMIT,
    context_radius=CONTEXT_RADIUS,
    operator="AND",
    database_path=None,
    search_mode="fts5",
    source_types=None,
    source_ids=None,
    channel_ids=None,
    posted_from=None,
    posted_to=None
):
    """
    検索結果を構造化データとして返す。
    CLI表示、将来のAI連携、他の画面から共通利用できる検索API。
    DBは常に読み取り専用で開く。
    """
    _validate_search_options(limit, context_radius, operator)

    if search_mode not in ("fts5", "hybrid"):
        raise ValueError(
            "search_modeは 'fts5' または 'hybrid' を指定してください。"
        )

    normalized_source_types = _normalize_filter_values(
        source_types, "source_types", str
    )
    normalized_source_ids = _normalize_filter_values(
        source_ids, "source_ids", int
    )
    normalized_channel_ids = _normalize_filter_values(
        channel_ids, "channel_ids", str
    )
    normalized_posted_from = _normalize_posted_bound(
        posted_from, upper=False
    )
    normalized_posted_to = _normalize_posted_bound(
        posted_to, upper=True
    )

    if (
        normalized_posted_from[0]
        and normalized_posted_to[0]
        and normalized_posted_from[0] >= normalized_posted_to[0]
    ):
        raise ValueError("投稿日時の開始は終了より前にしてください。")

    words = tokenize_query(query)
    response = {
        "query": query,
        "words": words,
        "operator": operator,
        "count": 0,
        "results": [],
        "search_metadata": {
            "primary_method": "fts5_bm25",
            "search_mode": search_mode,
            "operator": operator,
            "limit": limit,
            "context_radius": context_radius,
            "score_order": "ascending_bm25",
            "fallback": False,
            "filters": {
                "source_types": normalized_source_types,
                "source_ids": normalized_source_ids,
                "channel_ids": normalized_channel_ids,
                "posted_from": posted_from,
                "posted_to": posted_to
            }
        }
    }

    conn = config.connect_database(
        readonly=True,
        database_path=database_path
    )
    conn.row_factory = sqlite3.Row

    try:
        expanded_query, alias_expansions = _expand_confirmed_aliases(
            conn, query
        )
        words = tokenize_query(expanded_query)
        response["words"] = words
        response["search_metadata"]["expanded_query"] = expanded_query
        response["search_metadata"]["alias_expansions"] = alias_expansions

        if not words:
            response["message"] = "検索できる単語がありません。"
            return response

        expression = build_search_expression(words, operator)

        filter_conditions, filter_parameters, eligible_passage_ids = (
            _build_search_filters(
                conn,
                normalized_source_types,
                normalized_source_ids,
                normalized_channel_ids,
                normalized_posted_from,
                normalized_posted_to
            )
        )

        hybrid_result = None
        hybrid_fallback_reason = None

        if search_mode == "hybrid":
            try:
                import hybrid_search as hybrid_engine
            except ImportError as error:
                hybrid_fallback_reason = (
                    f"ハイブリッド検索モジュールを読み込めません: {error}"
                )
            else:
                try:
                    hybrid_result = hybrid_engine.rank_hybrid(
                        conn,
                        expanded_query,
                        words,
                        database_path or DATABASE_PATH,
                        eligible_passage_ids=eligible_passage_ids
                    )
                except hybrid_engine.HybridSearchUnavailable as error:
                    hybrid_fallback_reason = str(error)

        if hybrid_result is not None:
            response["search_metadata"].update(
                hybrid_result["metadata"]
            )
            response["search_metadata"]["search_mode"] = "hybrid"
            response["search_metadata"]["requested_operator"] = operator
            response["search_metadata"]["fts_operator"] = "OR"
            response["search_metadata"]["score_order"] = "descending_rrf"
        elif hybrid_fallback_reason is not None:
            response["search_metadata"].update({
                "primary_method": "fts5_bm25_fallback",
                "search_mode": "fts5",
                "fallback": True,
                "fallback_reason": hybrid_fallback_reason,
                "score_order": "ascending_bm25"
            })

        has_discord_tables = (
            table_exists(conn, "discord_messages")
            and table_exists(conn, "discord_channels")
        )

        discord_columns = set()
        if has_discord_tables:
            discord_columns = {
                row["name"]
                for row in conn.execute(
                    "PRAGMA table_info('discord_messages')"
                )
            }

        deleted_select = (
            "dm.is_deleted" if "is_deleted" in discord_columns
            else "0 AS is_deleted"
        )

        discord_join = (
            """
            LEFT JOIN discord_messages AS dm
                ON dm.passage_id = p.passage_id
            LEFT JOIN discord_channels AS dc
                ON dc.channel_id = dm.channel_id
            """
            if has_discord_tables
            else ""
        )

        snapshot_available = (
            has_discord_tables
            and table_exists(conn, "discord_import_snapshots")
        )
        snapshot_columns = set()
        if snapshot_available:
            snapshot_columns = {
                row["name"]
                for row in conn.execute(
                    "PRAGMA table_info('discord_import_snapshots')"
                )
            }

        provenance_columns = (
            "last_seen_source_id", "deleted_in_source_id",
            "last_seen_snapshot_id", "deleted_in_snapshot_id"
        )
        provenance_select = ",\n".join(
            f"dm.{name}" if name in discord_columns
            else f"NULL AS {name}"
            for name in provenance_columns
        ) if has_discord_tables else ",\n".join(
            f"NULL AS {name}" for name in provenance_columns
        )

        snapshot_join_available = (
            snapshot_available
            and "last_seen_snapshot_id" in discord_columns
        )
        snapshot_fields = {
            "snapshot_id": "snapshot_id",
            "snapshot_hash": "snapshot_hash",
            "imported_at": "snapshot_imported_at",
            "message_count": "snapshot_message_count",
            "status": "snapshot_status",
        }
        snapshot_select = (
            ",\n".join(
                f"ds.{column} AS {alias}"
                if column in snapshot_columns
                else f"NULL AS {alias}"
                for column, alias in snapshot_fields.items()
            )
            if snapshot_join_available
            else ",\n".join(
                f"NULL AS {alias}"
                for alias in snapshot_fields.values()
            )
        )

        discord_select = (
            f"""
            dm.channel_id,
            dm.message_id,
            dm.occurred_at,
            dc.channel_name,
            dc.guild_name,
            {deleted_select},
            {provenance_select},
            {snapshot_select}
            """
            if has_discord_tables
            else f"""
            NULL AS channel_id,
            NULL AS message_id,
            NULL AS occurred_at,
            NULL AS channel_name,
            NULL AS guild_name,
            0 AS is_deleted,
            {provenance_select},
            {snapshot_select}
            """
        )

        snapshot_join = (
            """
            LEFT JOIN discord_import_snapshots AS ds
                ON ds.snapshot_id = dm.last_seen_snapshot_id
            """
            if snapshot_join_available
            else ""
        )

        hybrid_records = {}

        if hybrid_result is not None:
            ranking_rows = hybrid_result["ranking"][:limit]

            if ranking_rows:
                values_sql = ", ".join(
                    f"({int(item['passage_id'])}, {rank})"
                    for rank, item in enumerate(
                        ranking_rows,
                        start=1
                    )
                )

                hybrid_records = {
                    int(item["passage_id"]): {
                        "rank": rank,
                        "semantic_score": item["semantic_score"],
                        "bm25": item["bm25"],
                        "rrf": item["rrf"],
                        "retrieval_methods": list(
                            item["retrieval_methods"]
                        )
                    }
                    for rank, item in enumerate(
                        ranking_rows,
                        start=1
                    )
                }

                sql = f"""
                    WITH ranked(passage_id, hybrid_rank) AS (
                        VALUES {values_sql}
                    )
                    SELECT
                        p.passage_id,
                        p.sequence_no,
                        p.content,
                        p.speaker,
                        p.channel,
                        p.occurred_at AS passage_occurred_at,
                        p.in_world_time,
                        s.title,
                        s.original_filename,
                        s.relative_path,
                        s.source_id,
                        s.source_type,
                        s.author,
                        s.source_date,
                        s.imported_at AS source_imported_at,
                        s.source_hash,
                        s.byte_size AS source_byte_size,
                        {discord_select},
                        NULL AS relevance_score
                    FROM ranked
                    JOIN passages AS p
                        ON p.passage_id = ranked.passage_id
                    JOIN sources AS s
                        ON s.source_id = p.source_id
                    {discord_join}
                    {snapshot_join}
                    ORDER BY ranked.hybrid_rank ASC
                """
                rows = conn.execute(sql).fetchall()
            else:
                rows = []

        else:
            sql = f"""
                SELECT
                    p.passage_id,
                    p.sequence_no,
                    p.content,
                    p.speaker,
                    p.channel,
                    p.occurred_at AS passage_occurred_at,
                    p.in_world_time,
                    s.title,
                    s.original_filename,
                    s.relative_path,
                    s.source_id,
                    s.source_type,
                    s.author,
                    s.source_date,
                    s.imported_at AS source_imported_at,
                    s.source_hash,
                    s.byte_size AS source_byte_size,
                    {discord_select},
                    bm25(passages_ja_fts) AS relevance_score
                FROM passages_ja_fts
                JOIN passages AS p
                    ON p.passage_id = passages_ja_fts.passage_id
                JOIN sources AS s
                    ON s.source_id = p.source_id
                {discord_join}
                {snapshot_join}
                WHERE passages_ja_fts MATCH ?
                {"AND " + " AND ".join(filter_conditions) if filter_conditions else ""}
                ORDER BY
                    relevance_score ASC,
                    s.source_id ASC,
                    p.sequence_no ASC,
                    p.passage_id ASC
                LIMIT ?
            """
            rows = conn.execute(
                sql,
                (expression, *filter_parameters, limit)
            ).fetchall()

        results = []
        for rank, row in enumerate(rows, start=1):
            record = dict(row)
            hybrid_item = hybrid_records.get(
                int(record["passage_id"])
            )
            if hybrid_item is not None:
                record["relevance_score"] = hybrid_item["bm25"]

            is_discord = record["message_id"] is not None

            record["source_kind"] = (
                "Discord" if is_discord else "通常文書"
            )

            # 検索方式に応じた順位と各スコアを保持する。
            record["rank"] = (
                hybrid_item["rank"]
                if hybrid_item is not None
                else rank
            )
            record["scores"] = {
                "bm25": record["relevance_score"],
                "semantic": (
                    hybrid_item["semantic_score"]
                    if hybrid_item is not None
                    else None
                ),
                "rrf": (
                    hybrid_item["rrf"]
                    if hybrid_item is not None
                    else None
                )
            }
            record["retrieval_methods"] = (
                hybrid_item["retrieval_methods"]
                if hybrid_item is not None
                else ["fts5_bm25"]
            )
            record["source_reference"] = {
                "source_id": record["source_id"],
                "passage_id": record["passage_id"],
                "source_kind": record["source_kind"]
            }
            record["source_locations"] = get_source_locations(
                conn,
                record["source_id"],
                record["relative_path"]
            )
            record["attachments"] = []
            record["attachment_records"] = []
            record["context"] = []

            if is_discord:
                record["attachment_records"] = get_attachment_records(
                    conn,
                    record["channel_id"],
                    record["message_id"]
                )
                record["attachments"] = [
                    item["url"]
                    for item in record["attachment_records"]
                    if item.get("url")
                ]
                record["context"] = get_context(
                    conn,
                    record["channel_id"],
                    record["message_id"],
                    context_radius
                )
            else:
                record["context"] = get_passage_context(
                    conn,
                    record["source_id"],
                    record["passage_id"],
                    record["sequence_no"],
                    context_radius
                )

            results.append(record)

        response["count"] = len(results)
        response["results"] = results
        response["source_groups"] = build_source_groups(results)
        return response

    finally:
        conn.close()


def print_search_results(response, context_radius=CONTEXT_RADIUS):
    """構造化検索結果を従来のCLI形式で表示する。"""
    print()
    print("====================================")
    print(" BLESSINGWORLD - LEGACY -")
    print(" JAPANESE SEARCH v17")
    print("====================================")
    print(f"検索語: {response['query']}")
    print(f"解析語: {' / '.join(response['words'])}")
    metadata = response.get("search_metadata", {})

    if metadata.get("fallback"):
        print("検索方式: FTS5検索（ハイブリッド検索から切替）")
    elif metadata.get("search_mode") == "hybrid":
        print("検索方式: ハイブリッド検索（意味検索 + FTS5 / RRF）")
    else:
        print(f"検索方式: {response['operator']}検索")
    print(f"表示件数: {response['count']}")
    print()

    if not response["words"]:
        print(response.get("message", "検索できる単語がありません。"))
        return

    if not response["results"]:
        print("該当する文章はありませんでした。")
        return

    for index, row in enumerate(response["results"], start=1):
        is_discord = row["message_id"] is not None

        print("------------------------------------")
        print(f"結果 {index}")
        if response["search_metadata"].get("primary_method") == "hybrid_rrf":
            scores = row["scores"]
            print(f"BM25スコア: {scores['bm25']}")
            print(f"意味検索スコア: {scores['semantic']}")
            print(f"RRFスコア: {scores['rrf']}")
        else:
            print(f"関連度スコア: {row['relevance_score']}")
        print(f"資料名: {row['title']}")

        for location in row["source_locations"]:
            print(f"保存場所: {location}")

        print(f"段落番号: {row['sequence_no']}")
        print(f"文章ID: {row['passage_id']}")

        if is_discord:
            print("資料種別: Discord")
            print(f"サーバー名: {row['guild_name'] or '記録なし'}")
            print(f"チャンネル名: {row['channel_name'] or row['title']}")
            print(f"投稿日時: {format_timestamp(row['occurred_at'])}")
            print(f"メッセージID: {row['message_id']}")
            if row["is_deleted"]:
                print("記録状態: 削除扱い（本文・履歴は保持）")
        else:
            print("資料種別: 通常文書")

        print()
        print(row["content"])
        print()

        if row["attachments"]:
            print("添付URL:")
            for attachment_index, url in enumerate(row["attachments"], start=1):
                print(f"  {attachment_index}. {url}")
            print()

        if row["context"]:
            if is_discord:
                print(
                    f"会話の前後関係 "
                    f"（前後各{context_radius}件。取得できた範囲）:"
                )
                for message in row["context"]:
                    marker = (
                        ">> "
                        if message["message_id"] == row["message_id"]
                        else "   "
                    )
                    timestamp = format_timestamp(message["occurred_at"])
                    content = message["contents"] or "（本文なし）"
                    deleted = " [削除扱い]" if message.get("is_deleted") else ""
                    print(f"{marker}[{timestamp}]{deleted} {content}")
            else:
                print(
                    f"資料内の前後関係 "
                    f"（前後各{context_radius}段落。取得できた範囲）:"
                )
                for passage in row["context"]:
                    marker = ">> " if passage.get("is_target") else "   "
                    sequence = passage.get("sequence_no")
                    content = passage.get("content") or "（本文なし）"
                    print(f"{marker}[段落 {sequence}] {content}")
            print()

    print("====================================")


def search(
    query,
    limit=DEFAULT_LIMIT,
    context_radius=CONTEXT_RADIUS,
    operator="AND",
    database_path=None,
    search_mode="fts5",
    source_types=None,
    source_ids=None,
    channel_ids=None,
    posted_from=None,
    posted_to=None
):
    """従来CLIとの互換用ラッパー。"""
    response = search_records(
        query=query,
        limit=limit,
        context_radius=context_radius,
        operator=operator,
        database_path=database_path,
        search_mode=search_mode,
        source_types=source_types,
        source_ids=source_ids,
        channel_ids=channel_ids,
        posted_from=posted_from,
        posted_to=posted_to
    )
    print_search_results(response, context_radius=context_radius)
    return response


def main():
    print("BLESSINGWORLD - LEGACY -")
    print("日本語検索システム v17")
    print("AND検索が標準です。OR検索は検索語の先頭に OR: を付けます。")
    print("終了するには exit と入力してください。")
    print("検索結果の前後文脈は、通常文書とDiscordの両方に適用されます。")

    while True:
        query = input("\n検索語 > ").strip()

        if query.lower() in ("exit", "quit", "終了"):
            print("検索を終了します。")
            break

        if not query:
            continue

        operator = "AND"
        if query.upper().startswith("OR:"):
            operator = "OR"
            query = query[3:].strip()

        try:
            search(query, operator=operator)
        except sqlite3.Error as error:
            print(f"データベースエラー: {error}")
        except Exception as error:
            print(f"検索処理エラー: {error}")


if __name__ == "__main__":
    main()
