
import sqlite3
from pathlib import Path

import config

DB_PATH = config.DATABASE_PATH

STATUSES = {
    "1": "confirmed",
    "2": "unconfirmed",
    "3": "superseded",
    "4": "contradicted",
    "5": "ai_inferred",
    "6": "rejected",
    "7": "unknown",
}

ENTITY_TYPES = {
    "1": "person",
    "2": "organization",
    "3": "nation",
    "4": "region",
    "5": "event",
    "6": "term",
    "7": "other",
}

EVIDENCE_RELATIONS = {
    "1": "supports",
    "2": "contradicts",
    "3": "supplements",
    "4": "unassessed",
}


# ==========================================
# 基本機能
# ==========================================

def connect():
    conn = config.connect_database(readonly=False)
    conn.row_factory = sqlite3.Row
    return conn


def ask(label, default=None):
    value = input(label).strip()
    return value if value else default


def ask_id(label, allow_empty=False):
    value = ask(label)

    if allow_empty and not value:
        return None

    if not value or not value.isdigit():
        print("数字で入力してください。")
        return False

    return int(value)


def choose_status():
    print("\n設定状態")
    for key, value in STATUSES.items():
        print(f"{key}. {value}")

    while True:
        choice = ask("番号: ")
        if choice in STATUSES:
            return STATUSES[choice]
        print("正しい番号を入力してください。")


def choose_entity_type():
    print("\n登録種別")
    for key, value in ENTITY_TYPES.items():
        print(f"{key}. {value}")

    while True:
        choice = ask("番号: ")
        if choice in ENTITY_TYPES:
            return ENTITY_TYPES[choice]
        print("正しい番号を入力してください。")


def choose_evidence_relation():
    print("\n証拠と主張の関係")
    for key, value in EVIDENCE_RELATIONS.items():
        print(f"{key}. {value}")

    while True:
        choice = ask("番号: ")
        if choice in EVIDENCE_RELATIONS:
            return EVIDENCE_RELATIONS[choice]
        print("正しい番号を入力してください。")


def get_entity(conn, entity_id):
    return conn.execute(
        "SELECT * FROM entities WHERE entity_id = ?",
        (entity_id,)
    ).fetchone()


def get_claim(conn, claim_id):
    return conn.execute(
        "SELECT * FROM claims WHERE claim_id = ?",
        (claim_id,)
    ).fetchone()


def get_passage(conn, passage_id):
    return conn.execute(
        "SELECT * FROM passages WHERE passage_id = ?",
        (passage_id,)
    ).fetchone()


def pause():
    input("\nEnterキーでメニューに戻ります。")


# ==========================================
# エンティティ管理
# ==========================================

def list_entities(conn):
    rows = conn.execute("""
        SELECT entity_id, entity_type, canonical_name, description
        FROM entities
        ORDER BY canonical_name
    """).fetchall()

    print("\n===== 登録済みエンティティ =====")

    if not rows:
        print("登録データはありません。")
        return

    for row in rows:
        print(
            f"[{row['entity_id']}] "
            f"{row['canonical_name']} "
            f"({row['entity_type']})"
        )
        if row["description"]:
            print(f"    {row['description']}")


def search_entities(conn):
    keyword = ask("検索語: ")
    if not keyword:
        return

    rows = conn.execute("""
        SELECT DISTINCT
            e.entity_id,
            e.entity_type,
            e.canonical_name,
            e.description
        FROM entities e
        LEFT JOIN entity_aliases a
            ON a.entity_id = e.entity_id
        WHERE e.canonical_name LIKE ?
           OR e.aliases LIKE ?
           OR a.alias LIKE ?
           OR e.description LIKE ?
        ORDER BY e.canonical_name
    """, tuple([f"%{keyword}%"] * 4)).fetchall()

    print(f"\n===== 検索結果: {len(rows)}件 =====")

    for row in rows:
        print(
            f"[{row['entity_id']}] "
            f"{row['canonical_name']} "
            f"({row['entity_type']})"
        )
        if row["description"]:
            print(f"    {row['description']}")


