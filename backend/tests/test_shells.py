"""应用级分卷外壳（ZSH1）测试：GF 运算、切分、恢复、异常与统计。"""
import itertools
import json
import time
import uuid
from pathlib import Path

import pytest

from app import gf256
from app.db import Database
from app.samples import build_sample_zip
from app.shell_manager import ShellManager, new_group_id
from app.volumes import (
    HEADER_SIZE, ROLES, ManifestError, ReadMeter, ShellError, WorkingSet,
    build_shell, manifest_sha256, recover_shell, scan_inputs, validate_manifest,
    volume_name,
)


# ---------------- GF(2^8) ----------------
def test_gf_mul_matches_polynomial_reduction():
    # 2·128：x^8 mod (x^8+x^4+x^3+x^2+1) = x^4+x^3+x^2+1 = 0x1D
    assert gf256.mul(2, 128) == 0x1D
    assert gf256.mul(2, 2) == 4
    assert gf256.mul(4, 2) == 8
    assert gf256.mul(0, 99) == 0 and gf256.mul(99, 0) == 0
    # 交换律/与标量结果一致
    for a, b in ((3, 7), (0x53, 0xCA), (255, 254)):
        assert gf256.mul(a, b) == gf256.mul(b, a)


def test_gf_inv_div_roundtrip():
    for a in (1, 2, 3, 6, 0x8E, 255):
        assert gf256.mul(a, gf256.inv(a)) == 1
        assert gf256.div(a, a) == 1
    with pytest.raises(ZeroDivisionError):
        gf256.inv(0)


def test_gf_block_ops():
    d0, d1, d2 = bytes(range(256)), bytes(reversed(range(256))), b"\x5a" * 256
    p = gf256.xor_blocks(d0, d1, d2)
    assert p == bytes(a ^ b ^ 0x5A for a, b in zip(d0, d1))
    q = gf256.combine([(1, d0), (2, d1), (4, d2)])
    assert q == bytes(a ^ gf256.mul(2, b) ^ gf256.mul(4, 0x5A)
                      for a, b in zip(d0, d1))
    assert gf256.mul_block(d0, 1) == d0
    assert gf256.mul_block(d0, 0) == bytes(256)


def test_solve3_recovers_known_answer():
    # 可用 {d0, p, q}，恢复 d2：d2 = 3·inv(6)·d0 ⊕ 2·inv(6)·p ⊕ inv(6)·q
    coeffs = gf256.solve3([(1, 0, 0), (1, 1, 1), (1, 2, 4)], 2)
    inv6 = gf256.inv(6)
    assert coeffs == (gf256.mul(3, inv6), gf256.mul(2, inv6), inv6)
    # 任取三行都可解（本外壳的编码矩阵任意三行非奇异）
    rows = [(1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 1, 1), (1, 2, 4)]
    for combo in itertools.combinations(range(5), 3):
        for target in range(3):
            assert gf256.solve3([rows[i] for i in combo], target) is not None


