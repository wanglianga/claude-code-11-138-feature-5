"""分卷外壳编排：组建卷、演练区异常注入、遮蔽恢复作业、策略对比。

- 组目录布局（应用受管工作区 shells/ 下）：
    shells/<group_id>/manifest.json     权威清单
    shells/<group_id>/volumes/*.zvol    原始五卷（创建后不再修改）
    shells/<group_id>/drill/            演练接收区：卷与清单的副本，异常注入只发生在这里
    shells/<group_id>/candidates/       恢复输出的独立候选
- 恢复作业持久化在 SQLite（shell_recoveries），记录组身份、清单哈希与输入指纹：
  进度绑定清单与输入身份；进程重开时在跑的作业标记为 interrupted 并清理半成品，
  绝不会把上一组的半成品继续拼到新组。
- 遮蔽（masks）只是内存中的“临时不可用”集合，不修改任何输入卷。
"""
from __future__ import annotations

import itertools
import json
import shutil
import threading
import time
import uuid
from pathlib import Path

from .db import Database
from .volumes import (
    HEADER_SIZE, ROLES, ManifestError, ReadMeter, ShellError,
    WorkingSet, build_shell, manifest_sha256, recover_shell, scan_inputs,
    validate_manifest, volume_name,
)

BLOCK_SIZE_CHOICES = (128, 1024, 4096, 65536, 262144, 1048576)
ROLE_PAIRS = list(itertools.combinations(ROLES, 2))


def new_group_id() -> str:
    return "sh-" + uuid.uuid4().hex[:13]  # 恰好 16 字符，与卷头字段等长


def _row_to_recovery(row) -> dict:
    d = dict(row)
    for key in ("masks_json", "progress_json", "report_json"):
        d[key] = json.loads(d[key]) if d[key] else ([] if key == "masks_json" else None)
    d["cancel_requested"] = bool(d["cancel_requested"])
    return d


