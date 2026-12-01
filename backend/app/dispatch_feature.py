"""Durable handoff queue. Each acquisition and acknowledgement is a single transaction.

Every accepted job also records the acceptance basis it was admitted under: the
style import registration sheet, manifest revision and style version that were
current at insertion time.  The basis is frozen with the job, so a receipt that
arrives late (or is reopened later) still names the version that really accepted
it, even after a correction has been published.
"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from app.payload_import_feature import resolve_basis

router = APIRouter(prefix="/api/dispatch", tags=["投递"])


class Delivery(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    reference: str = Field(min_length=1, max_length=100, pattern=r"\S")
    message: str = Field(min_length=1, max_length=2000, pattern=r"\S")
    endpoint: str | None = Field(
        default=None, max_length=100,
        validation_alias=AliasChoices("端点编号", "endpoint"),
    )
    message_type: str | None = Field(
        default=None, max_length=100,
        validation_alias=AliasChoices("报文类型", "message_type"),
    )
    style_version: str | None = Field(
        default=None, max_length=100,
        validation_alias=AliasChoices("样式版本", "style_version", "版本"),
    )


class Lease(BaseModel):
    worker: str = Field(min_length=1, max_length=100, pattern=r"\S")


class Receipt(BaseModel):
    token: str = Field(min_length=1, max_length=100)


@contextmanager
def database():
    path = Path(os.environ.get("DISPATCH_DB", "runtime/dispatch.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS deliveries (id INTEGER PRIMARY KEY, reference TEXT UNIQUE NOT NULL, message TEXT NOT NULL, worker TEXT, token TEXT, expires REAL, done INTEGER NOT NULL DEFAULT 0)"
            )
            columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(deliveries)")
            }
            for name, kind in (
                ("endpoint", "TEXT"),
                ("message_type", "TEXT"),
                ("style_version", "TEXT"),
                ("basis", "TEXT"),
                ("accepted_at", "REAL"),
            ):
                if name not in columns:
                    conn.execute(f"ALTER TABLE deliveries ADD COLUMN {name} {kind}")
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


def public(row):
    state = (
        "已完成"
        if row["done"]
        else "执行中"
        if (row["expires"] or 0) > time.time()
        else "待领取"
    )
    basis = json.loads(row["basis"]) if row["basis"] else None
    result = dict(
        id=row["id"],
        reference=row["reference"],
        message=row["message"],
        state=state,
        worker=row["worker"],
        endpoint=row["endpoint"],
        message_type=row["message_type"],
        style_version=row["style_version"],
        accepted_at=row["accepted_at"],
        basis=basis,
    )
    # Flat mirrors keep the basis readable without unpacking the receipt.
    result["受理依据"] = basis
    result["样式版本"] = basis.get("样式版本") if basis else row["style_version"]
    result["样式导入登记单"] = basis.get("登记单") if basis else None
    return result


def _acceptance(endpoint, message_type, message):
    """Resolve the basis once, before the job row exists."""
    basis = None
    if endpoint:
        basis = resolve_basis(endpoint, message_type)
        if basis is None and message_type is None:
            # Endpoint has a published manifest but the request names no style;
            # keep the point-level basis so the job still records its origin.
            basis = resolve_basis(endpoint)
            if basis is not None:
                basis.pop("内容版本", None)
                basis.pop("报文类型", None)
    if basis:
        limit = basis.get("字节上限")
        if limit is None and basis.get("样式") and message_type:
            limit = basis["样式"].get(message_type)
        size = len(message.encode("utf-8"))
        if limit is not None and size > limit:
            raise HTTPException(
                413,
                detail={
                    "原因": "报文超出样式字节上限",
                    "字节上限": limit,
                    "实际字节": size,
                    "样式导入登记单": basis.get("登记单"),
                },
            )
    elif endpoint:
        # No published manifest yet: keep the legacy per-row acceptance basis.
        basis = {
            "登记单": None,
            "清单编号": None,
            "修订号": None,
            "端点编号": endpoint,
            "样式版本": None,
            "来源": "尚未有已受理的样式导入登记单",
        }
    return basis


@router.post("/jobs")
def enqueue(item: Delivery):
    with database() as conn:
        existing = conn.execute(
            "SELECT * FROM deliveries WHERE reference=?", (item.reference,)
        ).fetchone()
        if existing is not None:
            if existing["message"] != item.message:
                raise HTTPException(409, "该业务编号已用于另一条消息")
            # Re-submission returns the original row and its frozen basis.
            return public(existing)

        endpoint = item.endpoint or (existing["endpoint"] if existing else None)
        basis = _acceptance(endpoint, item.message_type, item.message)
        now = time.time()
        cursor = conn.execute(
            "INSERT INTO deliveries(reference,message,endpoint,message_type,style_version,basis,accepted_at) VALUES (?,?,?,?,?,?,?)",
            (
                item.reference,
                item.message,
                endpoint,
                item.message_type,
                item.style_version,
                json.dumps(basis, ensure_ascii=False) if basis else None,
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM deliveries WHERE id=?", (cursor.lastrowid,)
        ).fetchone()
        return public(row)


@router.get("/jobs")
def jobs():
    with database() as conn:
        return [
            public(row)
            for row in conn.execute(
                "SELECT * FROM deliveries ORDER BY id DESC LIMIT 100"
            )
        ]


@router.get("/jobs/{job_id}")
@router.get("/jobs/{job_id}/receipt")
def job(job_id: int):
    """Open a receipt by its original queue id; the basis never changes."""
    with database() as conn:
        row = conn.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "投递不存在")
        return public(row)


@router.post("/claim")
def claim(item: Lease):
    with database() as conn:
        now = time.time()
        row = conn.execute(
            "SELECT * FROM deliveries WHERE done=0 AND COALESCE(expires,0)<=? ORDER BY id LIMIT 1",
            (now,),
        ).fetchone()
        if row is None:
            raise HTTPException(409, "暂时没有可领取的投递")
        token = uuid4().hex
        conn.execute(
            "UPDATE deliveries SET worker=?,token=?,expires=? WHERE id=?",
            (item.worker, token, now + 60, row["id"]),
        )
        result = public(row)
        result.update(token=token, expires=now + 60)
        return result


@router.post("/jobs/{job_id}/ack")
def acknowledge(job_id: int, receipt: Receipt):
    with database() as conn:
        row = conn.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "投递不存在")
        if row["token"] != receipt.token or (
            not row["done"] and row["expires"] <= time.time()
        ):
            raise HTTPException(409, "租约已失效，重新领取后确认")
        conn.execute("UPDATE deliveries SET done=1 WHERE id=?", (job_id,))
        return dict(id=job_id, state="已完成", basis=public(row)["basis"])