# ---------------- 切分 ----------------
@pytest.fixture()
def shell_mgr(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    db = Database(ws / "app.db")
    mgr = ShellManager(ws, db)
    yield mgr
    db.close()


@pytest.fixture()
def sample_zip(tmp_path: Path) -> Path:
    path = tmp_path / "sample.zip"
    build_sample_zip(path, "standard")
    return path


@pytest.fixture()
def group(shell_mgr: ShellManager, sample_zip: Path) -> dict:
    return shell_mgr.create_group(sample_zip, "sample.zip", 128)


def _wait(mgr: ShellManager, rid: str, want=("done", "failed", "cancelled"),
          timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        rec = mgr.get_recovery(rid)
        if rec["status"] in want:
            return rec
        time.sleep(0.02)
    raise AssertionError(f"恢复未进入 {want}")


def test_build_shell_layout_and_manifest(shell_mgr, sample_zip, group):
    gid = group["group_id"]
    gdir = shell_mgr.shells_dir / gid
    # 五种角色各一个卷文件
    for role in ROLES:
        assert (gdir / "volumes" / volume_name(gid, role)).exists()
    manifest = json.loads((gdir / "manifest.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    src = sample_zip.read_bytes()
    assert manifest["source_length"] == len(src)
    assert manifest["source_sha256"] is not None
    # 条带数 = ceil(源长 / (3·块长))；末条带补零
    bs = manifest["block_size"]
    assert manifest["stripe_count"] == (len(src) + 3 * bs - 1) // (3 * bs)
    # 每角色每块都有 SHA-256
    for role in ROLES:
        assert len(manifest["block_hashes"][role]) == manifest["stripe_count"]
    # 卷头与清单绑定
    scanned = scan_inputs(gdir / "volumes", manifest)
    assert len(scanned.usable) == 5
    assert not scanned.role_exclusions()
    # 清单声明不是标准多卷 ZIP
    assert "不是标准多卷 ZIP" in manifest["notice"]


def test_manifest_validation_rejects_bad_structure():
    with pytest.raises(ManifestError, match="错误清单"):
        validate_manifest({"format": "zshell/1"})
    good = {
        "format": "zshell/1", "group_id": "sh-abcdefghijklm", "block_size": 128,
        "stripe_count": 2, "source_length": 700,
        "source_sha256": "0" * 64,
        "block_hashes": {r: ["0" * 64, "1" * 64] for r in ROLES},
    }
    validate_manifest(good)
    bad = dict(good, stripe_count=9)
    with pytest.raises(ManifestError):
        validate_manifest(bad)


# ---------------- 恢复 ----------------
def test_recover_clean_roundtrip_both_strategies(shell_mgr, sample_zip, group):
    gid = group["group_id"]
    for strategy in ("whole", "stripe"):
        rec = shell_mgr.start_recovery(gid, strategy, "original", [])
        rec = _wait(shell_mgr, rec["id"])
        assert rec["status"] == "done", rec["error"]
        rep = rec["report_json"]
        assert rep["blocks_ok"] == rep["blocks_total"]
        assert rep["source_sha256_ok"] is True
        assert rep["zip_verdict"]["usable"] is True
        cand = Path(rec["candidate_path"])
        assert cand.read_bytes() == sample_zip.read_bytes()


@pytest.mark.parametrize("pair", list(itertools.combinations(ROLES, 2)))
def test_recover_with_any_two_roles_masked(shell_mgr, sample_zip, group, pair):
    gid = group["group_id"]
    masks = [{"role": pair[0], "stripes": [1]}, {"role": pair[1], "stripes": [1]}]
    rec = shell_mgr.start_recovery(gid, "whole", "original", masks)
    rec = _wait(shell_mgr, rec["id"])
    assert rec["status"] == "done", rec["error"]
    assert Path(rec["candidate_path"]).read_bytes() == sample_zip.read_bytes()
    stripe = rec["report_json"]["stripes"][1]
    assert stripe["roles"][pair[0]] == "masked"
    if set(pair) != {"p", "q"}:
        assert stripe["equations"], "缺数据块时应给出实际恢复方程"


def test_recover_staggered_stripes(shell_mgr, sample_zip, group):
    """不同条带损坏位置不同：条带1缺 d0+p，条带2缺 d2+q。"""
    gid = group["group_id"]
    masks = [{"role": "d0", "stripes": [1]}, {"role": "p", "stripes": [1]},
             {"role": "d2", "stripes": [2]}, {"role": "q", "stripes": [2]}]
    rec = shell_mgr.start_recovery(gid, "stripe", "original", masks)
    rec = _wait(shell_mgr, rec["id"])
    assert rec["status"] == "done", rec["error"]
    rep = rec["report_json"]
    assert rep["stripes"][1]["equations"] != rep["stripes"][2]["equations"]
    assert Path(rec["candidate_path"]).read_bytes() == sample_zip.read_bytes()


def test_three_blocks_masked_is_insufficient(shell_mgr, group):
    gid = group["group_id"]
    masks = [{"role": r, "stripes": [1]} for r in ("d0", "d1", "p")]
    rec = shell_mgr.start_recovery(gid, "whole", "original", masks)
    rec = _wait(shell_mgr, rec["id"])
    assert rec["status"] == "failed"
    assert "资料不足" in rec["error"]
    stripe = rec["report_json"]["stripes"][1]
    assert "资料不足" in stripe["reason"]
    # 失败不留候选半成品
    assert not list((shell_mgr.shells_dir / gid / "candidates").glob("*.partial"))
    assert rec["candidate_path"] is None


def test_masks_do_not_modify_volumes(shell_mgr, group):
    gid = group["group_id"]
    vdir = shell_mgr.shells_dir / gid / "volumes"
    before = {p.name: p.read_bytes() for p in vdir.glob("*.zvol")}
    masks = [{"role": "d0"}, {"role": "q"}]  # 整角色遮蔽
    rec = shell_mgr.start_recovery(gid, "whole", "original", masks)
    _wait(shell_mgr, rec["id"])
    after = {p.name: p.read_bytes() for p in vdir.glob("*.zvol")}
    assert before == after


# ---------------- 异常（演练接收区） ----------------
def test_truncated_volume_block_is_erasure_with_reason(shell_mgr, sample_zip, group):
    gid = group["group_id"]
    shell_mgr.drill_reset(gid)
    shell_mgr.drill_anomaly(gid, {"type": "truncate", "role": "d1"})
    rec = shell_mgr.start_recovery(gid, "whole", "drill", [])
    rec = _wait(shell_mgr, rec["id"])
    assert rec["status"] == "done", rec["error"]
    reasons = [x for s in rec["report_json"]["stripes"]
               for x in s["reasons"].values() if "截断" in x]
    assert reasons, "截断必须留下明确原因"
    assert Path(rec["candidate_path"]).read_bytes() == sample_zip.read_bytes()


def test_corrupt_block_never_treated_as_zero(shell_mgr, sample_zip, group):
    gid = group["group_id"]
    shell_mgr.drill_reset(gid)
    shell_mgr.drill_anomaly(gid, {"type": "corrupt", "role": "d0", "stripe": 2})
    rec = shell_mgr.start_recovery(gid, "stripe", "drill", [])
    rec = _wait(shell_mgr, rec["id"])
    assert rec["status"] == "done", rec["error"]
    stripe = rec["report_json"]["stripes"][2]
    assert stripe["roles"]["d0"] == "corrupt"
    assert "不当零使用" in stripe["reasons"]["d0"]
    assert "d0" in stripe["recovered"]
    assert Path(rec["candidate_path"]).read_bytes() == sample_zip.read_bytes()


def test_corrupt_three_blocks_fails(shell_mgr, group):
    gid = group["group_id"]
    shell_mgr.drill_reset(gid)
    for role in ("d0", "d1", "q"):
        shell_mgr.drill_anomaly(gid, {"type": "corrupt", "role": role, "stripe": 0})
    rec = shell_mgr.start_recovery(gid, "whole", "drill", [])
    rec = _wait(shell_mgr, rec["id"])
    assert rec["status"] == "failed"
    assert "资料不足" in rec["error"]


def test_foreign_group_volume_never_mixed(shell_mgr, sample_zip, group):
    gid = group["group_id"]
    other_zip = sample_zip.parent / "other.zip"
    build_sample_zip(other_zip, "collision")
    gid2 = shell_mgr.create_group(other_zip, "other.zip", 128)["group_id"]
    shell_mgr.drill_reset(gid)
    shell_mgr.drill_anomaly(gid, {"type": "foreign", "from_group": gid2, "role": "d1"})
    shell_mgr.drill_anomaly(gid, {"type": "drop", "role": "d1"})  # 只剩余异组卷
    rec = shell_mgr.start_recovery(gid, "whole", "drill", [])
    rec = _wait(shell_mgr, rec["id"])
    assert rec["status"] == "done", rec["error"]
    stripe = rec["report_json"]["stripes"][0]
    assert stripe["roles"]["d1"] == "excluded"
    assert "另一组" in stripe["reasons"]["d1"]
    # 恢复出的仍是本组源字节，异组内容没有混入
    assert Path(rec["candidate_path"]).read_bytes() == sample_zip.read_bytes()


def test_duplicate_role_conflict_excludes_role(shell_mgr, sample_zip, group):
    gid = group["group_id"]
    shell_mgr.drill_reset(gid)
    shell_mgr.drill_anomaly(gid, {"type": "duplicate", "role": "d1"})
    rec = shell_mgr.start_recovery(gid, "whole", "drill", [])
    rec = _wait(shell_mgr, rec["id"])
    assert rec["status"] == "done", rec["error"]
    stripe = rec["report_json"]["stripes"][0]
    assert stripe["roles"]["d1"] == "conflict"
    assert "重复卷" in stripe["reasons"]["d1"]
    assert Path(rec["candidate_path"]).read_bytes() == sample_zip.read_bytes()


def test_tampered_manifest_breaks_binding(shell_mgr, group):
    gid = group["group_id"]
    shell_mgr.drill_reset(gid)
    shell_mgr.drill_anomaly(gid, {"type": "manifest", "mode": "tamper"})
    rec = shell_mgr.start_recovery(gid, "whole", "drill", [])
    rec = _wait(shell_mgr, rec["id"])
    assert rec["status"] == "failed"
    stripe = rec["report_json"]["stripes"][0]
    assert stripe["roles"]["d0"] == "excluded"
    assert "清单" in stripe["reasons"]["d0"]


def test_structurally_broken_manifest_rejected(shell_mgr, group):
    gid = group["group_id"]
    shell_mgr.drill_reset(gid)
    shell_mgr.drill_anomaly(gid, {"type": "manifest", "mode": "structure"})
    with pytest.raises(ManifestError, match="错误清单"):
        shell_mgr.start_recovery(gid, "whole", "drill", [])


def test_dropped_volume_is_missing_input(shell_mgr, sample_zip, group):
    gid = group["group_id"]
    shell_mgr.drill_reset(gid)
    shell_mgr.drill_anomaly(gid, {"type": "drop", "role": "q"})
    rec = shell_mgr.start_recovery(gid, "whole", "drill", [])
    rec = _wait(shell_mgr, rec["id"])
    assert rec["status"] == "done", rec["error"]
    assert rec["report_json"]["stripes"][0]["roles"]["q"] == "missing"
    assert Path(rec["candidate_path"]).read_bytes() == sample_zip.read_bytes()


# ---------------- 取消 / 重启 / 绑定 ----------------
def test_cancel_keeps_volumes_and_removes_partial(shell_mgr, group):
    gid = group["group_id"]
    vdir = shell_mgr.shells_dir / gid / "volumes"
    before = {p.name: p.read_bytes() for p in vdir.glob("*.zvol")}
    rec = shell_mgr.start_recovery(gid, "stripe", "original", [],
                                   step_delay_ms=50)
    shell_mgr.cancel_recovery(rec["id"])
    rec = _wait(shell_mgr, rec["id"], want=("cancelled", "done"))
    assert rec["status"] == "cancelled"
    assert not list((shell_mgr.shells_dir / gid / "candidates").glob("*.partial"))
    after = {p.name: p.read_bytes() for p in vdir.glob("*.zvol")}
    assert before == after  # 取消保源卷


def test_startup_marks_running_interrupted_and_cleans(shell_mgr, group):
    gid = group["group_id"]
    rid = uuid.uuid4().hex[:12]
    shell_mgr.db.execute(
        "INSERT INTO shell_recoveries(id, group_id, manifest_sha256,"
        " input_fingerprint, strategy, source, masks_json, status, progress_json,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (rid, gid, "m", "f", "whole", "original", "[]", "running", "{}",
         time.time(), time.time()))
    partial = shell_mgr.shells_dir / gid / "candidates" / f"{rid}.zip.partial"
    partial.write_bytes(b"half-done")
    summaries = shell_mgr.recover_on_startup()
    assert summaries and summaries[0]["result"] == "interrupted"
    rec = shell_mgr.get_recovery(rid)
    assert rec["status"] == "interrupted"
    assert "进程重启" in rec["error"]
    assert not partial.exists()


def test_recovery_bound_to_group_and_inputs(shell_mgr, sample_zip, group):
    """重开不能把上一组半成品拼到新组：作业按组隔离，且记录清单+输入指纹。"""
    gid = group["group_id"]
    other = shell_mgr.create_group(sample_zip, "sample-again.zip", 128)
    gid2 = other["group_id"]
    assert gid2 != gid
    rec = shell_mgr.start_recovery(gid, "whole", "original", [])
    rec = _wait(shell_mgr, rec["id"])
    assert rec["status"] == "done"
    # 新组没有任何恢复记录；旧组的记录只属于旧组
    assert shell_mgr.list_recoveries(gid2) == []
    mine = shell_mgr.list_recoveries(gid)
    assert all(r["group_id"] == gid for r in mine)
    r0 = mine[0]
    assert len(r0["manifest_sha256"]) == 64 and len(r0["input_fingerprint"]) == 64
    # 输入变化后指纹变化（演练区注入异常 → 新指纹）
    shell_mgr.drill_reset(gid)
    shell_mgr.drill_anomaly(gid, {"type": "corrupt", "role": "d0", "stripe": 0})
    rec2 = shell_mgr.start_recovery(gid, "whole", "drill", [])
    rec2 = _wait(shell_mgr, rec2["id"])
    assert rec2["input_fingerprint"] != r0["input_fingerprint"]


# ---------------- 统计与策略对比 ----------------
def test_compare_stats_reflect_strategy_tradeoff(shell_mgr, group):
    gid = group["group_id"]
    result = shell_mgr.compare(gid, "original", 10)
    whole, stripe = (result["strategies"][k] for k in ("whole", "stripe"))
    assert whole["all_ok"] and stripe["all_ok"]
    # 整卷：首轮读入后复用 → 重复读取量为 0；峰值随整个包增长
    assert whole["repeated_read_bytes"] == 0
    assert whole["total_read_calls"] == 5
    assert whole["max_peak_working_bytes"] > 5 * 128 * result["stripe_count"] // 2
    # 逐条带：每轮重读 → 重复读取量随轮数累积；峰值只有少量块
    assert stripe["repeated_read_bytes"] > 0
    assert stripe["total_read_calls"] > whole["total_read_calls"]
    assert stripe["max_peak_working_bytes"] <= 8 * 128
    assert stripe["max_peak_working_bytes"] < whole["max_peak_working_bytes"]


def test_whole_cache_reused_across_recoveries(shell_mgr, group):
    gid = group["group_id"]
    rec1 = shell_mgr.start_recovery(gid, "whole", "original", [])
    rec1 = _wait(shell_mgr, rec1["id"])
    assert rec1["report_json"]["stats"]["read_calls"] == 5
    # 第二次同输入恢复：整卷缓存命中，零读调用
    rec2 = shell_mgr.start_recovery(gid, "whole", "original",
                                    [{"role": "d0", "stripes": [0]},
                                     {"role": "p", "stripes": [0]}])
    rec2 = _wait(shell_mgr, rec2["id"])
    assert rec2["status"] == "done"
    assert rec2["report_json"]["stats"]["read_calls"] == 0


def test_register_candidate_goes_through_base_reader(shell_mgr, sample_zip, group):
    gid = group["group_id"]
    rec = shell_mgr.start_recovery(gid, "whole", "original", [])
    rec = _wait(shell_mgr, rec["id"])
    captured = {}

    def save_archive(name, content):
        captured["name"] = name
        captured["content"] = content
        return {"archive_id": "x1", "filename": name}

    view = shell_mgr.register_candidate(rec["id"], save_archive)
    assert view["archive_id"] == "x1"
    assert captured["content"] == sample_zip.read_bytes()
    with pytest.raises(ShellError):
        shell_mgr.register_candidate("nonexistent", save_archive)


# ---------------- 底层 recover_shell 直接测试 ----------------
def test_recover_shell_meter_counts(tmp_path, sample_zip):
    gid = new_group_id()
    gdir = tmp_path / gid
    manifest = build_shell(sample_zip, gdir, 128, gid, "s.zip")
    manifest = json.loads((gdir / "manifest.json").read_text())
    scanned = scan_inputs(gdir / "volumes", manifest)
    meter, ws = ReadMeter(), WorkingSet()
    report = recover_shell(manifest, scanned.usable, set(), "stripe",
                           tmp_path / "cand.zip", meter, ws, whole_cache=None)
    assert report["ok"]
    s = manifest["stripe_count"]
    # 逐条带：每卷 1 次卷头读 + 每块 1 次
    assert report["stats"]["read_calls"] == 5 + 5 * s
    assert report["stats"]["peak_working_bytes"] <= 8 * 128
    # 整体 SHA-256 与逐块核验都通过才 ok
    assert report["source_sha256_ok"] is True
    assert report["candidate"]["sha256"] == manifest["source_sha256"]


def test_header_size_constant():
    assert HEADER_SIZE == 70
