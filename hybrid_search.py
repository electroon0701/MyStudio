"""
BLESSINGWORLD - LEGACY -
Stage 2-I: Hybrid Search Engine

意味検索・キャッシュ検証・Ollama接続・RRF順位統合を担当する。
SQLiteへの書き込みは行わない。
"""

import hashlib
import json
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np


# ============================================================
# 固定設定
# ============================================================

BASE_DIR = Path(__file__).resolve().parent

CACHE_PATH = BASE_DIR / "tmp" / "stage2e_combined_20261206.npz"

OLLAMA_TAGS_URL = "http://127.0.0.1:11434/api/tags"
OLLAMA_EMBED_URL = "http://127.0.0.1:11434/api/embed"

MODEL_NAME = "qwen3-embedding:0.6b"
EXPECTED_MODEL_DIGEST = (
    "ac6da0dfba84a81fdbfbaf330198c33"
    "cd77c4cdfc53e8bc50eb581914a15621d"
)

EXPECTED_DB_SHA256 = (
    "e991d896a1667041ac25cc54c8086f3c"
    "850dfb8d0d566305e456f2ed18b92871"
)

EXPECTED_CANDIDATE_COUNT = 8546
EXPECTED_DIMENSION = 1024

EXPECTED_KIND_COUNTS = {
    "long": 415,
    "short_context": 8131,
}

RRF_K = 20
SEMANTIC_WEIGHT = 2.0
FTS_WEIGHT = 1.0
FTS_DEPTH = 1000

HTTP_TIMEOUT = 120
VECTOR_NORM_TOLERANCE = 0.001

_CACHE = None


class HybridSearchUnavailable(RuntimeError):
    """意味検索を安全に実行できない場合の例外。"""


# ============================================================
# 基本検証
# ============================================================

def sha256_file(path):
    """ファイルのSHA256を計算する。"""

    digest = hashlib.sha256()

    with open(path, "rb") as file:
        for block in iter(
            lambda: file.read(1024 * 1024),
            b""
        ):
            digest.update(block)

    return digest.hexdigest()


def _load_cache():
    """既存の意味検索キャッシュを読み込んで検証する。"""

    global _CACHE

    if _CACHE is not None:
        return _CACHE

    if not CACHE_PATH.is_file():
        raise HybridSearchUnavailable(
            "意味検索キャッシュが見つかりません。"
        )

    try:
        with np.load(CACHE_PATH, allow_pickle=False) as data:
            required = {
                "passage_ids",
                "candidate_kinds",
                "vectors",
            }

            if not required.issubset(set(data.files)):
                raise HybridSearchUnavailable(
                    "キャッシュに必要な配列がありません。"
                )

            passage_ids = data["passage_ids"].astype(
                np.int64,
                copy=True
            )

            candidate_kinds = data["candidate_kinds"].astype(
                str,
                copy=True
            )

            vectors = data["vectors"].astype(
                np.float32,
                copy=True
            )

    except HybridSearchUnavailable:
        raise

    except Exception as error:
        raise HybridSearchUnavailable(
            f"意味検索キャッシュを読み込めません: {error}"
        ) from error

    if passage_ids.shape != (EXPECTED_CANDIDATE_COUNT,):
        raise HybridSearchUnavailable(
            "候補IDの件数が想定と一致しません。"
        )

    if candidate_kinds.shape != (EXPECTED_CANDIDATE_COUNT,):
        raise HybridSearchUnavailable(
            "候補種別の件数が想定と一致しません。"
        )

    if vectors.shape != (
        EXPECTED_CANDIDATE_COUNT,
        EXPECTED_DIMENSION
    ):
        raise HybridSearchUnavailable(
            "ベクトルの形状が想定と一致しません。"
        )

    if len(np.unique(passage_ids)) != len(passage_ids):
        raise HybridSearchUnavailable(
            "候補IDに重複があります。"
        )

    if np.any(passage_ids <= 0):
        raise HybridSearchUnavailable(
            "不正な候補IDがあります。"
        )

    if not np.isfinite(vectors).all():
        raise HybridSearchUnavailable(
            "ベクトルにNaNまたはInfがあります。"
        )

    kinds, counts = np.unique(
        candidate_kinds,
        return_counts=True
    )

    actual_kind_counts = {
        str(kind): int(count)
        for kind, count in zip(kinds, counts)
    }

    if actual_kind_counts != EXPECTED_KIND_COUNTS:
        raise HybridSearchUnavailable(
            "候補種別の内訳が基準と一致しません。"
        )

    norms = np.linalg.norm(vectors, axis=1)

    if (
        np.any(norms < 1.0 - VECTOR_NORM_TOLERANCE)
        or np.any(norms > 1.0 + VECTOR_NORM_TOLERANCE)
    ):
        raise HybridSearchUnavailable(
            "候補ベクトルの正規化状態が異常です。"
        )

    _CACHE = {
        "passage_ids": passage_ids,
        "vectors": vectors,
        "candidate_set": set(map(int, passage_ids)),
    }

    return _CACHE


