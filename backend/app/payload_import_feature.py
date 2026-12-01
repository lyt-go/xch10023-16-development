"""报文版本清单导入与样式导入登记单。

报文样式原先只能逐行登记；这里增加成组导入的受理能力：

* 一份清单对应一个端点，一次导入就是一个「样式导入登记单」。
* 每行保留原内容版本、实际字节上限和原始内容；校验失败的行也原样留存，
  便于补正，但整份清单不会被当成已发布。
* 只有整份清单全部通过校验时才发布：报文样式行与端点启用在同一事务内写入，
  因此仍需要受理的端点不会出现发布了一半的样式组合。
* 端点启用时读取本登记单决定合规版本；后续入队按登记单解析「受理依据」。
* 同一份清单（同端点、同清单编号、同内容）重复上传返回原处理结果；
  同清单编号但内容变更视为补正，作为新修订号登记并关联原登记单。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from app.store import store

MODULE = "payload_import"
ACCEPTED = "已受理"
PARTIAL = "部分失败"
REJECTED = "校验失败"


class Manifest(BaseModel):
    """外部清单：默认字段名为中文，同时接受英文别名。"""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    endpoint: str = Field(
        min_length=1, max_length=100,
        validation_alias=AliasChoices("端点编号", "endpoint", "endpoint_id"),
    )
    reference: str = Field(
        min_length=1, max_length=200,
        validation_alias=AliasChoices("清单编号", "reference", "manifest"),
    )
    version: str = Field(
        min_length=1, max_length=100,
        validation_alias=AliasChoices("启用版本", "version", "style_version"),
    )
    owner: str | None = Field(
        default=None, validation_alias=AliasChoices("负责人", "owner")
    )
    styles: list[dict[str, Any]] = Field(
        min_length=1,
        validation_alias=AliasChoices("样式", "styles", "items", "rows"),
    )


def _pick(row: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in row and row[name] is not None:
            return row[name]
    return None


def _byte_limit(value: Any) -> int | None:
    """Return a usable limit; negative, zero, bool and non-numeric values fail."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        return int(value) if value.is_integer() and value > 0 else None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = int(text)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _fingerprint(manifest: Manifest) -> str:
    canonical = {
        "endpoint": manifest.endpoint,
        "reference": manifest.reference,
        "version": manifest.version,
        "styles": manifest.styles,
    }
    encoded = json.dumps(
        canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _next_id(rows: list[dict[str, Any]]) -> int:
    return max((int(row.get("id", 0)) for row in rows), default=0) + 1


def _normalize_rows(styles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate every row; never drop the raw input of a failing row."""
    seen: dict[str, int] = {}
    results: list[dict[str, Any]] = []
    for index, raw in enumerate(styles, start=1):
        source = dict(raw) if isinstance(raw, dict) else {"值": raw}
        message_type = _pick(source, "报文类型", "message_type", "type")
        content_version = _pick(source, "内容版本", "content_version", "version")
        limit_value = _pick(source, "字节上限", "byte_limit", "limit")
        raw_content = _pick(source, "原始内容", "raw_content", "content")

        reason = None
        if not str(message_type or "").strip():
            reason = "缺少报文类型"
        elif not str(content_version or "").strip():
            reason = "缺少内容版本"
        else:
            message_type = str(message_type).strip()
            if message_type in seen:
                reason = f"报文类型重复（见第 {seen[message_type]} 行）"
            else:
                seen[message_type] = index
        limit = _byte_limit(limit_value)
        if reason is None and limit is None:
            reason = "字节上限必须为正整数"

        passed = reason is None
        results.append({
            "序号": index,
            "报文类型": str(message_type).strip() if message_type is not None else None,
            "内容版本": (
                str(content_version).strip()
                if content_version is not None else None
            ),
            "字节上限": limit_value,
            "实际字节上限": limit,
            "原始内容": raw_content,
            "原始": source,
            "校验": "通过" if passed else "失败",
            "原因": reason,
        })
    return results


def _publish(
    records: dict[str, Any],
    manifest: Manifest,
    import_id: int,
    rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Write published styles and endpoint activation in the caller's transaction.

    ``records`` is the live multi-module snapshot opened by ``store.edit_many``;
    raising here aborts every write, so an endpoint can never keep half a set.
    """
    styles = records["payload"]
    endpoints = records["endpoint"]
    payload_ids: list[int] = []
    limits: dict[str, int] = {}

    for row in rows:
        message_type = row["报文类型"]
        limit = row["实际字节上限"]
        limits[message_type] = limit

        # Retire styles published by earlier accepted manifests for this point.
        for existing in styles:
            if (
                existing.get("端点编号") == manifest.endpoint
                and existing.get("报文类型") == message_type
                and existing.get("status") == "已确认"
                and existing.get("样式导入登记单") is not None
            ):
                existing["status"] = "已撤回"
                existing["pending"] = False
                existing["abnormal"] = False
                existing["附注"] = f"已被样式导入登记单 #{import_id} 替代"

        entry = {
            "id": _next_id(styles),
            "status": "已确认",
            "pending": False,
            "abnormal": False,
            "报文类型": message_type,
            "内容版本": row["内容版本"],
            "字节限制": limit,
            "实际字节上限": limit,
            "登记编号": _pick(row["原始"], "登记编号", "reference") or f"{manifest.endpoint}-{message_type}",
            "负责人": manifest.owner,
            "生效版本": manifest.version,
            "附注": f"样式导入登记单 #{import_id}",
            "端点编号": manifest.endpoint,
            "样式导入登记单": import_id,
            "清单编号": manifest.reference,
            "原内容版本": row["内容版本"],
        }
        styles.append(entry)
        payload_ids.append(entry["id"])

    endpoint = next(
        (
            item for item in endpoints
            if str(item.get("登记编号") or "") == manifest.endpoint
            or str(item.get("接收地址") or "") == manifest.endpoint
        ),
        None,
    )
    if endpoint is None:
        endpoint = {
            "id": _next_id(endpoints),
            "登记编号": manifest.endpoint,
            "接收地址": manifest.endpoint,
            "来源名称": manifest.endpoint,
        }
        endpoints.append(endpoint)

    endpoint.update({
        "status": "已确认",
        "pending": False,
        "abnormal": False,
        "协议版本": manifest.version,
        "负责人": manifest.owner or endpoint.get("负责人"),
        "生效版本": manifest.version,
        "附注": f"样式导入登记单 #{import_id}",
        "样式导入登记单": import_id,
        "样式清单编号": manifest.reference,
        "样式数量": len(rows),
        "字节上限": limits,
    })
    return {"登记单": import_id, "端点": endpoint["id"], "样式": payload_ids}


def _process(manifest: Manifest, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate and, when complete, publish. Runs inside one write transaction."""
    import_rows = store.rows(MODULE)
    fingerprint = _fingerprint(manifest)

    same_reference = [
        row for row in import_rows
        if row.get("端点编号") == manifest.endpoint
        and row.get("清单编号") == manifest.reference
    ]
    # Re-upload of an identical manifest returns the original processing result.
    for existing in same_reference:
        if existing.get("清单指纹") == fingerprint:
            return {**existing, "重复上传": True}

    valid = [row for row in rows if row["校验"] == "通过"]
    failed = [row for row in rows if row["校验"] == "失败"]
    if not failed:
        status = ACCEPTED
    elif valid:
        status = PARTIAL
    else:
        status = REJECTED

    revision = max((int(row.get("修订号", 0)) for row in same_reference), default=0) + 1
    previous = (
        max(same_reference, key=lambda row: int(row.get("修订号", 0)))
        if same_reference else None
    )
    document = {
        "id": _next_id(import_rows),
        "清单编号": manifest.reference,
        "端点编号": manifest.endpoint,
        "启用版本": manifest.version,
        "修订号": revision,
        "原登记单": previous["id"] if previous else None,
        "负责人": manifest.owner,
        "status": status,
        "结果": status,
        "当前有效": False,
        "受理": status == ACCEPTED,
        "行数": len(rows),
        "有效行数": len(valid),
        "失败行数": len(failed),
        "清单指纹": fingerprint,
        "样式": rows,
        "发布": None,
    }
    import_rows.append(document)

    if status == ACCEPTED:
        records = store.active.get()[1]
        publication = _publish(records, manifest, document["id"], rows)
        document["发布"] = publication
        document["当前有效"] = True
        # A newer accepted revision supersedes earlier accepted results.
        for row in import_rows:
            if row is document:
                continue
            if (
                row.get("端点编号") == manifest.endpoint
                and row.get("status") == ACCEPTED
            ):
                row["当前有效"] = False
    return document


def submit(manifest: Manifest) -> dict[str, Any]:
    rows = _normalize_rows(manifest.styles)
    with store.edit_many(MODULE, "payload", "endpoint"):
        return _process(manifest, rows)


def list_imports(
    endpoint: str | None = None, status: str | None = None
) -> list[dict[str, Any]]:
    rows = list(store.rows(MODULE))
    if endpoint:
        rows = [row for row in rows if row.get("端点编号") == endpoint]
    if status:
        rows = [row for row in rows if row.get("status") == status]
    return rows


def get_import(import_id: int) -> dict[str, Any] | None:
    return store.find(MODULE, import_id)


def resolve_basis(endpoint: str, message_type: str | None = None) -> dict[str, Any] | None:
    """Read the import registration sheet to find the compliant style version."""
    accepted = [
        row for row in store.rows(MODULE)
        if row.get("端点编号") == endpoint
        and row.get("status") == ACCEPTED
        and row.get("当前有效")
    ]
    if not accepted:
        return None
    document = max(
        accepted, key=lambda row: (int(row.get("修订号", 0)), int(row.get("id", 0)))
    )
    styles = [row for row in document.get("样式", []) if row.get("校验") == "通过"]
    if not styles:
        return None
    if message_type:
        styles = [row for row in styles if row.get("报文类型") == message_type]
        if not styles:
            return None
    basis = {
        "登记单": document["id"],
        "清单编号": document.get("清单编号"),
        "修订号": document.get("修订号"),
        "端点编号": endpoint,
        "样式版本": document.get("启用版本"),
    }
    if len(styles) == 1:
        basis.update({
            "报文类型": styles[0]["报文类型"],
            "内容版本": styles[0]["内容版本"],
            "字节上限": styles[0]["实际字节上限"],
        })
    else:
        basis["样式"] = {
            row["报文类型"]: row["实际字节上限"] for row in styles
        }
    return basis


def _public(document: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in document.items() if key != "清单指纹"}


router = APIRouter(prefix="/api/payload/imports", tags=["样式导入"])


@router.post("")
@router.post("/")
def create_import(manifest: Manifest) -> dict[str, Any]:
    """上传一份报文版本清单；全部通过时原子发布并启用端点。"""
    result = _public(submit(manifest))
    result.setdefault("重复上传", False)
    return result


@router.get("")
@router.get("/")
def index(
    endpoint: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> dict[str, Any]:
    rows = list_imports(endpoint=endpoint, status=status)
    return {"items": [_public(row) for row in rows], "total": len(rows)}


@router.get("/{import_id}")
def detail(import_id: int) -> dict[str, Any]:
    document = get_import(import_id)
    if document is None:
        raise HTTPException(404, f"样式导入登记单 {import_id} 不存在")
    result = _public(document)
    result.setdefault("重复上传", False)
    return result
