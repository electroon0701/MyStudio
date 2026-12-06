#!/usr/bin/env python3
"""BLESSINGWORLD - LEGACY - 通常ファイル専用インポーター。

Discord取込・FTS修復は行わない。
既定モードは plan。import は明示指定が必要。
"""
import argparse
import hashlib
import os
import re
import sqlite3
import unicodedata
from pathlib import Path

import config
from charset_normalizer import from_bytes
from sudachipy import dictionary, tokenizer
from docx import Document
import pymupdf


MAX_CHARS = 1200
SUPPORTED = {".txt", ".md", ".markdown", ".docx", ".pdf"}
TOKENIZER = dictionary.Dictionary().tokenizer()
SPLIT_MODE = tokenizer.Tokenizer.SplitMode.A
SOURCE_TYPES = {
    ".txt": "txt", ".md": "markdown", ".markdown": "markdown",
    ".docx": "docx", ".pdf": "pdf",
}

LOCATION_DDL = """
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

def sha256(data):
    return hashlib.sha256(data).hexdigest()

def tokenize_text(text):
    excluded = {"助詞", "助動詞", "補助記号", "記号"}
    words = []
    for m in TOKENIZER.tokenize(text, SPLIT_MODE):
        if m.part_of_speech()[0] in excluded:
            continue
        word = m.normalized_form().strip()
        if word:
            words.append(word)
    return " ".join(words)

def safe_chunks(text, limit=MAX_CHARS):
    """原文を保持し、改行・空白・文末を優先して安全に分割する。"""
    if not text:
        return []
    if limit < 1:
        raise ValueError("分割上限は1以上で指定してください")

    chunks = []
    start = 0
    length = len(text)

    while start < length:
        end = min(start + limit, length)

        if end < length:
            floor = start + max(1, limit // 2)
            candidates = [
                text.rfind("\\n", floor, end),
                text.rfind(" ", floor, end),
                text.rfind("　", floor, end),
                text.rfind("。", floor, end) + 1,
                text.rfind("！", floor, end) + 1,
                text.rfind("？", floor, end) + 1,
                text.rfind("!", floor, end) + 1,
                text.rfind("?", floor, end) + 1,
            ]
            valid = [p for p in candidates if p > start]
            if valid:
                end = max(valid)

            while end > start and end < length and unicodedata.combining(text[end]):
                end -= 1

            # 結合文字列が分割上限を超える場合は、まとまりの終端まで含める
            if end == start:
                end = min(start + limit, length)
                while end < length and unicodedata.combining(text[end]):
                    end += 1

        if end <= start:
            raise RuntimeError("文章分割位置が進みません")

        chunks.append(text[start:end])
        start = end

    return chunks

def split_document(blocks):
    passages = []
    for block in blocks:
        if block and block.strip():
            passages.extend(safe_chunks(block))
    return passages

def decode_text(data):
    result = from_bytes(data).best()
    if result is None:
        raise ValueError("文字コードを判定できません")
    text = str(result)
    if "\x00" in text:
        raise ValueError("テキストとして読めないバイナリデータです")
    if "\ufffd" in text:
        raise ValueError("文字コード変換時の置換文字を検出しました")
    return text

def extract_txt(path):
    text = decode_text(path.read_bytes())
    # 原文の改行・空白を落とさないよう、TXT/MDは全体を一つの本文として保持する
    return ([text] if text.strip() else []), []

def _paragraph_text(paragraphs):
    return [p.text for p in paragraphs if p.text and p.text.strip()]

def extract_docx(path):
    doc = Document(str(path))
    blocks = []
    warnings = []

    blocks.extend(_paragraph_text(doc.paragraphs))
    for table in doc.tables:
        for row in table.rows:
            cells = []
            for cell in row.cells:
                value = "\n".join(_paragraph_text(cell.paragraphs))
                if value:
                    cells.append(value)
            if cells:
                blocks.append(" | ".join(cells))

    # ヘッダー・フッターの通常テキストも取得
    for section_no, section in enumerate(doc.sections, start=1):
        for label, part in (("header", section.header), ("footer", section.footer)):
            values = _paragraph_text(part.paragraphs)
            if values:
                blocks.append(f"【DOCX {label} {section_no}】\n" + "\n".join(values))
            for table in part.tables:
                for row in table.rows:
                    vals = [c.text.strip() for c in row.cells if c.text.strip()]
                    if vals:
                        blocks.append(" | ".join(vals))

    # 画像・図形等はテキスト化できない可能性があるため、部分抽出扱い
    if doc.inline_shapes:
        warnings.append(f"DOCX内に画像・図形が{len(doc.inline_shapes)}件あります")
    xml = doc.element.body.xml
    if "w:footnoteReference" in xml or "w:endnoteReference" in xml:
        warnings.append("脚注または文末脚注があります（本文抽出対象外）")
    if "w:commentRangeStart" in xml or "w:commentReference" in xml:
        warnings.append("コメントがあります（本文抽出対象外）")
    if "w:txbxContent" in xml:
        warnings.append("テキストボックスがあります（抽出漏れの可能性）")
    return blocks, warnings

def extract_pdf(path):
    blocks = []
    warnings = []
    with pymupdf.open(str(path)) as doc:
        if doc.is_encrypted:
            raise ValueError("暗号化PDFは読み取れません")
        if doc.page_count == 0:
            raise ValueError("PDFにページがありません")
        for number, page in enumerate(doc, start=1):
            text = page.get_text("text") or ""
            if text.count("\ufffd") >= 3:
                raise ValueError(f"PDF {number}ページで文字化けを検出しました")
            images = page.get_images(full=True)
            if not text.strip():
                if images:
                    warnings.append(f"PDF {number}ページは画像のみで、文字を抽出できません")
                else:
                    warnings.append(f"PDF {number}ページからテキストを抽出できません")
                continue
            if images:
                warnings.append(f"PDF {number}ページに画像があります（画像内文字は未抽出の可能性）")
            blocks.append(f"【PDFページ {number}】\n{text.rstrip()}")
    return blocks, warnings

def extract_file(path):
    ext = path.suffix.lower()
    if ext in {".txt", ".md", ".markdown"}:
        return extract_txt(path)
    if ext == ".docx":
        return extract_docx(path)
    if ext == ".pdf":
        return extract_pdf(path)
    raise ValueError(f"未対応のファイル形式です: {ext or '(拡張子なし)'}")

def checked_file(path, root):
    root_input = Path(root).expanduser()
    root_absolute = Path(os.path.abspath(root_input))

    # resolve()より先に、原本フォルダーまでの階層を検査
    for part in (root_absolute, *root_absolute.parents):
        if part.is_symlink():
            raise ValueError(f"原本パスにシンボリックリンクがあります: {part}")

    candidate = Path(os.path.abspath(path))

    try:
        lexical_relative = candidate.relative_to(root_absolute)
    except ValueError:
        raise ValueError(f"原本フォルダー外のパスです: {path}")

    current = root_absolute
    for part in lexical_relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"シンボリックリンクを含むパスです: {current}")

    resolved_root = root_absolute.resolve(strict=True)
    resolved = candidate.resolve(strict=True)

    try:
        resolved.relative_to(resolved_root)
    except ValueError:
        raise ValueError(f"解決後のパスが原本フォルダー外です: {path}")

    if not resolved.is_file():
        raise ValueError(f"通常ファイルではありません: {path}")

    return resolved

def validate_schema(conn):
    required = {
        "sources": {"source_id","source_type","title","original_filename","source_hash","relative_path","byte_size"},
        "passages": {"passage_id","source_id","sequence_no","content"},
        "passages_ja_fts": {"tokens","passage_id"},
        "source_locations": {"source_id","relative_path","original_filename","source_type","byte_size","first_seen_at","last_seen_at"},
    }
    for table, expected in required.items():
        rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        actual = {r[1] for r in rows}
        missing = expected - actual
        if missing:
            raise RuntimeError(f"{table} に必要な列がありません: {', '.join(sorted(missing))}")
    conn.execute("SELECT * FROM passages_ja_fts LIMIT 0")

def inspect_one(path, root, conn=None, acknowledge_partial=False):
    path = checked_file(path, root)
    ext = path.suffix.lower()
    if ext not in SUPPORTED:
        raise ValueError(f"未対応のファイル形式です: {ext or '(拡張子なし)'}")
    data = path.read_bytes()
    if not data:
        raise ValueError("空ファイルです")
    digest = sha256(data)
    relative = path.relative_to(root.resolve()).as_posix()
    blocks, warnings = extract_file(path)
    passages = split_document(blocks)
    if not passages:
        raise ValueError("検索可能な文章を抽出できませんでした")
    if warnings and not acknowledge_partial:
        raise ValueError("部分抽出の可能性があるため保留: " + " / ".join(warnings))
    return {
        "path": path, "relative": relative, "data": data, "hash": digest,
        "warnings": warnings, "passages": passages, "source_type": SOURCE_TYPES[ext]
    }

def import_one(conn, item):
    """source/location/passages/FTSを1トランザクションで登録する。"""
    relative = item["relative"]
    digest = item["hash"]
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute(
            "SELECT source_id FROM sources WHERE source_hash=? LIMIT 1", (digest,)
        ).fetchone()
        if existing:
            source_id = existing[0]
            location = conn.execute("""
                SELECT location_id FROM source_locations
                WHERE source_id=? AND relative_path=?
            """, (source_id, relative)).fetchone()
            if location:
                conn.execute("""
                    UPDATE source_locations
                    SET last_seen_at=CURRENT_TIMESTAMP
                    WHERE location_id=?
                """, (location[0],))
                conn.commit()
                return "SKIP"
            conn.execute("""
                INSERT INTO source_locations (
                    source_id, relative_path, original_filename,
                    source_type, byte_size
                ) VALUES (?, ?, ?, ?, ?)
            """, (source_id, relative, item["path"].name,
                  item["source_type"], len(item["data"])))
            conn.commit()
            return "LOCATION"

        cur = conn.execute("""
            INSERT INTO sources (
                source_type, title, original_filename,
                source_hash, relative_path, byte_size
            ) VALUES (?, ?, ?, ?, ?, ?)
        """, (item["source_type"], item["path"].stem, item["path"].name,
              digest, relative, len(item["data"])))
        source_id = cur.lastrowid

        conn.execute("""
            INSERT INTO source_locations (
                source_id, relative_path, original_filename,
                source_type, byte_size
            ) VALUES (?, ?, ?, ?, ?)
        """, (source_id, relative, item["path"].name,
              item["source_type"], len(item["data"])))

        for seq, content in enumerate(item["passages"], start=1):
            cur = conn.execute("""
                INSERT INTO passages (source_id, sequence_no, content)
                VALUES (?, ?, ?)
            """, (source_id, seq, content))
            conn.execute("""
                INSERT INTO passages_ja_fts(tokens, passage_id)
                VALUES (?, ?)
            """, (tokenize_text(content), cur.lastrowid))
        conn.commit()
        return "OK"
    except Exception:
        conn.rollback()
        raise

def discover_files(root):
    found = []
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if not d.startswith(".") and not (Path(directory)/d).is_symlink()]
        for name in files:
            if name.startswith("."):
                continue
            candidate = Path(directory) / name
            found.append(candidate)
    return sorted(found)

def main():
    parser = argparse.ArgumentParser(description="通常ファイル専用取込")
    parser.add_argument("--mode", choices=("check","plan","import"), default="plan")
    parser.add_argument("--ack-partial", action="store_true",
                        help="画像・脚注等を含む部分抽出の可能性を明示的に許可")
    args = parser.parse_args()

    root = Path(
        os.path.abspath(
            Path(os.environ.get(
                "BLESSINGWORLD_ORIGINALS",
                str(config.BASE_DIR / "originals")
            )).expanduser()
        )
    )
    db_path = config.DATABASE_PATH
    print("===== 通常ファイル専用インポーター =====")
    print(f"モード: {args.mode}")
    print(f"DB: {db_path}")
    print(f"原本: {root}")
    print(f"部分抽出許可: {'あり' if args.ack_partial else 'なし'}")

    if not db_path.exists():
        raise FileNotFoundError(f"DBがありません: {db_path}")
    if config.is_production_database(db_path) or not config.is_test_database(db_path):
        raise PermissionError("テストDB以外では実行できません")
    if root.is_symlink():
        raise PermissionError("原本フォルダー自体がシンボリックリンクです")
    if not root.is_dir():
        raise FileNotFoundError(f"原本フォルダーがありません: {root}")

    conn = config.connect_database(readonly=(args.mode != "import"))
    try:
        validate_schema(conn)
        files = discover_files(root)
        print(f"対象候補: {len(files)}")
        prepared = []
        errors = []
        for path in files:
            try:
                item = inspect_one(path, root, acknowledge_partial=args.ack_partial)
                prepared.append(item)
                if item["warnings"]:
                    print(f"[PARTIAL ACK] {item['relative']}: {' / '.join(item['warnings'])}")
            except Exception as exc:
                errors.append((path, str(exc)))
                print(f"[保留] {path}: {exc}")

        if args.mode == "check":
            print(f"検査成功: {len(prepared)} / 保留・エラー: {len(errors)}")
            return
        if args.mode == "plan":
            planned_hashes = {}
            for item in prepared:
                digest = item["hash"]
                known = conn.execute(
                    "SELECT source_id FROM sources WHERE source_hash=? LIMIT 1",
                    (digest,)
                ).fetchone()

                if known:
                    label = "既存内容"
                elif digest in planned_hashes:
                    label = "同一内容・保存場所追加予定"
                else:
                    label = "新規候補"
                    planned_hashes[digest] = item["relative"]

                print(
                    f"[{label}] {item['relative']} "
                    f"({len(item['passages'])} passages)"
                )
            print(f"計画対象: {len(prepared)} / 保留・エラー: {len(errors)}")
            print("計画のみです。DBへの書き込みはありません。")
            return
        if not prepared:
            print("取込対象がありません。")
            return
        answer = input(f"{len(prepared)}件をこのテストDBへ取り込みます。続行する場合は IMPORT と入力: ")
        if answer.strip() != "IMPORT":
            print("中止しました。")
            return
        counts = {"OK":0, "LOCATION":0, "SKIP":0, "ERROR":0}
        for item in prepared:
            try:
                result = import_one(conn, item)
                counts[result] += 1
                print(f"[{result}] {item['relative']}")
            except Exception as exc:
                counts["ERROR"] += 1
                print(f"[ERROR] {item['relative']}: {exc}")
        print("===== 取込結果 =====")
        for key, value in counts.items():
            print(f"{key}: {value}")
        print(f"事前保留・エラー: {len(errors)}")
    finally:
        conn.close()

if __name__ == "__main__":
    main()