def register_entity(conn):
    print("\n===== エンティティ登録 =====")

    name = ask("正式名称: ")
    if not name:
        print("名称が必要です。")
        return

    entity_type = choose_entity_type()
    description = ask("説明（省略可）")

    with conn:
        cursor = conn.execute("""
            INSERT INTO entities (
                entity_type,
                canonical_name,
                description
            )
            VALUES (?, ?, ?)
        """, (entity_type, name, description))

    print(f"登録しました。ID: {cursor.lastrowid}")


def edit_entity(conn):
    list_entities(conn)

    entity_id = ask_id("\n編集するID: ")
    if entity_id is False or entity_id is None:
        return

    entity = get_entity(conn, entity_id)
    if not entity:
        print("該当するデータがありません。")
        return

    print(f"\n名称: {entity['canonical_name']}")
    print(f"種別: {entity['entity_type']}")
    print(f"説明: {entity['description'] or ''}")

    name = ask("新しい正式名称（空欄で変更なし）: ",
               entity["canonical_name"])
    description = ask("新しい説明（空欄で変更なし）: ",
                      entity["description"])

    entity_type = entity["entity_type"]

    if ask("種別を変更しますか？ y / n: ").lower() == "y":
        entity_type = choose_entity_type()

    with conn:
        conn.execute("""
            UPDATE entities
            SET canonical_name = ?,
                entity_type = ?,
                description = ?
            WHERE entity_id = ?
        """, (name, entity_type, description, entity_id))

    print("更新しました。")


# ==========================================
# 別名管理
# ==========================================

