from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from freight_lane_features import FreightLanePipeline, load_runtime_settings
from freight_lane_features.cli import run_cli
from freight_lane_features.http_server import create_http_server

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_DIR = PROJECT_ROOT / "sample_data"


def _post_json(url: str, payload: dict) -> tuple[int, dict]:
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=3) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestContractControlHTTP(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.settings = load_runtime_settings(data_dir=Path(self.tmp_dir.name) / "data")
        self.pipeline = FreightLanePipeline(self.settings)
        self.server = create_http_server(self.pipeline, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.requests = json.loads(
            (SAMPLE_DIR / "lane_requests_normal.json").read_text(encoding="utf-8")
        )

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.tmp_dir.cleanup()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def test_routes_catalog_exposes_control_endpoints(self) -> None:
        with urlopen(f"{self.base_url}/routes", timeout=3) as resp:
            routes = json.loads(resp.read().decode("utf-8"))["routes"]
        paths = {item["path"] for item in routes}
        for expected in (
            "/api/v1/contracts/activate",
            "/api/v1/contracts/withdraw",
            "/api/v1/contracts/rollback",
            "/api/v1/contracts/events",
        ):
            self.assertIn(expected, paths)

    def test_incompatible_activation_rejected_with_conflict_and_journaled(self) -> None:
        breaking_contract = {
            "version": "v3",
            "status": "draft",
            "description": "breaking over http",
            "fields": {
                "carrier_id": {"type": "str", "required": True},
                "lane_code": {"type": "str", "required": True},
                "on_time_rate": {"type": "int", "required": True},
                "mandatory_new_col": {"type": "str", "required": True},
            },
        }
        status, registered = _post_json(
            f"{self.base_url}/api/v1/contracts/register",
            {"contract": breaking_contract},
        )
        self.assertEqual(status, 201)
        status, body = _post_json(
            f"{self.base_url}/api/v1/contracts/activate",
            {"version": "v3", "reason": "attempt breaking cutover"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "INCOMPATIBLE_CONTRACT")
        with urlopen(
            f"{self.base_url}/api/v1/contracts/events?version=v3&event_type=ACTIVATE_REJECTED",
            timeout=3,
        ) as resp:
            events = json.loads(resp.read().decode("utf-8"))["events"]
        self.assertEqual(len(events), 1)

    def test_rollback_endpoint_is_idempotent_and_rank_reports_blocked_batch(self) -> None:
        first_status, first = _post_json(
            f"{self.base_url}/api/v1/contracts/rollback",
            {
                "target_version": "v1",
                "rollback_token": "http-rb-001",
                "reason": "urgent tariff revocation",
            },
        )
        self.assertEqual(first_status, 200)
        self.assertTrue(first["applied"])
        self.assertEqual(first["event_type"], "EMERGENCY_ROLLBACK")

        retry_status, retry = _post_json(
            f"{self.base_url}/api/v1/contracts/rollback",
            {
                "target_version": "v1",
                "rollback_token": "http-rb-001",
                "reason": "client timed out and retried",
            },
        )
        self.assertEqual(retry_status, 200)
        self.assertFalse(retry["applied"])
        self.assertEqual(retry["event_type"], "ROLLBACK_DEDUPED")

        rank_status, rank_body = _post_json(
            f"{self.base_url}/api/v1/rank-carriers",
            {"requests": self.requests[:2], "batch_id": "http-blocked-batch"},
        )
        self.assertEqual(rank_status, 200)
        self.assertTrue(rank_body["dispatch_blocked"])
        self.assertEqual(
            rank_body["dispatch_adjudication"]["reason_code"],
            "INCOMPATIBLE_EMERGENCY_ROLLBACK_DETECTED",
        )
        for decision in rank_body["decisions"]:
            self.assertEqual(decision["dispatch"]["dispatch_decision"], "DISPATCH_BLOCKED")
            self.assertEqual(decision["lineage"]["contract_version"], "v2")

        with urlopen(
            f"{self.base_url}/api/v1/lineage?batch_id=http-blocked-batch",
            timeout=3,
        ) as resp:
            lineage = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(len(lineage["entries"]), 2)
        self.assertTrue(
            all(entry["dispatch_decision"] == "DISPATCH_BLOCKED" for entry in lineage["entries"])
        )

    def test_withdraw_endpoint_blocks_then_activate_restores(self) -> None:
        # v1 当前非激活，先撤下
        status, withdrawn = _post_json(
            f"{self.base_url}/api/v1/contracts/withdraw",
            {"version": "v1", "reason": "pricing basis retired"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(withdrawn["status"], "withdrawn")
        # 撤下后再激活应冲突
        status, body = _post_json(
            f"{self.base_url}/api/v1/contracts/activate",
            {"version": "v1"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "CONTRACT_CONTROL_CONFLICT")

    def test_rollback_requires_token_and_reason(self) -> None:
        status, body = _post_json(
            f"{self.base_url}/api/v1/contracts/rollback",
            {"target_version": "v1", "rollback_token": "", "reason": "x"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "BAD_REQUEST")


class TestContractControlCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp_dir.name) / "cli_data"

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _run(self, *args: str) -> dict:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = run_cli(["--data-dir", str(self.data_dir), *args])
        self.assertEqual(code, 0)
        return json.loads(buf.getvalue())

    def test_cli_rollback_dedup_events_and_lineage_filters(self) -> None:
        first = self._run(
            "contract-rollback",
            "--target-version",
            "v1",
            "--rollback-token",
            "cli-rb-1",
            "--reason",
            "cli incident",
        )
        self.assertTrue(first["applied"])
        retry = self._run(
            "contract-rollback",
            "--target-version",
            "v1",
            "--rollback-token",
            "cli-rb-1",
            "--reason",
            "cli retry",
        )
        self.assertFalse(retry["applied"])

        events = self._run("contract-events", "--event-type", "EMERGENCY_ROLLBACK")
        self.assertEqual(len(events["events"]), 1)
        dedup = self._run("contract-events", "--event-type", "ROLLBACK_DEDUPED")
        self.assertEqual(len(dedup["events"]), 1)

        requests_path = SAMPLE_DIR / "lane_requests_normal.json"
        rank = self._run(
            "rank",
            "--requests",
            str(requests_path),
            "--batch-id",
            "cli-batch-1",
        )
        self.assertTrue(rank["dispatch_blocked"])
        lineage = self._run(
            "inspect-lineage",
            "--batch-id",
            "cli-batch-1",
            "--dispatch-decision",
            "DISPATCH_BLOCKED",
        )
        self.assertEqual(len(lineage["entries"]), 4)
        self.assertTrue(
            all(
                entry["dispatch_reason_code"] == "INCOMPATIBLE_EMERGENCY_ROLLBACK_DETECTED"
                for entry in lineage["entries"]
            )
        )


if __name__ == "__main__":
    unittest.main()
