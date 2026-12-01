"""报文版本清单导入、原子发布与入队受理依据的契约测试。"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError

from app import dispatch_feature as dispatch
from app import payload_import_feature as imports
from app.dispatch_feature import Delivery, Lease, Receipt
from app.payload_import_feature import Manifest
from app.store import store


def manifest(reference, version, *styles, endpoint="E16"):
    return Manifest(**{
        "端点编号": endpoint,
        "清单编号": reference,
        "启用版本": version,
        "负责人": "测试",
        "样式": [
            {"报文类型": kind, "内容版本": content, "字节上限": limit}
            for kind, content, limit in styles
        ],
    })


class ManifestImportTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "WORKBENCH_DB": str(Path(temp) / "workbench.sqlite3"),
            "DISPATCH_DB": str(Path(temp) / "dispatch.sqlite3"),
        }))
        store.path = Path(temp) / "workbench.sqlite3"
        store.initialize()

    def endpoint_rows(self, code="E16"):
        return [row for row in store.rows("endpoint") if row["登记编号"] == code]

    def style_rows(self, import_id):
        return [
            row for row in store.rows("payload")
            if row.get("样式导入登记单") == import_id
        ]

    def test_partial_failure_is_reviewable_and_never_published(self):
        result = imports.submit(manifest(
            "E16-V2", "v2",
            ("M1", "v1", 100),
            ("E16-NEG", "v1", -1),
        ))
        self.assertEqual(result["status"], imports.PARTIAL)
        self.assertEqual(result["失败行数"], 1)
        self.assertIsNone(result["发布"])
        self.assertEqual(self.endpoint_rows(), [])
        failed = [row for row in result["样式"] if row["校验"] == "失败"]
        self.assertEqual(failed[0]["原始"]["字节上限"], -1)

        stored = imports.get_import(result["id"])
        self.assertEqual(stored["status"], imports.PARTIAL)
        self.assertEqual(stored["样式"][1]["原始"]["字节上限"], -1)

    def test_correction_supersedes_and_keeps_original_versions(self):
        first = imports.submit(manifest(
            "E16-V2", "v2", ("M1", "v1", 100), ("E16-NEG", "v1", -1)))
        second = imports.submit(manifest(
            "E16-V2", "v2", ("M1", "v1", 100), ("E16-NEG", "v1", 120)))
        self.assertEqual(second["status"], imports.ACCEPTED)
        self.assertEqual(second["修订号"], 2)
        self.assertEqual(second["原登记单"], first["id"])

        published = self.style_rows(second["id"])
        self.assertEqual(
            {(row["报文类型"], row["原内容版本"], row["实际字节上限"]) for row in published},
            {("M1", "v1", 100), ("E16-NEG", "v1", 120)},
        )
        self.assertTrue(all(row["status"] == "已确认" for row in published))
        self.assertEqual(len(self.endpoint_rows()), 1)
        self.assertEqual(self.endpoint_rows()[0]["样式导入登记单"], second["id"])

    def test_reupload_returns_original_result(self):
        first = imports.submit(manifest("E16-V2", "v2", ("M1", "v1", 100)))
        again = imports.submit(manifest("E16-V2", "v2", ("M1", "v1", 100)))
        self.assertEqual(again["id"], first["id"])
        self.assertTrue(again["重复上传"])
        self.assertEqual(len(self.style_rows(first["id"])), 1)
        self.assertEqual(len(imports.list_imports()), 1)

    def test_new_revision_retires_previous_styles_atomically(self):
        old = imports.submit(manifest("E16-V2", "v2", ("M1", "v1", 100)))
        new = imports.submit(manifest("E16-V2", "v3", ("M1", "v2", 80)))
        self.assertTrue(imports.resolve_basis("E16", "M1")["样式版本"] == "v3")
        self.assertFalse(imports.get_import(old["id"])["当前有效"])
        self.assertTrue(imports.get_import(new["id"])["当前有效"])
        statuses = [
            (row["内容版本"], row["status"])
            for row in self.style_rows(old["id"])
        ]
        self.assertEqual(statuses, [("v1", "已撤回")])

    def test_failed_publish_leaves_no_half_set(self):
        baseline = len(store.rows("payload"))
        with patch.object(imports, "_publish", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                imports.submit(manifest(
                    "E16-V2", "v2", ("M1", "v1", 100), ("M2", "v1", 90)))
        self.assertEqual(len(store.rows("payload")), baseline)
        self.assertEqual(self.endpoint_rows(), [])
        self.assertEqual(imports.list_imports(), [])

    def test_manifest_requires_styles(self):
        with self.assertRaises(ValidationError):
            Manifest(**{"端点编号": "E16", "清单编号": "X", "启用版本": "v1", "样式": []})


class DispatchBasisTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "WORKBENCH_DB": str(Path(temp) / "workbench.db"),
            "DISPATCH_DB": str(Path(temp) / "dispatch.db"),
        }))
        store.path = Path(temp) / "workbench.db"
        store.initialize()
        self.good = manifest(
            "E16-V2", "v2", ("M1", "v1", 100), ("E16-NEG", "v1", 120))
        self.old = manifest("E16-V2", "v2", ("M1", "v1", 100), ("E16-NEG", "v1", -1))

    def test_old_job_keeps_its_basis_after_correction(self):
        imports.submit(self.old)
        before = dispatch.enqueue(Delivery(
            reference="OLD", message="旧版报文", endpoint="E16",
            message_type="M1", style_version="v1"))
        self.assertIsNone(before["样式导入登记单"])

        accepted = imports.submit(self.good)
        after = dispatch.enqueue(Delivery(
            reference="NEW", message="新旧都收", endpoint="E16"))
        self.assertEqual(after["样式导入登记单"], accepted["id"])

        reopened = dispatch.job(before["id"])
        self.assertEqual(reopened["basis"], before["basis"])
        self.assertIsNone(reopened["样式导入登记单"])

        resent = dispatch.enqueue(Delivery(
            reference="OLD", message="旧版报文", endpoint="E16",
            message_type="M1"))
        self.assertEqual(resent["id"], before["id"])
        self.assertEqual(resent["basis"], before["basis"])

    def test_same_accepted_id_yields_one_basis(self):
        imports.submit(self.good)
        job = dispatch.enqueue(Delivery(
            reference="J", message="合规报文", endpoint="E16", message_type="M1"))
        first = dispatch.job(job["id"])["basis"]
        self.assertEqual(dispatch.job(job["id"])["basis"], first)
        self.assertEqual(dispatch.claim(Lease(worker="w"))["basis"], first)
        self.assertEqual(first["内容版本"], "v1")

    def test_oversized_message_is_rejected(self):
        imports.submit(self.good)
        with self.assertRaises(HTTPException) as error:
            dispatch.enqueue(Delivery(
                reference="BIG", message="x" * 150, endpoint="E16",
                message_type="M1"))
        self.assertEqual(error.exception.status_code, 413)

    def test_ack_keeps_basis(self):
        imports.submit(self.good)
        job = dispatch.enqueue(Delivery(
            reference="J", message="ok", endpoint="E16", message_type="E16-NEG"))
        lease = dispatch.claim(Lease(worker="w"))
        done = dispatch.acknowledge(job["id"], Receipt(token=lease["token"]))
        self.assertEqual(done["basis"], job["basis"])