def register_alias(conn):
    list_entities(conn)

    entity_id = ask_id("\n別名を登録するエンティティID: ")
    if entity_id is False or entity_id is None:
        return

    if not get_entity(conn, entity_id):
        print("該当するエンティティがありません。")
        return

    alias = ask("別名: ")
    if not alias:
        return

    alias_type = ask(
        "別名の種類（nickname / former_name / abbreviation / other）: ",
        "other"
    )

    status = choose_status()

    passage_id = ask_id(
        "根拠となる passage_id（なければ空欄）: ",
        allow_empty=True
    )

    if passage_id is False:
        return

    if passage_id is not None and not get_passage(conn, passage_id):
        print("指定された文章が見つかりません。")
        return

    notes = ask("補足（省略可）: ")

    with conn:
        conn.execute("""
            INSERT INTO entity_aliases (
                entity_id,
                alias,
                alias_type,
                alias_status,
                evidence_passage_id,
                notes
            )
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            entity_id, alias, alias_type, status, passage_id, notes
        ))

    print("別名を登録しました。")


def list_aliases(conn):
    rows = conn.execute("""
        SELECT
            a.alias_id,
            a.alias,
            a.alias_type,
            a.alias_status,
            e.canonical_name
        FROM entity_aliases a
        JOIN entities e ON e.entity_id = a.entity_id
        ORDER BY e.canonical_name, a.alias
    """).fetchall()

    print("\n===== 別名一覧 =====")

    if not rows:
        print("登録データはありません。")
        return

    for row in rows:
        print(
            f"[{row['alias_id']}] {row['canonical_name']} "
            f"← {row['alias']} "
            f"({row['alias_type']}, {row['alias_status']})"
        )


# ==========================================
# 関係性管理
# ==========================================

def register_relation(conn):
    list_entities(conn)

    source_id = ask_id("\n関係元のID: ")
    target_id = ask_id("関係先のID: ")

    if source_id is False or target_id is False:
        return

    if source_id is None or target_id is None:
        return

    source = get_entity(conn, source_id)
    target = get_entity(conn, target_id)

    if not source or not target:
        print("指定されたエンティティが見つかりません。")
        return

    if source_id == target_id:
        print("同一エンティティ間の関係は登録できません。")
        return

    print(f"\n{source['canonical_name']} → {target['canonical_name']}")

    relation_type = ask("関係の種類（例: 所属、同盟、敵対、親族）: ")
    if not relation_type:
        return

    status = choose_status()
    description = ask("関係の説明（省略可）: ")

    with conn:
        cursor = conn.execute("""
            INSERT INTO entity_relations (
                source_entity_id,
                target_entity_id,
                relation_type,
                relation_status,
                description
            )
            VALUES (?, ?, ?, ?, ?)
        """, (
            source_id, target_id, relation_type, status, description
        ))

    print(f"関係性を登録しました。ID: {cursor.lastrowid}")


def list_relations(conn):
    rows = conn.execute("""
        SELECT
            r.relation_id,
            r.relation_type,
            r.relation_status,
            r.description,
            s.canonical_name AS source_name,
            t.canonical_name AS target_name
        FROM entity_relations r
        JOIN entities s ON s.entity_id = r.source_entity_id
        JOIN entities t ON t.entity_id = r.target_entity_id
        ORDER BY r.relation_id
    """).fetchall()

    print("\n===== 関係性一覧 =====")

    if not rows:
        print("登録データはありません。")
        return

    for row in rows:
        print(
            f"[{row['relation_id']}] "
            f"{row['source_name']} → {row['target_name']} "
            f"({row['relation_type']}, {row['relation_status']})"
        )
        if row["description"]:
            print(f"    {row['description']}")


def add_relation_evidence(conn):
    list_relations(conn)

    relation_id = ask_id("\n根拠を追加する関係性ID: ")
    passage_id = ask_id("根拠となる passage_id: ")

    if relation_id is False or passage_id is False:
        return

    if relation_id is None or passage_id is None:
        return

    relation = conn.execute(
        "SELECT 1 FROM entity_relations WHERE relation_id = ?",
        (relation_id,)
    ).fetchone()

    passage = get_passage(conn, passage_id)

    if not relation or not passage:
        print("関係性または根拠文章が見つかりません。")
        return

    note = ask("根拠についての補足（省略可）: ")

    with conn:
        conn.execute("""
            INSERT INTO entity_relation_evidence (
                relation_id, passage_id, evidence_note
            )
            VALUES (?, ?, ?)
        """, (relation_id, passage_id, note))

    print("根拠を追加しました。")


# ==========================================
# 資料表示
# ==========================================

def show_passage(conn, passage_id):
    row = conn.execute("""
        SELECT
            p.passage_id,
            p.content,
            p.speaker,
            p.channel,
            p.occurred_at,
            p.in_world_time,
            s.title,
            s.original_filename,
            s.source_type,
            s.author,
            s.source_date
        FROM passages p
        JOIN sources s ON s.source_id = p.source_id
        WHERE p.passage_id = ?
    """, (passage_id,)).fetchone()

    if not row:
        print("根拠文章が見つかりません。")
        return

    print("\n===== 根拠資料 =====")
    print(f"資料名: {row['title']}")
    print(f"ファイル: {row['original_filename']}")
    print(f"資料種別: {row['source_type']}")
    print(f"資料作成者: {row['author'] or ''}")
    print(f"資料日付: {row['source_date'] or ''}")
    print(f"投稿者: {row['speaker'] or ''}")
    print(f"チャンネル: {row['channel'] or ''}")
    print(f"記録日時: {row['occurred_at'] or ''}")
    print(f"資料内の作中時間: {row['in_world_time'] or ''}")
    print(f"文章ID: {row['passage_id']}")
    print("\n--- 本文 ---")
    print(row["content"])


# ==========================================
# 主張管理
# ==========================================

def list_claims(conn):
    rows = conn.execute("""
        SELECT
            c.claim_id,
            c.claim_text,
            c.claim_status,
            c.valid_from,
            c.valid_until,
            e.canonical_name
        FROM claims c
        LEFT JOIN entities e ON e.entity_id = c.entity_id
        ORDER BY c.claim_id DESC
    """).fetchall()

    print("\n===== 設定・主張一覧 =====")

    if not rows:
        print("登録データはありません。")
        return

    for row in rows:
        print(
            f"\n[{row['claim_id']}] "
            f"{row['canonical_name'] or '対象未設定'}"
        )
        print(f"状態: {row['claim_status']}")
        print(f"内容: {row['claim_text']}")
        if row["valid_from"] or row["valid_until"]:
            print(
                f"作中有効期間: "
                f"{row['valid_from'] or '開始未設定'} ～ "
                f"{row['valid_until'] or '終了未設定'}"
            )


def register_claim(conn):
    list_entities(conn)

    entity_id = ask_id(
        "\n主張の対象となるエンティティID（空欄で未設定）: ",
        allow_empty=True
    )

    if entity_id is False:
        return

    if entity_id is not None and not get_entity(conn, entity_id):
        print("該当するエンティティがありません。")
        return

    claim_text = ask("設定・主張の内容: ")
    if not claim_text:
        return

    status = choose_status()

    print("\n作中時間（自由記述）")
    valid_from = ask("有効開始時点（例: 王国暦100年）: ")
    valid_until = ask("有効終了時点（未設定なら空欄）: ")
    time_note = ask("時間に関する補足（省略可）: ")

    print("\n旧方式の単一出典（任意）")
    passage_id = ask_id(
        "passage_id（なければ空欄）: ",
        allow_empty=True
    )

    if passage_id is False:
        return

    if passage_id is not None and not get_passage(conn, passage_id):
        print("指定された文章が見つかりません。")
        return

    with conn:
        cursor = conn.execute("""
            INSERT INTO claims (
                entity_id,
                passage_id,
                claim_text,
                claim_status,
                valid_from,
                valid_until,
                time_note
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            entity_id,
            passage_id,
            claim_text,
            status,
            valid_from,
            valid_until,
            time_note
        ))

    print(f"主張を登録しました。ID: {cursor.lastrowid}")