def _validate_database(conn, database_path):
    """DBの同一性と候補IDの存在を確認する。"""

    path = Path(database_path).expanduser().resolve()

    if not path.is_file():
        raise HybridSearchUnavailable(
            "検索対象DBが存在しません。"
        )

    actual_sha = sha256_file(path)

    if actual_sha != EXPECTED_DB_SHA256:
        raise HybridSearchUnavailable(
            "DBのSHA256が意味検索キャッシュの基準と異なります。"
        )

    cache = _load_cache()
    passage_ids = cache["passage_ids"]

    # SQLiteのバインド変数上限を考慮して分割する。
    for start in range(0, len(passage_ids), 500):
        batch = passage_ids[start:start + 500]
        placeholders = ",".join("?" for _ in batch)

        rows = conn.execute(
            f"""
            SELECT passage_id
            FROM passages
            WHERE passage_id IN ({placeholders})
            """,
            tuple(map(int, batch))
        ).fetchall()

        found = {int(row[0]) for row in rows}
        expected = set(map(int, batch))

        if found != expected:
            raise HybridSearchUnavailable(
                "キャッシュ候補IDとDBのpassage_idが一致しません。"
            )

    return cache


# ============================================================
# Ollama接続
# ============================================================

def _get_model_digest():
    """Ollamaに登録されているモデルの実体を確認する。"""

    request = urllib.request.Request(
        OLLAMA_TAGS_URL,
        headers={"Accept": "application/json"},
        method="GET"
    )

    try:
        with urllib.request.urlopen(
            request,
            timeout=10
        ) as response:
            payload = json.loads(
                response.read().decode("utf-8")
            )

    except Exception as error:
        raise HybridSearchUnavailable(
            f"Ollamaに接続できません: {error}"
        ) from error

    for model in payload.get("models", []):
        if model.get("name") == MODEL_NAME:
            return model.get("digest")

    raise HybridSearchUnavailable(
        f"指定モデルが見つかりません: {MODEL_NAME}"
    )


