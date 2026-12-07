"""Stage 2-K: read-only evidence packet builder."""

from copy import deepcopy
from datetime import datetime, timezone
import json


PACKET_VERSION = "1.1"


def _make_evidence_id(record):
    """検索対象の出典に基づく識別子を返す。"""
    source_id = record.get("source_id")
    passage_id = record.get("passage_id")

    if source_id is None or passage_id is None:
        raise ValueError(
            "検索結果に source_id または passage_id がありません。"
        )

    if record.get("message_id") is not None:
        channel_id = record.get("channel_id")
        message_id = record.get("message_id")

        if channel_id is None:
            raise ValueError(
                "Discord検索結果に channel_id がありません。"
            )

        return f"discord:{channel_id}:{message_id}"

    return f"passage:{source_id}:{passage_id}"


def _build_source_provenance(record):
    """出典の追跡に必要な情報をまとめる。"""
    fields = (
        "source_id",
        "passage_id",
        "source_kind",
        "source_type",
        "source_reference",
        "source_locations",
        "relative_path",
        "original_filename",
        "title",
        "author",
        "source_hash",
        "source_byte_size",
        "source_date",
        "source_imported_at",
        "sequence_no",
        "passage_occurred_at",
        "in_world_time",
    )

    provenance = {
        key: deepcopy(record.get(key))
        for key in fields
        if key in record
    }

    if record.get("message_id") is not None:
        discord_fields = (
            "channel_id",
            "message_id",
            "channel_name",
            "guild_name",
            "occurred_at",
            "is_deleted",
            "last_seen_source_id",
            "deleted_in_source_id",
            "last_seen_snapshot_id",
            "deleted_in_snapshot_id",
            "snapshot_id",
            "snapshot_hash",
            "snapshot_imported_at",
            "snapshot_message_count",
            "snapshot_status",
        )

        provenance["discord"] = {
            key: deepcopy(record.get(key))
            for key in discord_fields
            if key in record
        }

    return provenance


def _build_context(record, is_discord):
    """元の文脈を保持し、文脈の種類を明示する。"""
    original_context = deepcopy(record.get("context", []))

    return {
        "context_type": (
            "discord_channel"
            if is_discord
            else "document_passages"
        ),
        "description": "検索対象の前後にある周辺文脈。独立した証拠とは限らない。",
        "items": original_context,
    }


def _build_retrieval_metadata(record):
    """検索順位とスコアを事実の確度と区別して保持する。"""
    fields = (
        "rank",
        "scores",
        "retrieval_methods",
        "relevance_score",
    )

    metadata = {
        key: deepcopy(record.get(key))
        for key in fields
        if key in record
    }

    metadata["interpretation"] = (
        "検索上の順位・スコアであり、事実の確度を示すものではない。"
    )

    return metadata


def build_evidence_packet(search_response):
    """検索APIの戻り値から、出典情報を保持した証拠パケットを作る。

    DBには接続せず、入力データも変更しない。
    検索結果に含まれる記録だけをパケットに収録する。
    """
    if not isinstance(search_response, dict):
        raise TypeError("search_response は dict で指定してください。")

    results = search_response.get("results")

    if not isinstance(results, list):
        raise ValueError(
            "search_response['results'] は list である必要があります。"
        )

    declared_count = search_response.get("count")

    if declared_count is not None and declared_count != len(results):
        raise ValueError(
            "search_response['count'] と results の件数が一致しません。"
        )

    evidence = []
    seen_ids = set()

    for index, original in enumerate(results, start=1):
        if not isinstance(original, dict):
            raise TypeError(
                f"検索結果の {index} 件目が dict ではありません。"
            )

        evidence_id = _make_evidence_id(original)

        if evidence_id in seen_ids:
            raise ValueError(
                f"重複する証拠識別子があります: {evidence_id}"
            )

        seen_ids.add(evidence_id)

        is_discord = original.get("message_id") is not None

        evidence.append({
            "evidence_id": evidence_id,
            "source_kind": original.get("source_kind"),
            "source_provenance": _build_source_provenance(original),
            "original_content": deepcopy(original.get("content")),
            "original_record": deepcopy(original),
            "original_context": _build_context(
                original,
                is_discord,
            ),
            "attachments": deepcopy(
                original.get("attachment_records", [])
            ),
            "retrieval_metadata": _build_retrieval_metadata(original),
        })

    packet = {
        "packet_version": PACKET_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "query": deepcopy(search_response.get("query")),
        "words": deepcopy(search_response.get("words", [])),
        "operator": deepcopy(search_response.get("operator")),
        "search_metadata": deepcopy(
            search_response.get("search_metadata", {})
        ),
        "result_count": len(evidence),
        "source_groups": deepcopy(
            search_response.get("source_groups", [])
        ),
        "evidence": evidence,
    }

    # JSONとして安全に出力できるデータか確認する。
    json.dumps(packet, ensure_ascii=False, allow_nan=False)

    return packet
