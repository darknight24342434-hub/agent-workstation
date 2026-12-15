"""WO1 follow-up for WO2 (2026-10-19): a job 8791 switched to the other engine for quota reasons is verified against
quota_switch.to_executor (receipt executor and family), not the executor the bot asked for. Offline."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import forge
import fusion_client as client
from test_assign_8791 import JOB, complete, offline, sandbox, save, sha, status  # noqa: F401


def switch_to_claude(progress, receipt):
    value = json.loads(receipt.read_text(encoding="utf-8"))
    value.update(executor="claude", executor_family="Anthropic")
    save(receipt, value)
    progress["qc_receipt_sha256"] = sha(receipt.read_bytes())
    return progress


def test_quota_switched_job_is_verified_against_the_new_executor(sandbox):
    path, ref, artifact, result, receipt, progress = complete(sandbox)
    progress = switch_to_claude(progress, receipt)
    save(client.job_path(JOB, ".progress.json"), progress)
    status(ref)
    assert json.loads(path.read_text(encoding="utf-8"))["qc_receipt_verified"] is False  # no quota_switch: mismatch
    progress["quota_switch"] = dict(from_executor="codex", from_model="gpt-6-astra", to_executor="claude",
                                    to_model="sonnet", reason="codex 7 天窗 92%")
    save(client.job_path(JOB, ".progress.json"), progress)
    assert status(ref) == 0
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["state"] == "qc_pass" and saved["qc_receipt_verified"] is True


def test_quota_switch_never_allows_a_same_family_reviewer(sandbox):
    path, ref, artifact, result, receipt, progress = complete(sandbox)
    value = json.loads(receipt.read_text(encoding="utf-8"))
    value.update(executor="claude", executor_family="Anthropic", qc="claude", qc_family="Anthropic")
    save(receipt, value)
    progress.update(qc_reviewer="claude", qc_receipt_sha256=sha(receipt.read_bytes()),
                    quota_switch=dict(from_executor="codex", to_executor="claude"))
    save(client.job_path(JOB, ".progress.json"), progress)
    status(ref)
    assert json.loads(path.read_text(encoding="utf-8"))["qc_receipt_verified"] is False
    assert forge.EXECUTOR_FAMILY["claude"] == "Anthropic"