class ShellManager:
    def __init__(self, workspace: Path, db: Database):
        self.ws = Path(workspace).resolve()
        self.shells_dir = self.ws / "shells"
        self.shells_dir.mkdir(parents=True, exist_ok=True)
        self.db = db
        self._whole_caches: dict[tuple, dict] = {}   # (gid, source, fp) -> {"volumes": ...}
        self._cache_lock = threading.Lock()
        self._threads: dict[str, threading.Thread] = {}

    # ---------------- 组 ----------------
    def _group_dir(self, group_id: str) -> Path:
        if not group_id or len(group_id) != 16 or not group_id.startswith("sh-"):
            raise ShellError("组身份非法")
        d = (self.shells_dir / group_id).resolve()
        if not d.is_relative_to(self.shells_dir):
            raise ShellError("组身份非法")
        return d

    def _load_manifest(self, group_id: str, source: str = "original") -> dict:
        base = self._group_dir(group_id)
        path = base / ("drill/manifest.json" if source == "drill" else "manifest.json")
        if not path.exists():
            raise ShellError(f"清单不存在（{source}）")
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ManifestError(f"错误清单：无法解析 manifest.json（{exc}）") from exc
        return validate_manifest(obj)

    def create_group(self, archive_path: Path, source_name: str,
                     block_size: int) -> dict:
        if block_size not in BLOCK_SIZE_CHOICES:
            raise ShellError(f"块长需为 {BLOCK_SIZE_CHOICES} 之一")
        group_id = new_group_id()
        group_dir = self._group_dir(group_id)
        group_dir.mkdir(parents=True, exist_ok=False)
        try:
            manifest = build_shell(archive_path, group_dir, block_size,
                                   group_id, source_name)
        except Exception:
            shutil.rmtree(group_dir, ignore_errors=True)
            raise
        (group_dir / "candidates").mkdir(exist_ok=True)
        return self.group_summary(group_id, manifest)

    def group_summary(self, group_id: str, manifest: dict | None = None) -> dict:
        if manifest is None:
            manifest = self._load_manifest(group_id)
        return {
            "group_id": group_id,
            "source_name": manifest["source_name"],
            "source_length": manifest["source_length"],
            "block_size": manifest["block_size"],
            "stripe_count": manifest["stripe_count"],
            "source_sha256": manifest["source_sha256"],
            "manifest_sha256": manifest_sha256(manifest),
            "created_at": manifest.get("created_at"),
        }

    def list_groups(self) -> list[dict]:
        out = []
        for d in sorted(self.shells_dir.iterdir()):
            if not d.is_dir():
                continue
            try:
                out.append(self.group_summary(d.name))
            except ShellError:
                out.append({"group_id": d.name, "broken": True,
                            "error": "清单缺失或非法"})
        return out

    def get_group(self, group_id: str) -> dict:
        manifest = self._load_manifest(group_id)
        summary = self.group_summary(group_id, manifest)
        original = scan_inputs(self._group_dir(group_id) / "volumes", manifest)
        summary["volumes"] = [
            {"name": f.name, "role": f.role, "size": f.size,
             "status": f.status, "reason": f.reason}
            for f in original.files
        ]
        summary["roles_present"] = sorted(original.usable.keys())
        summary["drill"] = self.drill_status(group_id, manifest)
        summary["recoveries"] = self.list_recoveries(group_id)
        return summary

    # ---------------- 演练接收区 ----------------
    def drill_reset(self, group_id: str) -> dict:
        base = self._group_dir(group_id)
        manifest = self._load_manifest(group_id)
        drill = base / "drill"
        if drill.exists():
            shutil.rmtree(drill)
        drill.mkdir()
        for f in (base / "volumes").glob("*.zvol"):
            shutil.copy2(f, drill / f.name)
        shutil.copy2(base / "manifest.json", drill / "manifest.json")
        self._drop_caches(group_id)
        return self.drill_status(group_id, manifest)

    def drill_status(self, group_id: str, manifest: dict | None = None) -> dict:
        base = self._group_dir(group_id)
        drill = base / "drill"
        if not drill.exists():
            return {"exists": False, "files": []}
        try:
            m = manifest or self._load_manifest(group_id, "drill")
            scanned = scan_inputs(drill, m)
            files = [{"name": f.name, "role": f.role, "size": f.size,
                      "status": f.status, "reason": f.reason} for f in scanned.files]
            manifest_ok = True
            manifest_error = None
        except ManifestError as exc:
            files = [{"name": p.name, "role": None, "size": p.stat().st_size,
                      "status": "unscanned", "reason": "清单非法，未扫描"}
                     for p in sorted(drill.glob("*.zvol"))]
            manifest_ok = False
            manifest_error = str(exc)
        return {"exists": True, "files": files,
                "manifest_ok": manifest_ok, "manifest_error": manifest_error}

    def drill_anomaly(self, group_id: str, spec: dict) -> dict:
        """在演练接收区制造接收异常（只动副本，原始卷不受影响）。"""
        base = self._group_dir(group_id)
        drill = base / "drill"
        if not drill.exists():
            raise ShellError("演练接收区不存在，请先重置")
        kind = spec.get("type")
        role = spec.get("role")
        manifest = self._load_manifest(group_id, "drill")

        def role_file(r: str) -> Path:
            if r not in ROLES:
                raise ShellError(f"角色 {r} 非法")
            return drill / volume_name(manifest["group_id"], r)

        if kind == "truncate":
            target = role_file(role)
            if not target.exists():
                raise ShellError(f"演练区没有 {target.name}")
            size = target.stat().st_size
            keep = spec.get("keep_bytes")
            keep = int(keep) if keep is not None else max(0, size - 137)
            if not (0 <= keep < size):
                raise ShellError("keep_bytes 必须小于当前文件大小")
            with open(target, "r+b") as fh:
                fh.truncate(keep)
            msg = f"已把 {target.name} 截断到 {keep} 字节（原 {size}）"
        elif kind == "corrupt":
            target = role_file(role)
            stripe = int(spec.get("stripe", 0))
            bs = manifest["block_size"]
            off = HEADER_SIZE + stripe * bs
            if stripe < 0 or stripe >= manifest["stripe_count"]:
                raise ShellError("条带号越界")
            with open(target, "r+b") as fh:
                fh.seek(off)
                raw = bytearray(fh.read(bs))
                if len(raw) < 16:
                    raise ShellError("目标块不完整，无法注入损坏")
                for i in range(16):  # 翻转让 SHA-256 必然不符
                    raw[i] ^= 0xFF
                fh.seek(off)
                fh.write(bytes(raw))
            msg = f"已损坏 {target.name} 第 {stripe} 条带的 16 字节"
        elif kind == "duplicate":
            src = role_file(role)
            if not src.exists():
                raise ShellError(f"演练区没有 {src.name}")
            dst = drill / f"{src.stem}.copy.zvol"
            shutil.copy2(src, dst)
            if spec.get("corrupt_copy"):
                with open(dst, "r+b") as fh:
                    fh.seek(HEADER_SIZE)
                    b = fh.read(1)
                    fh.seek(HEADER_SIZE)
                    fh.write(bytes([b[0] ^ 0xFF]) if b else b"\0")
            msg = f"已放入重复角色卷 {dst.name}（与 {src.name} 冲突）"
        elif kind == "foreign":
            other = spec.get("from_group")
            if not other or other == group_id:
                raise ShellError("from_group 需为另一个组")
            other_manifest = self._load_manifest(other)
            src = (self._group_dir(other) / "volumes"
                   / volume_name(other, role))
            if not src.exists():
                raise ShellError(f"另一组没有 {src.name}")
            # 文件名伪装成本组命名，卷头组身份仍是另一组
            dst = drill / f"alias-{volume_name(group_id, role)}"
            shutil.copy2(src, dst)
            msg = (f"已放入异组卷 {dst.name}（内容来自 {other} 的 {role}，"
                   f"组身份 {other_manifest['group_id']}）")
        elif kind == "manifest":
            mpath = drill / "manifest.json"
            mode = spec.get("mode", "tamper")
            if mode == "tamper":
                obj = json.loads(mpath.read_text(encoding="utf-8"))
                sha = obj["source_sha256"]
                obj["source_sha256"] = ("0" if sha[0] != "0" else "1") + sha[1:]
                mpath.write_text(json.dumps(obj, ensure_ascii=False, indent=1),
                                 encoding="utf-8")
                msg = "已篡改演练区清单的源 SHA-256（卷头绑定哈希将不再相符）"
            elif mode == "structure":
                obj = json.loads(mpath.read_text(encoding="utf-8"))
                obj.pop("stripe_count", None)
                mpath.write_text(json.dumps(obj, ensure_ascii=False, indent=1),
                                 encoding="utf-8")
                msg = "已破坏演练区清单结构（移除 stripe_count）"
            else:
                raise ShellError(f"未知清单异常模式 {mode}")
        elif kind == "drop":
            target = role_file(role)
            if not target.exists():
                raise ShellError(f"演练区没有 {target.name}")
            target.unlink()
            msg = f"已移除 {target.name}（模拟输入缺失）"
        else:
            raise ShellError(f"未知异常类型 {kind}")
        self._drop_caches(group_id)
        result = self.drill_status(group_id)
        result["message"] = msg
        return result

    # ---------------- 恢复作业 ----------------
    def _inputs_for(self, group_id: str, source: str):
        manifest = self._load_manifest(group_id, source)
        directory = (self._group_dir(group_id) /
                     ("drill" if source == "drill" else "volumes"))
        scanned = scan_inputs(directory, manifest)
        return manifest, scanned

    def _drop_caches(self, group_id: str) -> None:
        with self._cache_lock:
            for key in [k for k in self._whole_caches if k[0] == group_id]:
                self._whole_caches.pop(key, None)

    def _cache_for(self, group_id: str, source: str, fingerprint: str) -> dict:
        key = (group_id, source, fingerprint)
        with self._cache_lock:
            # 只保留少量驻留缓存；键不同（输入变了）即自然失效
            if len(self._whole_caches) > 4:
                for k in list(self._whole_caches)[:1]:
                    self._whole_caches.pop(k, None)
            return self._whole_caches.setdefault(key, {})

    @staticmethod
    def normalize_masks(raw_masks, stripe_count: int) -> set:
        """[{"role": "d1"}] 或 [{"role":"d1","stripes":[0,2]}] → {(role, stripe)}"""
        masks = set()
        for m in raw_masks or []:
            role = m.get("role")
            if role not in ROLES:
                raise ShellError(f"遮蔽角色 {role} 非法")
            stripes = m.get("stripes")
            if stripes is None:
                masks.update((role, s) for s in range(stripe_count))
            else:
                for s in stripes:
                    s = int(s)
                    if not (0 <= s < stripe_count):
                        raise ShellError(f"遮蔽条带号 {s} 越界（共 {stripe_count} 条带）")
                    masks.add((role, s))
        return masks

    def start_recovery(self, group_id: str, strategy: str, source: str,
                       raw_masks, step_delay_ms: int = 0) -> dict:
        if source not in ("original", "drill"):
            raise ShellError("source 必须是 original/drill")
        manifest, scanned = self._inputs_for(group_id, source)
        masks = self.normalize_masks(raw_masks, manifest["stripe_count"])
        rid = uuid.uuid4().hex[:12]
        now = time.time()
        self.db.execute(
            "INSERT INTO shell_recoveries(id, group_id, manifest_sha256,"
            " input_fingerprint, strategy, source, masks_json, status,"
            " progress_json, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (rid, group_id, manifest_sha256(manifest), scanned.fingerprint,
             strategy, source, json.dumps(raw_masks or [], ensure_ascii=False),
             "running", json.dumps({"done": 0, "total": manifest["stripe_count"]}),
             now, now),
        )
        t = threading.Thread(
            target=self._recovery_worker,
            args=(rid, group_id, manifest, scanned, masks, strategy, source,
                  max(0, step_delay_ms) / 1000.0),
            daemon=True,
        )
        self._threads[rid] = t
        t.start()
        return self.get_recovery(rid)

    def _update_recovery(self, rid: str, **fields) -> None:
        fields["updated_at"] = time.time()
        sets = ", ".join(f"{k}=?" for k in fields)
        params = tuple(
            json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
            for k, v in fields.items()
        )
        self.db.execute(f"UPDATE shell_recoveries SET {sets} WHERE id=?",
                        (*params, rid))

    def _recovery_worker(self, rid, group_id, manifest, scanned, masks,
                         strategy, source, step_delay) -> None:
        group_dir = self._group_dir(group_id)
        candidate = group_dir / "candidates" / f"{rid}.zip"
        candidate.parent.mkdir(parents=True, exist_ok=True)
        meter = ReadMeter()
        workset = WorkingSet()
        cache = (self._cache_for(group_id, source, scanned.fingerprint)
                 if strategy == "whole" else None)

        def cancel_check() -> bool:
            row = self.db.query_one(
                "SELECT cancel_requested FROM shell_recoveries WHERE id=?", (rid,))
            return bool(row and row["cancel_requested"])

        def progress(done, total):
            self._update_recovery(rid, progress_json={"done": done, "total": total})

        try:
            report = recover_shell(
                manifest, scanned.usable, masks, strategy, candidate,
                meter, workset, whole_cache=cache,
                role_exclusions=scanned.role_exclusions(),
                cancel_check=cancel_check, progress_cb=progress,
                step_delay=step_delay,
            )
        except Exception as exc:  # noqa: BLE001 —— 业务外异常也要落库
            self._update_recovery(rid, status="failed", error=str(exc))
            return
        report["excluded_inputs"] = [
            {"name": f.name, "role": f.role, "status": f.status,
             "reason": f.reason}
            for f in scanned.files if f.status != "ok"
        ]
        report["masks"] = sorted([f"{r}#{s}" for r, s in masks])
        # 成功后再交基础 ZIP 读取器判定候选是否可用
        if report.get("ok"):
            from .zipreader import ZipRejectedError, read_archive
            try:
                arc = read_archive(str(candidate))
                report["zip_verdict"] = {
                    "usable": True,
                    "detail": f"基础读取器接受：{arc.file_count} 个文件条目",
                    "file_count": arc.file_count,
                }
            except ZipRejectedError as exc:
                report["zip_verdict"] = {"usable": False, "detail": str(exc)}
        if report.get("cancelled"):
            self._update_recovery(rid, status="cancelled", report_json=report)
        elif report.get("ok"):
            self._update_recovery(
                rid, status="done", report_json=report,
                candidate_path=report["candidate"]["path"])
        else:
            self._update_recovery(
                rid, status="failed", report_json=report,
                error="；".join(report["failure_reasons"])[:500])

    def get_recovery(self, rid: str) -> dict:
        row = self.db.query_one("SELECT * FROM shell_recoveries WHERE id=?", (rid,))
        if row is None:
            raise ShellError("恢复作业不存在")
        return _row_to_recovery(row)

    def list_recoveries(self, group_id: str) -> list[dict]:
        rows = self.db.query(
            "SELECT * FROM shell_recoveries WHERE group_id=? ORDER BY created_at",
            (group_id,))
        return [_row_to_recovery(r) for r in rows]

    def cancel_recovery(self, rid: str) -> dict:
        rec = self.get_recovery(rid)
        if rec["status"] != "running":
            raise ShellError("仅进行中的恢复可取消")
        self._update_recovery(rid, cancel_requested=1)
        return self.get_recovery(rid)

    def register_candidate(self, rid: str, save_archive) -> dict:
        """把字节恢复成功的候选交回归档库（基础读取器会再次严格解析）。"""
        rec = self.get_recovery(rid)
        if rec["status"] != "done" or not rec["candidate_path"]:
            raise ShellError("仅字节恢复成功的候选可登记为归档")
        path = Path(rec["candidate_path"])
        if not path.exists():
            raise ShellError("候选文件已不存在")
        return save_archive(f"recovered-{rec['group_id']}-{rid}.zip",
                            path.read_bytes())

    # ---------------- 策略对比 ----------------
    def compare(self, group_id: str, source: str, rounds: int) -> dict:
        """同一多条带包上反复选择不同两个块临时不可用，对比两种策略。

        统计峰值工作字节、文件读调用与重复读取量（不只是矩阵运算次数）。
        """
        manifest, scanned = self._inputs_for(group_id, source)
        stripe_count = manifest["stripe_count"]
        rounds = max(1, min(int(rounds), 200))
        mask_sets = []
        for i in range(rounds):
            pair = ROLE_PAIRS[i % len(ROLE_PAIRS)]
            stripe = i % stripe_count
            mask_sets.append([(pair[0], stripe), (pair[1], stripe)])

        out = {"group_id": group_id, "source": source, "rounds": rounds,
               "stripe_count": stripe_count, "block_size": manifest["block_size"],
               "strategies": {}}
        for strategy in ("whole", "stripe"):
            meter = ReadMeter()
            cache: dict = {}  # whole：跨演练驻留；stripe：不用
            drills = []
            for i, mask_pairs in enumerate(mask_sets):
                ws = WorkingSet()
                before = meter.snapshot()
                candidate = (self._group_dir(group_id) / "candidates"
                             / f"compare-{strategy}.tmp")
                candidate.parent.mkdir(parents=True, exist_ok=True)
                report = recover_shell(
                    manifest, scanned.usable, set(mask_pairs), strategy,
                    candidate, meter, ws,
                    whole_cache=cache if strategy == "whole" else None,
                    role_exclusions=scanned.role_exclusions(),
                )
                candidate.unlink(missing_ok=True)
                after = meter.snapshot()
                drills.append({
                    "round": i,
                    "masked": [f"{r}#{s}" for r, s in mask_pairs],
                    "ok": report["ok"],
                    "read_calls": after["read_calls"] - before["read_calls"],
                    "bytes_read": after["bytes_read"] - before["bytes_read"],
                    "peak_working_bytes": report["stats"]["peak_working_bytes"],
                })
            totals = meter.snapshot()
            out["strategies"][strategy] = {
                "drills": drills,
                "total_read_calls": totals["read_calls"],
                "total_bytes_read": totals["bytes_read"],
                "repeated_read_bytes": totals["repeated_read_bytes"],
                "max_peak_working_bytes": max(d["peak_working_bytes"] for d in drills),
                "all_ok": all(d["ok"] for d in drills),
            }
        return out

    # ---------------- 启动恢复 ----------------
    def recover_on_startup(self) -> list[dict]:
        """进程重开：在跑的恢复标记 interrupted 并清理半成品候选。

        恢复进度绑定组身份+清单哈希+输入指纹；新组与旧作业互不相干，
        不会把上一组的半成品继续拼到新组。
        """
        summaries = []
        rows = self.db.query(
            "SELECT id, group_id FROM shell_recoveries WHERE status='running'")
        for row in rows:
            rid = row["id"]
            self._update_recovery(
                rid, status="interrupted",
                error="进程重启中断了恢复；半成品候选已清理，可重新发起")
            summaries.append({"recovery_id": rid, "result": "interrupted"})
        # 清理所有候选半成品（.partial 只在恢复进行中存在）
        if self.shells_dir.exists():
            for partial in self.shells_dir.glob("*/candidates/*.partial"):
                partial.unlink(missing_ok=True)
            for tmp in self.shells_dir.glob("*/candidates/compare-*.tmp*"):
                tmp.unlink(missing_ok=True)
        return summaries
