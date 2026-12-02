"""应用级分卷外壳（自定义格式 ZSH1）。

明确声明：这不是标准多卷 ZIP，也不冒称之。它是在普通 ZIP 之外的一层应用外壳：
把源字节按固定块长切开，每 3 个连续数据块构成一个条带 (D0,D1,D2)，末条带补零；
另生成两个校验块 P = D0⊕D1⊕D2、Q = D0⊕2·D1⊕4·D2（GF(2^8)，模 0x11D）。
五种角色各存一个卷文件；清单记录源长度、块长、条带数、组身份、每块 SHA-256
以及源文件的完整 SHA-256。恢复后按源长度去掉补零。

恢复语义：
- 输入缺失、卷被截断、块 SHA-256 校验失败、重复角色冲突，一律视为擦除
  （绝不把损坏块当零使用）；来自另一组的同名卷按组身份排除，绝不混入。
- 每条带至少 3 个完整块才进入线性恢复，少于 3 个标“资料不足”。
- 输出写入独立候选文件，逐块核验后再核源 SHA-256，全部一致才称字节恢复成功。

两种恢复策略（都带统计）：
- whole：整卷载入后保留字节供反复校验/恢复。跨卷交替读取最少、重复缺块演练
  可复用驻留数据，但驻留内存随整个包增长。
- stripe：逐条带读取校验与重建。工作集只有少量块与矩阵，但分块读取多，
  重做演练时通常再次读卷。
统计口径：文件读调用次数、读取字节、重复读取字节（同一文件区间被读第二次起）
与峰值工作字节（策略显式登记的驻留+缓冲），不只是矩阵运算次数。
"""
from __future__ import annotations

import hashlib
import json
import os
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import gf256

MAGIC = b"ZSH1"
VERSION = 1
ROLES = ("d0", "d1", "d2", "p", "q")
DATA_ROLES = ("d0", "d1", "d2")
ROLE_INDEX = {r: i for i, r in enumerate(ROLES)}
# 每个角色都表示成 (D0,D1,D2) 的线性组合系数
ROLE_COEFFS = {
    "d0": (1, 0, 0),
    "d1": (0, 1, 0),
    "d2": (0, 0, 1),
    "p": (1, 1, 1),
    "q": (1, 2, 4),
}
# 卷头：magic, version, role, group_id(16B ascii), block_size, stripe_count,
#       source_length, manifest_sha256（卷与清单的绑定）
HEADER_STRUCT = struct.Struct("<4sBB16sIIQ32s")
HEADER_SIZE = HEADER_STRUCT.size
FORMAT_ID = "zshell/1"
MAX_STRIPES = 200_000
MAX_SOURCE_BYTES = 512 * 1024 * 1024
GROUP_ID_LEN = 16

STRATEGIES = ("whole", "stripe")


class ShellError(RuntimeError):
    """分卷外壳流程性错误（对用户可读）。"""


class ManifestError(ShellError):
    """清单结构或绑定非法（错误清单）。"""


class RecoveryCancelled(ShellError):
    """恢复被用户取消；输入卷不受影响。"""