def _embed_query(query):
    """検索語を意味検索用ベクトルに変換する。"""

    actual_digest = _get_model_digest()

    if actual_digest != EXPECTED_MODEL_DIGEST:
        raise HybridSearchUnavailable(
            "埋め込みモデルのダイジェストが基準と一致しません。"
        )

    payload = json.dumps(
        {
            "model": MODEL_NAME,
            "input": query,
        },
        ensure_ascii=False
    ).encode("utf-8")

    request = urllib.request.Request(
        OLLAMA_EMBED_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST"
    )

    try:
        with urllib.request.urlopen(
            request,
            timeout=HTTP_TIMEOUT
        ) as response:
            result = json.loads(
                response.read().decode("utf-8")
            )

    except Exception as error:
        raise HybridSearchUnavailable(
            f"検索語のベクトル化に失敗しました: {error}"
        ) from error

    embeddings = result.get("embeddings")

    if (
        not isinstance(embeddings, list)
        or len(embeddings) != 1
    ):
        raise HybridSearchUnavailable(
            "Ollamaの応答形式が想定と異なります。"
        )

    vector = np.asarray(
        embeddings[0],
        dtype=np.float32
    )

    if vector.shape != (EXPECTED_DIMENSION,):
        raise HybridSearchUnavailable(
            "検索語ベクトルの次元が一致しません。"
        )

    if not np.isfinite(vector).all():
        raise HybridSearchUnavailable(
            "検索語ベクトルにNaNまたはInfがあります。"
        )

    norm = float(np.linalg.norm(vector))

    if (
        norm < 1.0 - VECTOR_NORM_TOLERANCE
        or norm > 1.0 + VECTOR_NORM_TOLERANCE
    ):
        raise HybridSearchUnavailable(
            "検索語ベクトルの正規化状態が異常です。"
        )

    return vector


# ============================================================
# FTS5順位
# ============================================================

def _build_fts_expression(words):
    """評価時と同じOR検索式を作る。"""

    escaped = [
        '"' + word.replace('"', '""') + '"'
        for word in words
    ]

    return " OR ".join(escaped)


def _get_fts_ranks(conn, words, candidate_set):
    """FTS5全検索結果から候補集合内の順位を作る。"""

    if not words:
        return {}, {}

    expression = _build_fts_expression(words)

    try:
        rows = conn.execute(
            """
            SELECT
                passage_id,
                bm25(passages_ja_fts) AS score
            FROM passages_ja_fts
            WHERE passages_ja_fts MATCH ?
            ORDER BY
                score ASC,
                passage_id ASC
            """,
            (expression,)
        ).fetchall()

    except sqlite3.Error as error:
        raise HybridSearchUnavailable(
            f"FTS5順位の取得に失敗しました: {error}"
        ) from error

    ranks = {}
    scores = {}

    for row in rows:
        passage_id = int(row[0])

        if passage_id not in candidate_set:
            continue

        if passage_id in ranks:
            continue

        ranks[passage_id] = len(ranks) + 1
        scores[passage_id] = float(row[1])

    return ranks, scores


# ============================================================
# ハイブリッド順位統合
# ============================================================