def edit_claim(conn):
    list_claims(conn)

    claim_id = ask_id("\n編集する主張ID: ")
    if claim_id is False or claim_id is None:
        return

    row = get_claim(conn, claim_id)

    if not row:
        print("主張が見つかりません。")
        return

    print("\n現在の内容:")
    print(row["claim_text"])
    print(f"状態: {row['claim_status']}")
    print(f"有効開始: {row['valid_from'] or ''}")
    print(f"有効終了: {row['valid_until'] or ''}")
    print(f"時間補足: {row['time_note'] or ''}")

    text = ask(
        "新しい内容（変更しない場合は空欄）: ",
        row["claim_text"]
    )

    status = row["claim_status"]
    if ask("状態を変更しますか？ y / n: ").lower() == "y":
        status = choose_status()

    entity_id = row["entity_id"]

    if ask("対象エンティティを変更しますか？ y / n: ").lower() == "y":
        list_entities(conn)
        entity_id = ask_id(
            "新しいエンティティID（空欄なら未設定）: ",
            allow_empty=True
        )

        if entity_id is False:
            return

        if entity_id is not None and not get_entity(conn, entity_id):
            print("指定されたエンティティがありません。")
            return

    passage_id = row["passage_id"]

    if ask("旧方式の単一出典を変更しますか？ y / n: ").lower() == "y":
        passage_id = ask_id(
            "新しい passage_id（空欄なら未設定）: ",
            allow_empty=True
        )

        if passage_id is False:
            return

        if passage_id is not None and not get_passage(conn, passage_id):
            print("指定された文章がありません。")
            return

    print("\n作中時間を編集しますか？")
    change_time = ask("y / n: ").lower()

    valid_from = row["valid_from"]
    valid_until = row["valid_until"]
    time_note = row["time_note"]

    if change_time == "y":
        valid_from = ask(
            "有効開始時点（空欄で未設定）: "
        )
        valid_until = ask(
            "有効終了時点（空欄で未設定）: "
        )
        time_note = ask(
            "時間に関する補足（空欄で未設定）: "
        )

    with conn:
        conn.execute("""
            UPDATE claims
            SET claim_text = ?,
                claim_status = ?,
                entity_id = ?,
                passage_id = ?,
                valid_from = ?,
                valid_until = ?,
                time_note = ?
            WHERE claim_id = ?
        """, (
            text,
            status,
            entity_id,
            passage_id,
            valid_from,
            valid_until,
            time_note,
            claim_id
        ))

    print("更新しました。変更履歴も自動保存されています。")


