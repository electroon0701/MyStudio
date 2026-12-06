
from pathlib import Path
import sqlite3
from sudachipy import dictionary, tokenizer

import config

BASE_DIR = config.BASE_DIR
DATABASE_PATH = config.DATABASE_PATH

# SudachiPyの分割モードAを使用
sudachi = dictionary.Dictionary().create()
mode = tokenizer.Tokenizer.SplitMode.A


def tokenize_text(text):
    """文章を日本語の検索用単語に変換する。"""
    result = []

    for morpheme in sudachi.tokenize(text, mode):
        # 助詞・助動詞・記号などは検索語から除外
        pos = morpheme.part_of_speech()[0]

        if pos in ("助詞", "助動詞", "補助記号", "記号"):
            continue

        word = morpheme.normalized_form().strip()

        if word:
            result.append(word)

    return " ".join(result)


def main():
    conn = config.connect_database(readonly=False)

    try:
        # 既存の原文を取得
        passages = conn.execute(
            "SELECT passage_id, content FROM passages ORDER BY passage_id"
        ).fetchall()

        print(f"対象文章数: {len(passages)}")
        print("日本語解析を開始します...")

        indexed = 0
        empty = 0

        # 一括処理。失敗時は変更を取り消す
        with conn:
            # 検索用インデックスだけを再構築
            conn.execute("DELETE FROM passages_ja_fts")

            for passage_id, content in passages:
                tokens = tokenize_text(content)

                if not tokens:
                    empty += 1
                    continue

                conn.execute(
                    """
                    INSERT INTO passages_ja_fts(tokens, passage_id)
                    VALUES (?, ?)
                    """,
                    (tokens, passage_id)
                )

                indexed += 1

        print()
        print("================================")
        print("日本語インデックス構築完了")
        print("================================")
        print(f"対象文章: {len(passages)}")
        print(f"登録成功: {indexed}")
        print(f"空データ: {empty}")
        print("原文: 変更なし")

    finally:
        conn.close()


if __name__ == "__main__":
    main()