def rank_hybrid(
    conn,
    query,
    words,
    database_path,
    eligible_passage_ids=None
):
    """
    意味検索とFTS5を重み付きRRFで統合する。

    eligible_passage_ids:
        絞り込み対象の段落ID集合。
        Noneの場合はStage 2-Iと同じ候補集合を使用する。
        絞り込み時は、ベクトル候補外でもFTS5一致段落を保持する。
    """

    if not isinstance(query, str) or not query.strip():
        raise HybridSearchUnavailable("検索語が空です。")

    if not words:
        raise HybridSearchUnavailable(
            "形態素解析後の検索語がありません。"
        )

    cache = _validate_database(conn, database_path)

    passage_ids = cache["passage_ids"]
    vectors = cache["vectors"]
    original_candidate_set = cache["candidate_set"]

    if eligible_passage_ids is None:
        semantic_candidate_set = original_candidate_set
        fts_candidate_set = original_candidate_set
        is_filtered = False
    else:
        eligible_set = {
            int(passage_id)
            for passage_id in eligible_passage_ids
        }
        semantic_candidate_set = (
            original_candidate_set.intersection(eligible_set)
        )
        fts_candidate_set = eligible_set
        is_filtered = True

    # 絞り込み後のベクトル候補だけで意味順位を計算する。
    if is_filtered:
        semantic_mask = np.array(
            [
                int(passage_id) in semantic_candidate_set
                for passage_id in passage_ids
            ],
            dtype=bool
        )
        selected_ids = passage_ids[semantic_mask]
        selected_vectors = vectors[semantic_mask]
    else:
        selected_ids = passage_ids
        selected_vectors = vectors

    semantic_ranks = {}
    semantic_scores = {}

    if len(selected_ids):
        query_vector = _embed_query(query)
        similarities = selected_vectors @ query_vector

        if not np.isfinite(similarities).all():
            raise HybridSearchUnavailable(
                "類似度計算結果に異常値があります。"
            )

        semantic_order = np.lexsort(
            (selected_ids, -similarities)
        )
        semantic_ids = selected_ids[semantic_order]

        semantic_ranks = {
            int(passage_id): rank
            for rank, passage_id in enumerate(
                semantic_ids,
                start=1
            )
        }
        semantic_scores = {
            int(selected_ids[index]): float(similarities[index])
            for index in range(len(selected_ids))
        }

    # 絞り込み時は対象範囲全体でFTS順位を計算する。
    fts_ranks, bm25_scores = _get_fts_ranks(
        conn,
        words,
        fts_candidate_set
    )

    rrf_scores = {}

    # 意味検索候補は従来どおり意味順位を基礎にRRF統合する。
    for passage_id in semantic_candidate_set:
        score = (
            SEMANTIC_WEIGHT
            / (RRF_K + semantic_ranks[passage_id])
        )

        fts_rank = fts_ranks.get(passage_id)
        if fts_rank is not None and fts_rank <= FTS_DEPTH:
            score += FTS_WEIGHT / (RRF_K + fts_rank)

        rrf_scores[passage_id] = score

    # ベクトル候補外でも、FTS5で見つかった対象段落を保持する。
    # 意味スコアがない段落にはFTS5分のRRFだけを付与する。
    if is_filtered:
        for passage_id, fts_rank in fts_ranks.items():
            if passage_id in semantic_candidate_set:
                continue
            if fts_rank <= FTS_DEPTH:
                rrf_scores[passage_id] = (
                    FTS_WEIGHT / (RRF_K + fts_rank)
                )

    ordered_ids = sorted(
        rrf_scores,
        key=lambda passage_id: (
            -rrf_scores[passage_id],
            semantic_ranks.get(passage_id, 10**9),
            fts_ranks.get(passage_id, 10**9),
            passage_id,
        )
    )

    ranking = []

    for passage_id in ordered_ids:
        fts_rank = fts_ranks.get(passage_id)
        has_semantic = passage_id in semantic_candidate_set

        methods = []
        if has_semantic:
            methods.append("semantic")
        if fts_rank is not None and fts_rank <= FTS_DEPTH:
            methods.append("fts5_bm25")

        ranking.append({
            "passage_id": passage_id,
            "semantic_rank": semantic_ranks.get(passage_id),
            "semantic_score": semantic_scores.get(passage_id),
            "fts_rank": fts_rank,
            "bm25": bm25_scores.get(passage_id),
            "rrf": rrf_scores[passage_id],
            "retrieval_methods": methods,
        })

    metadata = {
        "primary_method": "hybrid_rrf",
        "semantic_model": MODEL_NAME,
        "semantic_weight": SEMANTIC_WEIGHT,
        "fts_weight": FTS_WEIGHT,
        "rrf_k": RRF_K,
        "fts_depth": FTS_DEPTH,
        "candidate_count": EXPECTED_CANDIDATE_COUNT,
        "vector_dimension": EXPECTED_DIMENSION,
        "candidate_hash_verified": False,
        "database_sha256": EXPECTED_DB_SHA256,
        "fallback": False,
    }

    if is_filtered:
        metadata.update({
            "filtered": True,
            "eligible_passage_count": len(fts_candidate_set),
            "semantic_candidate_count": len(semantic_candidate_set),
            "fts_only_result_count": sum(
                1 for item in ranking
                if "semantic" not in item["retrieval_methods"]
            ),
        })

    return {
        "ranking": ranking,
        "metadata": metadata,
    }