# ==========================================
# 証拠管理
# ==========================================

def register_claim_evidence(conn):
    list_claims(conn)

    claim_id = ask_id("\n証拠を追加する主張ID: ")
    if claim_id is False or claim_id is None:
        return

    if not get_claim(conn, claim_id):
        print("主張が見つかりません。")
        return

    passage_id = ask_id("根拠となる passage_id: ")
    if passage_id is False or passage_id is None:
        return

    passage = get_passage(conn, passage_id)

    if not passage:
        print("指定された文章が見つかりません。")
        return

    print("\n登録する資料の内容を確認します。")
    show_passage(conn, passage_id)

    relation = choose_evidence_relation()
    note = ask("この資料が根拠となる理由・補足: ")

    with conn:
        cursor = conn.execute("""
            INSERT INTO claim_evidence (
                claim_id,
                passage_id,
                evidence_relation,
                evidence_note
            )
            VALUES (?, ?, ?, ?)
        """, (claim_id, passage_id, relation, note))

    print(f"証拠を登録しました。ID: {cursor.lastrowid}")


def list_claim_evidence(conn):
    list_claims(conn)

    claim_id = ask_id("\n証拠を表示する主張ID: ")
    if claim_id is False or claim_id is None:
        return

    if not get_claim(conn, claim_id):
        print("主張が見つかりません。")
        return

    rows = conn.execute("""
        SELECT
            ce.evidence_id,
            ce.passage_id,
            ce.evidence_relation,
            ce.evidence_note,
            ce.recorded_at,
            s.title,
            s.original_filename
        FROM claim_evidence ce
        JOIN passages p ON p.passage_id = ce.passage_id
        JOIN sources s ON s.source_id = p.source_id
        WHERE ce.claim_id = ?
        ORDER BY ce.evidence_id
    """, (claim_id,)).fetchall()

    print(f"\n===== 主張 ID {claim_id} の証拠一覧 =====")

    if not rows:
        print("証拠は登録されていません。")
        return

    for row in rows:
        print(f"\n証拠ID: {row['evidence_id']}")
        print(f"資料名: {row['title']}")
        print(f"ファイル: {row['original_filename']}")
        print(f"文章ID: {row['passage_id']}")
        print(f"関係: {row['evidence_relation']}")
        print(f"登録日時: {row['recorded_at']}")
        print(f"補足: {row['evidence_note'] or ''}")


def edit_claim_evidence(conn):
    list_claim_evidence(conn)

    evidence_id = ask_id("\n編集する証拠ID: ")
    if evidence_id is False or evidence_id is None:
        return

    row = conn.execute("""
        SELECT * FROM claim_evidence
        WHERE evidence_id = ?
    """, (evidence_id,)).fetchone()

    if not row:
        print("証拠が見つかりません。")
        return

    print(f"\n現在の関係: {row['evidence_relation']}")
    print(f"現在の補足: {row['evidence_note'] or ''}")

    print("\n関係を変更しますか？")
    relation = row["evidence_relation"]

    if ask("y / n: ").lower() == "y":
        relation = choose_evidence_relation()

    print("\n補足を変更しますか？")
    note = row["evidence_note"]

    if ask("y / n: ").lower() == "y":
        note = ask("新しい補足（空欄で削除）: ")

    with conn:
        conn.execute("""
            UPDATE claim_evidence
            SET evidence_relation = ?,
                evidence_note = ?
            WHERE evidence_id = ?
        """, (relation, note, evidence_id))

    print("証拠情報を更新しました。履歴も保存されています。")


