"""End-to-end test case matching the uploaded 团队配置 screenshot.

Team configuration verified:
- Orchestrator: antigravity / gemini-4-neon-high (Gemini Neon (High)) / standard
- Subagent 01 : claude      / opus               (Opus 5.5)           / standard
- Subagent 02 : codex       / gpt-6.3-astra      (GPT-6.3-Astra)      / standard
- Subagent 03 : antigravity / gemini-helium-high (Gemini Helium (High)) / standard

Uses FakeAdapter + fake_cli.py (no live model calls) to exercise the real
Delegate server, SQLite ledger, state machine, and /trace recording API.

Run standalone:
    python3 delegate/tests/test_team_screenshot_case.py
Or with pytest:
    python3 -m pytest delegate/tests/test_team_screenshot_case.py -v
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from delegate import delegate_policy as policy
from delegate.delegate_runner import FakeAdapter
from delegate.delegate_server import App, control_call

FAKE_CLI = str(Path(__file__).resolve().parent / "fake_cli.py")
# Where the readable trace of this case is written. Unset: nothing is written outside the temp directory.
TRACE_OUT_DIR = Path(os.environ["DELEGATE_TRACE_OUT_DIR"]) if os.environ.get("DELEGATE_TRACE_OUT_DIR") else None


def http_call(app, method, path, body=None, token=None, headers=None):
    url = "http://127.0.0.1:%d%s" % (app.port, path)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, method=method, data=data)
    req.add_header("Origin", "http://127.0.0.1:%d" % app.port)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None, dict(resp.headers)
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, json.loads(raw) if raw else None, dict(e.headers)


def login(app):
    _, req, _ = http_call(app, "POST", "/api/session/request", {})
    assert control_call(app.root.path, {"op": "approve", "id": req["request_id"]})["ok"]
    status, data, _ = http_call(
        app, "POST", "/api/session/claim",
        {"request_id": req["request_id"], "challenge": req["challenge"]},
    )
    assert status == 200, (status, data)
    return data["session"]


def screenshot_team_roles():
    """Exact team configuration from the user's 团队配置 screenshot."""
    roles = policy.default_team()
    roles["Orchestrator"] = {
        "tool": "antigravity",
        "model": "gemini-4-neon-high",   # Gemini Neon (High)
        "effort": "default",             # auto-derived to "high" by normalize_roles
        "cost_class": "standard",        # 标准
    }
    roles["Subagents"] = [
        {
            "slot_id": "slot-1",
            "label": "Subagent 01",
            "tool": "claude",
            "model": "opus",             # Opus 5.5
            "effort": "default",
            "cost_class": "standard",
            "tag": "接口梳理",
        },
        {
            "slot_id": "slot-2",
            "label": "Subagent 02",
            "tool": "codex",
            "model": "gpt-6.3-astra",    # GPT-6.3-Astra
            "effort": "default",
            "cost_class": "standard",
            "tag": "依赖与风险分析",
        },
        {
            "slot_id": "slot-3",
            "label": "Subagent 03",
            "tool": "antigravity",
            "model": "gemini-helium-high",  # Gemini Helium (High)
            "effort": "default",            # auto-derived to "high" by normalize_roles
            "cost_class": "standard",
            "tag": "测试与验证清单",
        },
    ]
    return roles