# ---------------------------------------------------------------- 清单
def canonical_manifest_bytes(manifest: dict) -> bytes:
    return json.dumps(manifest, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def manifest_sha256(manifest: dict) -> str:
    return hashlib.sha256(canonical_manifest_bytes(manifest)).hexdigest()


def validate_manifest(obj) -> dict:
    """结构校验；任何字段缺失/非法都抛出带明确原因的 ManifestError。"""
    if not isinstance(obj, dict):
        raise ManifestError("清单不是 JSON 对象")
    problems = []
    if obj.get("format") != FORMAT_ID:
        problems.append(f"format 应为 {FORMAT_ID!r}")
    group_id = obj.get("group_id")
    if not isinstance(group_id, str) or len(group_id) != GROUP_ID_LEN:
        problems.append("组身份 group_id 缺失或长度非法")
    block_size = obj.get("block_size")
    if not isinstance(block_size, int) or block_size <= 0:
        problems.append("块长 block_size 缺失或非正数")
    stripe_count = obj.get("stripe_count")
    if not isinstance(stripe_count, int) or stripe_count <= 0:
        problems.append("条带数 stripe_count 缺失或非正数")
    source_length = obj.get("source_length")
    if not isinstance(source_length, int) or source_length <= 0:
        problems.append("源长度 source_length 缺失或非正数")
    source_sha = obj.get("source_sha256")
    if not isinstance(source_sha, str) or len(source_sha) != 64:
        problems.append("源 SHA-256 缺失或长度非法")
    hashes = obj.get("block_hashes")
    if not isinstance(hashes, dict) or sorted(hashes.keys()) != sorted(ROLES):
        problems.append("每块 SHA-256 表缺失或角色不全")
        hashes = None
    if problems:
        raise ManifestError("错误清单：" + "；".join(problems))
    # 交叉一致性：块哈希表行数 == 条带数；源长度与条带数/块长相容
    for role in ROLES:
        col = hashes[role]
        if (not isinstance(col, list) or len(col) != stripe_count
                or any(not isinstance(h, str) or len(h) != 64 for h in col)):
            raise ManifestError(
                f"错误清单：角色 {role} 的块 SHA-256 列表与条带数 {stripe_count} 不符"
            )
    max_len = stripe_count * 3 * block_size
    if not (max_len - 3 * block_size < source_length <= max_len):
        raise ManifestError(
            f"错误清单：源长度 {source_length} 与条带数 {stripe_count}×3×块长 {block_size} 不相容"
        )
    return obj


# ---------------------------------------------------------------- 卷文件
def volume_name(group_id: str, role: str) -> str:
    return f"{group_id}.{role}.zvol"


def _header_bytes(group_id: str, role: str, block_size: int, stripe_count: int,
                  source_length: int, manifest_hash: bytes) -> bytes:
    return HEADER_STRUCT.pack(
        MAGIC, VERSION, ROLE_INDEX[role], group_id.encode("ascii"),
        block_size, stripe_count, source_length, manifest_hash,
    )


@dataclass
class VolumeHead:
    role: str
    group_id: str
    block_size: int
    stripe_count: int
    source_length: int
    manifest_sha256: str


def parse_header(raw: bytes) -> VolumeHead:
    if len(raw) < HEADER_SIZE:
        raise ShellError(f"卷头被截断（{len(raw)} < {HEADER_SIZE} 字节）")
    magic, version, role_idx, gid_raw, block_size, stripe_count, src_len, mhash = \
        HEADER_STRUCT.unpack(raw[:HEADER_SIZE])
    if magic != MAGIC:
        raise ShellError("不是 ZSH1 分卷外壳卷（magic 不符）")
    if version != VERSION:
        raise ShellError(f"卷版本 {version} 不受支持")
    if role_idx >= len(ROLES):
        raise ShellError(f"卷角色编号 {role_idx} 非法")
    try:
        group_id = gid_raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ShellError("卷头组身份无法解码") from exc
    return VolumeHead(ROLES[role_idx], group_id, block_size, stripe_count,
                      src_len, mhash.hex())


def build_shell(source_path: Path, group_dir: Path, block_size: int,
                group_id: str, source_name: str) -> dict:
    """把源文件切成五卷并写出清单。返回清单 dict。"""
    data = Path(source_path).read_bytes()
    source_length = len(data)
    if source_length == 0:
        raise ShellError("源文件为空，无法切分")
    if source_length > MAX_SOURCE_BYTES:
        raise ShellError(f"源文件 {source_length} 字节超过外壳上限 {MAX_SOURCE_BYTES}")
    if block_size <= 0:
        raise ShellError("块长必须为正数")
    stripe_count = (source_length + 3 * block_size - 1) // (3 * block_size)
    if stripe_count > MAX_STRIPES:
        raise ShellError(
            f"块长 {block_size} 导致条带数 {stripe_count} 超过上限 {MAX_STRIPES}，请增大块长"
        )

    volumes_dir = group_dir / "volumes"
    volumes_dir.mkdir(parents=True, exist_ok=True)
    block_hashes: dict[str, list[str]] = {r: [] for r in ROLES}
    zero_header = b"\0" * HEADER_SIZE
    handles = {}
    try:
        for role in ROLES:
            fh = open(volumes_dir / volume_name(group_id, role), "wb")
            fh.write(zero_header)  # 先占位，清单哈希出来后再回填
            handles[role] = fh
        for s in range(stripe_count):
            chunk = data[s * 3 * block_size:(s + 1) * 3 * block_size]
            d = [chunk[i * block_size:(i + 1) * block_size].ljust(block_size, b"\0")
                 for i in range(3)]  # 末条带补零
            p = gf256.xor_blocks(*d)
            q = gf256.combine([(1, d[0]), (2, d[1]), (4, d[2])])
            for role, block in zip(ROLES, (*d, p, q)):
                handles[role].write(block)
                block_hashes[role].append(hashlib.sha256(block).hexdigest())
    finally:
        for fh in handles.values():
            fh.flush()
            os.fsync(fh.fileno())
            fh.close()

    manifest = {
        "format": FORMAT_ID,
        "notice": "应用级分卷外壳（ZSH1），不是标准多卷 ZIP",
        "group_id": group_id,
        "source_name": source_name,
        "source_length": source_length,
        "block_size": block_size,
        "stripe_count": stripe_count,
        "source_sha256": hashlib.sha256(data).hexdigest(),
        "roles": list(ROLES),
        "block_hashes": block_hashes,
        "created_at": time.time(),
    }
    mhash = bytes.fromhex(manifest_sha256(manifest))
    # 回填五个卷头（含清单绑定哈希）
    for role in ROLES:
        vpath = volumes_dir / volume_name(group_id, role)
        with open(vpath, "r+b") as fh:
            fh.write(_header_bytes(group_id, role, block_size, stripe_count,
                                   source_length, mhash))
            fh.flush()
            os.fsync(fh.fileno())
    (group_dir / "manifest.json").write_bytes(
        json.dumps(manifest, ensure_ascii=False, indent=1).encode("utf-8"))
    return manifest


# ---------------------------------------------------------------- 输入扫描
@dataclass
class InputFile:
    name: str
    path: str
    size: int
    status: str          # ok | foreign | bad-header | manifest-mismatch | duplicate
    role: str | None
    reason: str | None


@dataclass
class InputSet:
    usable: dict         # role -> Path
    files: list          # 全部扫描到的文件及其判定（含被排除原因）
    fingerprint: str     # 输入身份（绑定恢复进度与整卷缓存）

    def role_exclusions(self) -> dict:
        """缺席角色的真实原因：重复角色冲突 / 异组卷 / 清单不绑定 / 卷头损坏。"""
        code_map = {"duplicate": "conflict", "foreign": "excluded",
                    "manifest-mismatch": "excluded", "bad-header": "excluded"}
        out: dict[str, tuple[str, str]] = {}
        for f in self.files:
            if f.status == "ok" or f.role is None or f.role in self.usable:
                continue
            code = code_map.get(f.status, "excluded")
            # 重复角色冲突优先于其他排除原因展示
            if f.role not in out or code == "conflict":
                out[f.role] = (code, f.reason)
        return out


def scan_inputs(directory: Path, manifest: dict) -> InputSet:
    """扫描目录里的 *.zvol，按清单与卷头分类。

    - 组身份不符（另一组的卷，即使文件名相同）→ foreign，排除不混入；
    - 卷头损坏 → bad-header；
    - 卷头参数/清单绑定哈希与当前清单不一致 → manifest-mismatch（错误清单防线）；
    - 同组同角色出现多份 → duplicate，整角色按擦除处理（不信任任何一份）。
    """
    files: list[InputFile] = []
    by_role: dict[str, list[InputFile]] = {r: [] for r in ROLES}
    mhash = manifest_sha256(manifest)
    for path in sorted(directory.glob("*.zvol")):
        size = path.stat().st_size
        info = InputFile(path.name, str(path), size, "ok", None, None)
        try:
            with open(path, "rb") as fh:
                head = parse_header(fh.read(HEADER_SIZE))
        except ShellError as exc:
            info.status, info.reason = "bad-header", str(exc)
            files.append(info)
            continue
        info.role = head.role
        if head.group_id != manifest["group_id"]:
            info.status = "foreign"
            info.reason = (f"卷头组身份 {head.group_id} 与本组 {manifest['group_id']} 不符，"
                           "来自另一组的卷不混入")
        elif (head.block_size != manifest["block_size"]
              or head.stripe_count != manifest["stripe_count"]
              or head.source_length != manifest["source_length"]):
            info.status = "manifest-mismatch"
            info.reason = "卷头参数与清单不一致，疑为另一份清单的卷"
        elif head.manifest_sha256 != mhash:
            info.status = "manifest-mismatch"
            info.reason = "卷头绑定的清单哈希与当前清单不符（清单可能被替换）"
        if info.status == "ok":
            by_role[head.role].append(info)
        files.append(info)

    usable: dict[str, Path] = {}
    for role in ROLES:
        cands = by_role[role]
        if not cands:
            continue
        if len(cands) > 1:
            names = "、".join(c.name for c in cands)
            for c in cands:
                c.status = "duplicate"
                c.reason = f"角色 {role} 出现重复卷（{names}），无法确定可信副本，按擦除处理"
        else:
            usable[role] = Path(cands[0].path)

    fp_material = [
        {"name": c.name, "role": c.role, "size": c.size, "status": c.status,
         "mtime_ns": os.stat(c.path).st_mtime_ns}
        for c in files if c.status in ("ok", "duplicate")
    ]
    fingerprint = hashlib.sha256(
        json.dumps(fp_material, sort_keys=True).encode()).hexdigest()
    return InputSet(usable=usable, files=files, fingerprint=fingerprint)


# ---------------------------------------------------------------- 统计
class ReadMeter:
    """文件读调用与重复读取量统计（跨多次演练持续累计）。"""

    def __init__(self) -> None:
        self.read_calls = 0
        self.bytes_read = 0
        self._ranges: dict[str, list[tuple[int, int]]] = {}

    def record(self, path, start: int, length: int) -> None:
        self.read_calls += 1
        self.bytes_read += length
        if length:
            self._ranges.setdefault(str(path), []).append((start, start + length))

    @property
    def unique_bytes(self) -> int:
        total = 0
        for ranges in self._ranges.values():
            cur_s = cur_e = None
            for s, e in sorted(ranges):
                if cur_e is None:
                    cur_s, cur_e = s, e
                elif s <= cur_e:
                    cur_e = max(cur_e, e)
                else:
                    total += cur_e - cur_s
                    cur_s, cur_e = s, e
            if cur_e is not None:
                total += cur_e - cur_s
        return total

    @property
    def repeated_bytes(self) -> int:
        """同一文件区间被读第二次起的字节量。"""
        return self.bytes_read - self.unique_bytes

    def snapshot(self) -> dict:
        return {"read_calls": self.read_calls, "bytes_read": self.bytes_read,
                "repeated_read_bytes": self.repeated_bytes}


class WorkingSet:
    """峰值工作字节登记：策略显式登记驻留与缓冲，峰值随包增长还是常数一目了然。"""

    def __init__(self) -> None:
        self.current = 0
        self.peak = 0

    def alloc(self, n: int) -> None:
        self.current += n
        self.peak = max(self.peak, self.current)

    def free(self, n: int) -> None:
        self.current = max(0, self.current - n)


def _metered_read_full(meter: ReadMeter, path: Path) -> bytes:
    with open(path, "rb") as fh:
        data = fh.read()
    meter.record(path, 0, len(data))
    return data


def _metered_pread(meter: ReadMeter, fh, path: Path, offset: int, length: int) -> bytes:
    fh.seek(offset)
    data = fh.read(length)
    meter.record(path, offset, len(data))
    return data


# ---------------------------------------------------------------- 恢复
@dataclass
class StripeOutcome:
    index: int
    roles: dict = field(default_factory=dict)     # role -> 状态码
    reasons: dict = field(default_factory=dict)   # role -> 人类可读原因
    used_roles: list = field(default_factory=list)
    equations: list = field(default_factory=list)
    recovered: list = field(default_factory=list)
    ok: bool = False
    reason: str | None = None


def _fmt_equation(target: str, used: list[str], coeffs: tuple[int, int, int]) -> str:
    terms = []
    for role, c in zip(used, coeffs):
        if c == 0:
            continue
        terms.append(role if c == 1 else f"0x{c:02x}·{role}")
    return f"{target} = " + " ⊕ ".join(terms)


def recover_shell(
    manifest: dict,
    volumes: dict,                 # role -> Path（已经过 scan_inputs 过滤）
    masks: set,                    # {(role, stripe_index)} 演练遮蔽，不修改输入卷
    strategy: str,
    candidate_path: Path,
    meter: ReadMeter,
    workset: WorkingSet,
    whole_cache: dict | None = None,   # whole 策略的跨演练驻留缓存（由调用方持有）
    role_exclusions: dict | None = None,  # role -> (状态码, 原因)，缺席角色的真实原因
    cancel_check=None,
    progress_cb=None,
    step_delay: float = 0.0,
) -> dict:
    """执行一次恢复演练，返回完整报告（不抛业务异常，失败体现在报告里）。

    whole：整卷载入并驻留（whole_cache 命中时零读取）；stripe：逐条带按需读块。
    """
    if strategy not in STRATEGIES:
        raise ShellError(f"未知恢复策略 {strategy}")
    block_size = manifest["block_size"]
    stripe_count = manifest["stripe_count"]
    source_length = manifest["source_length"]
    block_hashes = manifest["block_hashes"]

    # ---- 准备输入字节来源 ----
    resident: dict[str, bytes] = {}
    handles: dict[str, object] = {}
    resident_bytes = 0
    if strategy == "whole":
        assert whole_cache is not None, "whole 策略需要调用方提供缓存字典"
        if "volumes" not in whole_cache:
            loaded = {}
            for role, path in volumes.items():
                loaded[role] = _metered_read_full(meter, path)
            whole_cache["volumes"] = loaded
        resident = whole_cache["volumes"]
        resident_bytes = sum(len(b) for b in resident.values())
        # 驻留字节计入本次演练的工作集（缓存命中时同样登记——内存代价真实存在）
        workset.alloc(resident_bytes)
    else:
        for role, path in volumes.items():
            fh = open(path, "rb")
            _metered_pread(meter, fh, path, 0, HEADER_SIZE)  # 读卷头（逐卷一次）
            handles[role] = fh

    outcomes: list[StripeOutcome] = []
    failure_reasons: list[str] = []
    cancelled = False
    candidate_ok = True
    whole_hasher = hashlib.sha256()
    hashed_prefix = 0  # 已纳入整体哈希的源字节数（按源长度去补零）

    tmp_path = candidate_path.with_name(candidate_path.name + ".partial")
    out = open(tmp_path, "wb")
    try:
        for s in range(stripe_count):
            if cancel_check is not None and cancel_check():
                cancelled = True
                break
            if step_delay:
                time.sleep(step_delay)
            oc = StripeOutcome(index=s)
            outcomes.append(oc)
            avail: dict[str, bytes] = {}
            for role in ROLES:
                if (role, s) in masks:
                    oc.roles[role] = "masked"
                    oc.reasons[role] = "演练遮蔽（输入卷未改动）"
                    continue
                if role not in volumes:
                    code, why = (role_exclusions or {}).get(
                        role, ("missing", "输入卷缺失"))
                    oc.roles[role] = code
                    oc.reasons[role] = why
                    continue
                if strategy == "whole":
                    data = resident[role]
                    start = HEADER_SIZE + s * block_size
                    block = data[start:start + block_size]
                else:
                    path = volumes[role]
                    block = _metered_pread(meter, handles[role], path,
                                           HEADER_SIZE + s * block_size, block_size)
                    workset.alloc(len(block))
                if len(block) < block_size:
                    oc.roles[role] = "truncated"
                    oc.reasons[role] = (f"卷尾被截断：第 {s} 条带期望 {block_size} 字节，"
                                        f"实得 {len(block)}")
                    if strategy == "stripe":
                        workset.free(len(block))
                    continue
                digest = hashlib.sha256(block).hexdigest()
                if digest != block_hashes[role][s]:
                    oc.roles[role] = "corrupt"
                    oc.reasons[role] = "块 SHA-256 校验失败，按擦除处理（不当零使用）"
                    if strategy == "stripe":
                        workset.free(len(block))
                    continue
                oc.roles[role] = "ok"
                avail[role] = block

            if len(avail) >= 3:
                # 确定性选 3 块（偏好数据块）：任取三者在本外壳设计下都可解
                used = sorted(avail.keys(), key=lambda r: ROLE_INDEX[r])[:3]
                oc.used_roles = used
                got = dict(avail)
                stripe_failed = False
                for t in DATA_ROLES:
                    if t in got:
                        continue
                    coeffs = gf256.solve3([ROLE_COEFFS[r] for r in used],
                                          ROLE_INDEX[t])
                    if coeffs is None:
                        stripe_failed = True
                        oc.reason = "线性方程组奇异（不应发生）"
                        break
                    block = gf256.combine(
                        [(c, got[r]) for c, r in zip(coeffs, used)])
                    if strategy == "stripe":
                        workset.alloc(block_size)
                    if hashlib.sha256(block).hexdigest() != block_hashes[t][s]:
                        stripe_failed = True
                        oc.reason = f"恢复出的 {t} 与清单块校验不符"
                        if strategy == "stripe":
                            workset.free(block_size)
                        break
                    got[t] = block
                    oc.recovered.append(t)
                    oc.equations.append(_fmt_equation(t, used, coeffs))
                if stripe_failed:
                    oc.ok = False
                    candidate_ok = False
                    failure_reasons.append(f"条带 {s}：{oc.reason}")
                else:
                    oc.ok = True
                    if candidate_ok:
                        for t in DATA_ROLES:
                            out.write(got[t])
                            take = min(block_size, source_length - hashed_prefix)
                            if take > 0:
                                whole_hasher.update(got[t][:take])
                                hashed_prefix += take
            else:
                oc.ok = False
                oc.reason = f"资料不足：仅 {len(avail)}/5 块完整（需要 ≥3）"
                candidate_ok = False
                failure_reasons.append(f"条带 {s}：{oc.reason}")
            if strategy == "stripe":
                for b in avail.values():
                    workset.free(len(b))
                for t in oc.recovered:
                    workset.free(block_size)
            if progress_cb is not None:
                progress_cb(s + 1, stripe_count)
    finally:
        out.close()
        for fh in handles.values():
            fh.close()
        if strategy == "whole":
            workset.free(resident_bytes)

    report = {
        "ok": False, "cancelled": False, "strategy": strategy,
        "stripes": [
            {"index": oc.index, "roles": oc.roles, "reasons": oc.reasons,
             "used_roles": oc.used_roles, "equations": oc.equations,
             "recovered": oc.recovered, "ok": oc.ok, "reason": oc.reason}
            for oc in outcomes
        ],
        "blocks_ok": sum(1 for oc in outcomes for r in DATA_ROLES
                         if oc.roles.get(r) == "ok" or r in oc.recovered),
        "blocks_total": stripe_count * 3,
        "failure_reasons": failure_reasons,
        "stats": {**meter.snapshot(), "peak_working_bytes": workset.peak},
    }

    if cancelled:
        tmp_path.unlink(missing_ok=True)
        report["cancelled"] = True
        report["failure_reasons"] = ["恢复被取消：候选半成品已清理，输入卷保持原样"]
        return report

    if not candidate_ok or hashed_prefix != source_length:
        tmp_path.unlink(missing_ok=True)
        if hashed_prefix != source_length and candidate_ok:
            report["failure_reasons"].append(
                f"恢复字节 {hashed_prefix} 与源长度 {source_length} 不符")
        return report

    # 逐块核验已通过；再核源文件整体 SHA-256（按源长度去补零后的字节）
    with os.fdopen(os.open(tmp_path, os.O_RDWR), "r+b") as fh:
        fh.truncate(source_length)
        fh.flush()
        os.fsync(fh.fileno())
    actual_sha = whole_hasher.hexdigest()
    report["source_sha256"] = actual_sha
    report["source_sha256_ok"] = actual_sha == manifest["source_sha256"]
    if not report["source_sha256_ok"]:
        tmp_path.unlink(missing_ok=True)
        report["failure_reasons"].append(
            f"源文件整体 SHA-256 不符：期望 {manifest['source_sha256'][:16]}… "
            f"实得 {actual_sha[:16]}…")
        return report

    os.replace(tmp_path, candidate_path)
    report["ok"] = True
    report["candidate"] = {
        "path": str(candidate_path),
        "size": source_length,
        "sha256": actual_sha,
    }
    return report