def show_claim_evidence_history(conn):
    evidence_id = ask_id("履歴を確認する証拠ID: ")
    if evidence_id is False or evidence_id is None:
        return

    rows = conn.execute("""
        SELECT *
        FROM claim_evidence_history
        WHERE evidence_id = ?
        ORDER BY history_id
    """, (evidence_id,)).fetchall()

    print("\n===== 証拠の変更履歴 =====")

    if not rows:
        print("履歴はありません。")
        return

    for row in rows:
        print(f"\n履歴ID: {row['history_id']}")
        print(f"操作: {row['action']}")
        print(f"日時: {row['changed_at']}")

        if row["action"] == "insert":
            print(f"主張ID: {row['new_claim_id']}")
            print(f"文章ID: {row['new_passage_id']}")
            print(f"関係: {row['new_relation']}")
            print(f"補足: {row['new_note'] or ''}")

        elif row["action"] == "update":
            print(
                f"関係: {row['old_relation']} "
                f"→ {row['new_relation']}"
            )
            print(
                f"文章ID: {row['old_passage_id']} "
                f"→ {row['new_passage_id']}"
            )
            print(f"変更前補足: {row['old_note'] or ''}")
            print(f"変更後補足: {row['new_note'] or ''}")

        elif row["action"] == "delete":
            print(f"削除された主張ID: {row['old_claim_id']}")
            print(f"削除された文章ID: {row['old_passage_id']}")
            print(f"関係: {row['old_relation']}")
            print(f"補足: {row['old_note'] or ''}")


# ==========================================
# 主張詳細・履歴
# ==========================================

def show_claim_detail(conn):
    list_claims(conn)

    claim_id = ask_id("\n詳細を表示する主張ID: ")
    if claim_id is False or claim_id is None:
        return

    row = conn.execute("""
        SELECT
            c.*,
            e.canonical_name
        FROM claims c
        LEFT JOIN entities e ON e.entity_id = c.entity_id
        WHERE c.claim_id = ?
    """, (claim_id,)).fetchone()

    if not row:
        print("主張が見つかりません。")
        return

    print("\n================================")
    print("主張の詳細")
    print("================================")
    print(f"ID: {row['claim_id']}")
    print(f"対象: {row['canonical_name'] or '未設定'}")
    print(f"状態: {row['claim_status']}")
    print(f"登録日時: {row['recorded_at']}")
    print(f"内容: {row['claim_text']}")

    print("\n--- 作中時間 ---")
    print(f"有効開始: {row['valid_from'] or '未設定'}")
    print(f"有効終了: {row['valid_until'] or '未設定'}")
    print(f"時間補足: {row['time_note'] or 'なし'}")

    if row["passage_id"] is not None:
        print("\n--- 旧方式の単一出典 ---")
        show_passage(conn, row["passage_id"])

    print("\n--- 複数証拠 ---")

    evidence = conn.execute("""
        SELECT
            ce.evidence_id,
            ce.passage_id,
            ce.evidence_relation,
            ce.evidence_note,
            s.title
        FROM claim_evidence ce
        JOIN passages p ON p.passage_id = ce.passage_id
        JOIN sources s ON s.source_id = p.source_id
        WHERE ce.claim_id = ?
        ORDER BY ce.evidence_id
    """, (claim_id,)).fetchall()

    if not evidence:
        print("証拠は登録されていません。")

    for item in evidence:
        print(f"\n証拠ID: {item['evidence_id']}")
        print(f"資料: {item['title']}")
        print(f"文章ID: {item['passage_id']}")
        print(f"関係: {item['evidence_relation']}")
        print(f"補足: {item['evidence_note'] or ''}")