def fmt_ts(ts):
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def write_trace_reports(report, out_dir):
    if out_dir is None or not out_dir.exists():
        return None, None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    json_path = out_dir / ("delegate_team_test_trace_%s.json" % stamp)
    md_path = out_dir / ("delegate_team_test_trace_%s.md" % stamp)
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        "# AI Arena Delegate 团队配置测试用例执行记录",
        "",
        "- **测试时间**: `%s`" % report["run_at"],
        "- **Delegation ID**: `%s`" % report["delegation_id"],
        "- **最终状态**: `%s`" % report["final_status"],
        "- **执行模式**: 脚本化替身 CLI（`FakeAdapter` + `fake_cli.py`，验证真实 Delegate 服务端、SQLite 账本与 `/trace` 过程记录链路，未调用外部付费模型）",
        "- **编排模式**: `%s`" % report["pattern"],
        "- **任务目标**: %s" % report["goal"],
        "",
        "## 1. 团队配置（对齐截图）",
        "",
        "| 角色 | 工具 | 模型 ID | 展示档位 | 解析 Effort | 职责标签 |",
        "|---|---|---|---|---|---|",
    ]
    r = report["normalized_roles"]
    lines.append("| Orchestrator | `%s` | `%s` | `%s` | `%s` | 规划与动态调度协调 |" % (
        r["Orchestrator"]["tool"], r["Orchestrator"]["model"],
        r["Orchestrator"]["cost_class"], r["Orchestrator"]["effort"]))
    for s in r["Subagents"]:
        lines.append("| %s (`%s`) | `%s` | `%s` | `%s` | `%s` | %s |" % (
            s["label"], s["slot_id"], s["tool"], s["model"],
            s["cost_class"], s["effort"], s.get("tag") or "-"))
    lines.append("| Coordinator（截图未展开，取默认） | `%s` | `%s` | `%s` | `%s` | 协调验收 |" % (
        r["Coordinator"]["tool"], r["Coordinator"]["model"],
        r["Coordinator"]["cost_class"], r["Coordinator"]["effort"]))
    lines.append("| Synthesizer（截图未展开，取默认） | `%s` | `%s` | `%s` | `%s` | 综合汇总 |" % (
        r["Synthesizer"]["tool"], r["Synthesizer"]["model"],
        r["Synthesizer"]["cost_class"], r["Synthesizer"]["effort"]))

    lines += [
        "",
        "## 2. 系统记录的调用过程（`/api/delegate/<id>/trace`）",
        "",
        "| # | 调用 ID | 角色 | 槽位 | 任务 | 工具 | 请求模型 | Effort | 状态 | 耗时(ms) |",
        "|---:|---|---|---|---|---|---|---|---|---:|",
    ]
    for i, c in enumerate(report["trace"]["calls"], 1):
        dur_ms = (c["ended_at"] - c["started_at"]) * 1000 if (c["ended_at"] and c["started_at"]) else 0
        lines.append("| %d | `%s` | `%s` | `%s` | `%s` | `%s` | `%s` | `%s` | `%s` | %.1f |" % (
            i, c["id"], c["role"], c["slot_id"] or "-", c["task_id"] or "-",
            c["tool"], c["requested_model"], c["effort"], c["state"], dur_ms))

    lines += [
        "",
        "## 3. 事件时间线（`delegate_events`）",
        "",
        "| seq | 时间 (UTC) | 事件类型 | 摘要数据 |",
        "|---:|---|---|---|",
    ]
    for ev in report["trace"]["events"]:
        lines.append("| %d | `%s` | `%s` | `%s` |" % (
            ev["seq"], fmt_ts(ev["at"]), ev["kind"], json.dumps(ev["data"], ensure_ascii=False)))

    lines += [
        "",
        "## 4. 各调用 Prompt 与输出记录核验",
        "",
    ]
    for c in report["call_captures"]:
        lines.append("### `%s` — %s (%s / `%s`)" % (c["id"], c["label"], c["tool"], c["requested_model"]))
        lines.append("- **Task**: `%s` | **Purpose**: `%s` | **Output Source**: `%s`" % (
            c["task_id"] or "-", c["purpose"], c["output_source"]))
        lines.append("- **Prompt 字节数**: `%d` | **Output 字节数**: `%d`" % (
            c["prompt_bytes"], c["output_bytes"]))
        lines.append("")
        lines.append("```text")
        lines.append(c["output_preview"])
        lines.append("```")
        lines.append("")

    md_path.write_text("\n".join(lines), encoding="utf-8")
    return json_path, md_path


class TestScreenshotTeamConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dlg_team_"))
        self.starts_log = self.tmp / "starts.log"
        (self.tmp / "scenario.json").write_text(json.dumps({"log": str(self.starts_log)}))
        self.work = self.tmp / "project"
        (self.work / "src").mkdir(parents=True)
        (self.work / "src" / "billing.py").write_text("def charge(user_id, amount):\n    return {'ok': True}\n")
        (self.work / "src" / "invoices.py").write_text("def issue_invoice(order_id):\n    return {'id': order_id}\n")
        (self.work / "README.md").write_text("# Billing Module\nRefactor assessment project.\n")

        cmd = [sys.executable, "-B", FAKE_CLI, str(self.tmp / "scenario.json")]
        self.adapters = {t: FakeAdapter(t, cmd) for t in ("claude", "codex", "antigravity")}
        self.app = App(self.tmp / "root", port=0, adapters=self.adapters, call_timeout=20).start()
        self.token = login(self.app)
        self.n = 0

    def tearDown(self):
        self.app.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _post(self, path, body):
        self.n += 1
        return http_call(
            self.app, "POST", path, body, token=self.token,
            headers={"Idempotency-Key": "team-case-%d" % self.n},
        )[:2]

    def _get(self, path):
        return http_call(self.app, "GET", path, token=self.token)[:2]

    def _wait(self, did, statuses, seconds=15):
        deadline = time.time() + seconds
        snap = None
        while time.time() < deadline:
            _, snap = self._get("/api/delegate/" + did)
            if snap["status"] in statuses:
                return snap
            time.sleep(0.05)
        self.fail("timeout waiting for %s, last status=%s error=%s" % (
            statuses, snap and snap.get("status"), snap and snap.get("error")))

    def test_parallel_team_execution_and_trace_recording(self):
        goal = "评估 Billing 模块重构方案：并行梳理计费接口、检查依赖风险并汇总验证清单"
        roles = screenshot_team_roles()

        # 1. Preflight validates exact team config from the screenshot
        st, pre = self._post("/api/delegate/preflight", {
            "goal": goal,
            "cwd": str(self.work),
            "call_limit": 6,
            "scarce_limit": 0,
            "allow_repair": True,
            "pattern": "parallel",
            "roles": roles,
        })
        self.assertEqual(st, 200, pre)
        norm = pre["roles"]
        self.assertEqual(norm["Orchestrator"]["tool"], "antigravity")
        self.assertEqual(norm["Orchestrator"]["model"], "gemini-4-neon-high")
        self.assertEqual(norm["Orchestrator"]["effort"], "high")
        self.assertEqual(
            [(s["slot_id"], s["tool"], s["model"], s["effort"]) for s in norm["Subagents"]],
            [
                ("slot-1", "claude", "opus", "default"),
                ("slot-2", "codex", "gpt-6.3-astra", "default"),
                ("slot-3", "antigravity", "gemini-helium-high", "high"),
            ],
        )

        # 2. Create delegation -> Orchestrator plans T01/T02/T03
        st, created = self._post("/api/delegate", {
            "preflight_id": pre["preflight_id"],
            "preflight_digest": pre["preflight_digest"],
            "call_limit": pre["call_limit"],
            "scarce_limit": pre["scarce_limit"],
        })
        self.assertEqual(st, 202, created)
        did = created["id"]
        snap = self._wait(did, ["awaiting_approval"])

        # 3. Approve plan -> parallel execution across all 3 Subagents -> synthesize -> done
        st, approved = self._post("/api/delegate/%s/approve" % did, {
            "expected_revision": snap["revision"],
            "plan_version": snap["plan"]["version"],
            "plan_digest": snap["plan"]["digest"],
            "call_limit": snap["plan"]["limits"]["call_limit"],
            "scarce_limit": snap["plan"]["limits"]["scarce_limit"],
        })
        self.assertEqual(st, 200, approved)
        final_snap = self._wait(did, ["done"])
        self.assertEqual(final_snap["status"], "done")

        # 4. Verify trace overview recorded by the system
        trace_path = "/api/delegate/%s/trace" % did
        st, trace = self._get(trace_path)
        self.assertEqual(st, 200, trace)
        self.assertFalse(trace["purged"])
        self.assertEqual(len(trace["calls"]), 5)  # 1 plan + 3 parallel subagents + 1 synthesize

        # Sequential event IDs
        self.assertEqual([e["seq"] for e in trace["events"]], list(range(1, len(trace["events"]) + 1)))

        # Verify Orchestrator call
        orch_call = trace["calls"][0]
        self.assertEqual((orch_call["role"], orch_call["tool"], orch_call["requested_model"], orch_call["effort"]),
                         ("Orchestrator", "antigravity", "gemini-4-neon-high", "high"))

        # Verify all 3 Subagents ran with their exact tool/model/effort
        sub_calls = {c["slot_id"]: c for c in trace["calls"] if c["purpose"] == "execute"}
        self.assertEqual(set(sub_calls.keys()), {"slot-1", "slot-2", "slot-3"})
        self.assertEqual((sub_calls["slot-1"]["tool"], sub_calls["slot-1"]["requested_model"]), ("claude", "opus"))
        self.assertEqual((sub_calls["slot-2"]["tool"], sub_calls["slot-2"]["requested_model"]), ("codex", "gpt-6.3-astra"))
        self.assertEqual((sub_calls["slot-3"]["tool"], sub_calls["slot-3"]["requested_model"], sub_calls["slot-3"]["effort"]),
                         ("antigravity", "gemini-helium-high", "high"))

        # Verify Synthesizer call
        syn_call = trace["calls"][-1]
        self.assertEqual((syn_call["role"], syn_call["purpose"]), ("Synthesizer", "synthesize"))

        # 5. Verify prompt & output captures for every invocation
        captures = []
        for c in trace["calls"]:
            self.assertEqual(c["state"], "succeeded")
            self.assertGreaterEqual(c["ended_at"], c["started_at"])
            st_p, p_data = self._get("%s/%s/prompt" % (trace_path, c["id"]))
            st_o, o_data = self._get("%s/%s/output" % (trace_path, c["id"]))
            self.assertEqual(st_p, 200, p_data)
            self.assertEqual(st_o, 200, o_data)
            captures.append({
                "id": c["id"],
                "label": c["label"],
                "role": c["role"],
                "slot_id": c["slot_id"],
                "task_id": c["task_id"],
                "purpose": c["purpose"],
                "tool": c["tool"],
                "requested_model": c["requested_model"],
                "effort": c["effort"],
                "output_source": o_data["source"],
                "prompt_bytes": len(p_data["text"].encode("utf-8")),
                "output_bytes": len(o_data["text"].encode("utf-8")),
                "output_preview": o_data["text"][:500],
            })

        # 6. Verify independent starts.log matches the 5 recorded invocations
        starts = [json.loads(line) for line in self.starts_log.read_text().splitlines()
                  if '"event": "start"' in line]
        self.assertEqual(len(starts), 5)

        # 7. Verify trace persists across server restart
        self.app.stop()
        self.app = App(self.tmp / "root", port=0, adapters=self.adapters, call_timeout=20).start()
        self.token = login(self.app)
        st, reloaded = self._get(trace_path)
        self.assertEqual(st, 200)
        self.assertEqual(reloaded, trace)

        # 8. Export human-readable trace record
        report = {
            "run_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "delegation_id": did,
            "final_status": final_snap["status"],
            "pattern": "parallel",
            "goal": goal,
            "normalized_roles": norm,
            "trace": trace,
            "call_captures": captures,
            "starts_log_count": len(starts),
        }
        json_path, md_path = write_trace_reports(report, TRACE_OUT_DIR)
        if md_path:
            print("TRACE_JSON=%s" % json_path)
            print("TRACE_MD=%s" % md_path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