def show_claim_history(conn):
    claim_id = ask_id("履歴を確認する主張ID: ")
    if claim_id is False or claim_id is None:
        return

    rows = conn.execute("""
        SELECT *
        FROM claim_history
        WHERE claim_id = ?
        ORDER BY history_id
    """, (claim_id,)).fetchall()

    print("\n===== 主張の変更履歴 =====")

    if not rows:
        print("履歴はありません。")
        return

    for row in rows:
        print(f"\n履歴ID: {row['history_id']}")
        print(f"操作: {row['action']}")
        print(f"日時: {row['changed_at']}")

        if row["action"] == "insert":
            print(f"登録内容: {row['new_claim_text']}")
            print(f"登録状態: {row['new_claim_status']}")
            print(f"有効開始: {row['new_valid_from'] or ''}")
            print(f"有効終了: {row['new_valid_until'] or ''}")
            print(f"時間補足: {row['new_time_note'] or ''}")

        elif row["action"] == "update":
            print(f"変更前: {row['old_claim_text']}")
            print(f"変更後: {row['new_claim_text']}")
            print(
                f"状態: {row['old_claim_status']} "
                f"→ {row['new_claim_status']}"
            )
            print(
                f"有効開始: {row['old_valid_from'] or ''} "
                f"→ {row['new_valid_from'] or ''}"
            )
            print(
                f"有効終了: {row['old_valid_until'] or ''} "
                f"→ {row['new_valid_until'] or ''}"
            )
            print(
                f"時間補足: {row['old_time_note'] or ''} "
                f"→ {row['new_time_note'] or ''}"
            )

        elif row["action"] == "delete":
            print(f"削除内容: {row['old_claim_text']}")
            print(f"削除時の状態: {row['old_claim_status']}")
            print(f"有効開始: {row['old_valid_from'] or ''}")
            print(f"有効終了: {row['old_valid_until'] or ''}")
            print(f"時間補足: {row['old_time_note'] or ''}")


# ==========================================
# メニュー
# ==========================================

def main():
    if not DB_PATH.exists():
        print("データベースが見つかりません。")
        return

    conn = connect()

    try:
        print("\n================================")
        print(" BLESSINGWORLD - LEGACY -")
        print(" ENTITY MANAGER v2.0")
        print("================================")

        while True:
            print("""
--- エンティティ ---
1. エンティティ登録
2. エンティティ一覧
3. エンティティ検索
4. エンティティ編集

--- 別名 ---
5. 別名登録
6. 別名一覧

--- 関係性 ---
7. 関係性登録
8. 関係性一覧
9. 関係性の根拠追加

--- 主張・設定 ---
10. 設定・主張登録
11. 設定・主張一覧
12. 設定・主張の詳細
13. 設定・主張編集
14. 設定・主張の変更履歴

--- 証拠管理 ---
15. 主張に証拠を追加
16. 主張ごとの証拠一覧
17. 証拠の編集
18. 証拠の変更履歴

0. 終了
""")

            choice = ask("操作番号: ")

            try:
                if choice == "1":
                    register_entity(conn)
                elif choice == "2":
                    list_entities(conn)
                elif choice == "3":
                    search_entities(conn)
                elif choice == "4":
                    edit_entity(conn)
                elif choice == "5":
                    register_alias(conn)
                elif choice == "6":
                    list_aliases(conn)
                elif choice == "7":
                    register_relation(conn)
                elif choice == "8":
                    list_relations(conn)
                elif choice == "9":
                    add_relation_evidence(conn)
                elif choice == "10":
                    register_claim(conn)
                elif choice == "11":
                    list_claims(conn)
                elif choice == "12":
                    show_claim_detail(conn)
                elif choice == "13":
                    edit_claim(conn)
                elif choice == "14":
                    show_claim_history(conn)
                elif choice == "15":
                    register_claim_evidence(conn)
                elif choice == "16":
                    list_claim_evidence(conn)
                elif choice == "17":
                    edit_claim_evidence(conn)
                elif choice == "18":
                    show_claim_evidence_history(conn)
                elif choice == "0":
                    print("終了します。")
                    break
                else:
                    print("正しい番号を入力してください。")

            except sqlite3.IntegrityError as error:
                print(f"\nデータ整合性エラー: {error}")
            except sqlite3.Error as error:
                print(f"\nデータベースエラー: {error}")
            except (ValueError, TypeError) as error:
                print(f"\n入力エラー: {error}")

    finally:
        conn.close()


if __name__ == "__main__":
    main()
