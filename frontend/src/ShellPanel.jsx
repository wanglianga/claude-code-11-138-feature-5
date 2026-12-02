import React, { useCallback, useEffect, useMemo, useState } from "react";
import { api } from "./api.js";

const ROLES = ["d0", "d1", "d2", "p", "q"];
const ROLE_KIND = { d0: "数据", d1: "数据", d2: "数据", p: "校验P", q: "校验Q" };
const STATUS_META = {
  ok: ["完整", "green"],
  masked: ["遮蔽", "gray"],
  missing: ["缺失", "amber"],
  corrupt: ["校验失败", "red"],
  truncated: ["截断", "red"],
  conflict: ["重复冲突", "amber"],
  excluded: ["已排除", "amber"],
};
const REC_STATUS = {
  running: ["进行中", "blue"], done: ["字节恢复成功", "green"],
  failed: ["失败", "red"], cancelled: ["已取消", "amber"],
  interrupted: ["已中断", "amber"],
};
const BLOCK_SIZES = [128, 1024, 4096, 65536, 262144, 1048576];
const PAGE = 25;

function fmtBytes(n) {
  if (n === undefined || n === null) return "—";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KiB`;
  return `${(n / 1024 / 1024).toFixed(2)} MiB`;
}

function RoleChip({ role, status, title }) {
  const [label, color] = STATUS_META[status] || [status, "gray"];
  return (
    <span className={`badge ${color}`} title={title || ""}>
      {role}<span className="muted">·{ROLE_KIND[role]}</span> {label}
    </span>
  );
}

export default function ShellPanel({ showNotice }) {
  const [archives, setArchives] = useState([]);
  const [groups, setGroups] = useState([]);
  const [groupId, setGroupId] = useState("");
  const [detail, setDetail] = useState(null);
  const [archiveId, setArchiveId] = useState("");
  const [blockSize, setBlockSize] = useState(1024);
  const [masks, setMasks] = useState([]);
  const [maskRole, setMaskRole] = useState("d0");
  const [maskStripe, setMaskStripe] = useState("");
  const [presetStripe, setPresetStripe] = useState(0);
  const [strategy, setStrategy] = useState("whole");
  const [source, setSource] = useState("original");
  const [stepDelay, setStepDelay] = useState(0);
  const [recovery, setRecovery] = useState(null);
  const [compare, setCompare] = useState(null);
  const [rounds, setRounds] = useState(10);
  const [stripePage, setStripePage] = useState(0);
  const [anomaly, setAnomaly] = useState({ type: "truncate", role: "d1", stripe: 0, from_group: "" });
  const usableArchives = useMemo(() => archives.filter((a) => !a.rejected), [archives]);

  const loadGroups = useCallback(async () => {
    const [g, a] = await Promise.all([api.shells(), api.archives()]);
    setGroups(g);
    setArchives(a);
  }, []);

  const loadDetail = useCallback(async (gid) => {
    if (!gid) return setDetail(null);
    setDetail(await api.shell(gid));
  }, []);

  useEffect(() => { loadGroups().catch((e) => showNotice("error", e.message)); },
            [loadGroups, showNotice]);
  useEffect(() => { loadDetail(groupId).catch(() => {}); }, [groupId, loadDetail]);
  // 切换组时清掉上一组的报告/对比，恢复进度按组隔离
  useEffect(() => { setRecovery(null); setCompare(null); setMasks([]); setStripePage(0); },
            [groupId]);

  // 恢复作业轮询
  useEffect(() => {
    if (!recovery || recovery.status !== "running") return undefined;
    let timer = null;
    const tick = async () => {
      try {
        const r = await api.shellRecovery(recovery.group_id, recovery.id);
        setRecovery(r);
        if (r.status === "running") timer = setTimeout(tick, 500);
        else loadDetail(recovery.group_id);
      } catch (e) { showNotice("error", e.message); }
    };
    timer = setTimeout(tick, 500);
    return () => clearTimeout(timer);
  }, [recovery, showNotice, loadDetail]);

  async function createGroup() {
    if (!archiveId) return showNotice("error", "请先选择要切分的归档");
    try {
      const g = await api.shellCreate(archiveId, Number(blockSize));
      await loadGroups();
      setGroupId(g.group_id);
      showNotice("success", `组 ${g.group_id} 已建卷：${g.stripe_count} 条带 × 5 卷`);
    } catch (e) { showNotice("error", e.message); }
  }

  function addMask() {
    const stripes = maskStripe === "" ? null : [Number(maskStripe)];
    if (stripes && (Number.isNaN(stripes[0]) || stripes[0] < 0)) {
      return showNotice("error", "条带号非法");
    }
    setMasks((prev) => [...prev, { role: maskRole, stripes }]);
  }

  function applyPreset(kind) {
    const s = Math.max(0, Number(presetStripe) || 0);
    const s2 = s + 1;
    const at = (role, i) => ({ role, stripes: [i] });
    const presets = {
      "two-data": [at("d0", s), at("d1", s)],
      "data-parity": [at("d0", s), at("p", s)],
      "two-parity": [at("p", s), at("q", s)],
      "staggered": [at("d0", s), at("p", s), at("d2", s2), at("q", s2)],
      "insufficient": [at("d0", s), at("d1", s), at("p", s)],
    };
    setMasks(presets[kind]);
    showNotice("info", `已布置遮蔽预设（不修改输入卷）：${presets[kind].map((m) => `${m.role}#${m.stripes[0]}`).join("、")}`);
  }

  async function runRecovery() {
    try {
      const r = await api.shellRecover(groupId, {
        strategy, source, masks, step_delay_ms: Number(stepDelay) || 0,
      });
      setRecovery(r);
      setStripePage(0);
      showNotice("info", "恢复已启动：逐条带校验并按需线性重建");
    } catch (e) { showNotice("error", e.message); }
  }

  async function cancelRecovery() {
    try {
      setRecovery(await api.shellCancelRecovery(groupId, recovery.id));
      showNotice("warn", "已登记取消：候选半成品将清理，输入卷保持原样");
    } catch (e) { showNotice("error", e.message); }
  }

  async function registerCandidate() {
    try {
      const view = await api.shellRegister(groupId, recovery.id);
      showNotice("success", `候选已登记为归档 ${view.archive_id}，可回「解压工作台」继续`);
      loadGroups();
    } catch (e) { showNotice("error", e.message); }
  }

  async function runCompare() {
    try {
      setCompare(await api.shellCompare(groupId, { source, rounds: Number(rounds) || 10 }));
    } catch (e) { showNotice("error", e.message); }
  }

  async function drillReset() {
    try {
      await api.shellDrillReset(groupId);
      await loadDetail(groupId);
      showNotice("success", "演练接收区已重置为五卷+清单的干净副本");
    } catch (e) { showNotice("error", e.message); }
  }

  async function injectAnomaly() {
    const spec = { type: anomaly.type };
    if (["truncate", "corrupt", "duplicate", "foreign", "drop"].includes(anomaly.type)) spec.role = anomaly.role;
    if (anomaly.type === "corrupt") spec.stripe = Number(anomaly.stripe) || 0;
    if (anomaly.type === "foreign") spec.from_group = anomaly.from_group;
    if (anomaly.type === "manifest") spec.mode = anomaly.mode || "tamper";
    try {
      const r = await api.shellAnomaly(groupId, spec);
      await loadDetail(groupId);
      showNotice("warn", r.message || "异常已注入演练接收区");
    } catch (e) { showNotice("error", e.message); }
  }

  const report = recovery?.report_json;
  const stripes = report?.stripes || [];
  const pageCount = Math.max(1, Math.ceil(stripes.length / PAGE));
  const pageStripes = stripes.slice(stripePage * PAGE, (stripePage + 1) * PAGE);

  return (
    <div>
      <section className="card">
        <h2><span className="step-no">1</span>分卷外壳组（应用级 ZSH1，不是标准多卷 ZIP）</h2>
        <p className="muted small-text">
          源 ZIP 字节按固定块长切成数据块，每 3 块构成一个条带（末条带补零），
          另算 P=D0⊕D1⊕D2、Q=D0⊕2·D1⊕4·D2（GF(2⁸)，模 0x11D）；五种角色各成一卷，
          清单记录源长度/块长/条带数/组身份/每块 SHA-256/源 SHA-256。
        </p>
        <div className="row">
          <select value={archiveId} onChange={(e) => setArchiveId(e.target.value)}>
            <option value="">— 选择归档库中的 ZIP —</option>
            {usableArchives.map((a) => (
              <option key={a.archive_id} value={a.archive_id}>
                {a.filename} ({a.archive_id})
              </option>
            ))}
          </select>
          <label className="small-text muted">块长
            <select value={blockSize} onChange={(e) => setBlockSize(e.target.value)} style={{ marginLeft: 6 }}>
              {BLOCK_SIZES.map((b) => <option key={b} value={b}>{fmtBytes(b)}</option>)}
            </select>
          </label>
          <button className="primary small" disabled={!archiveId} onClick={createGroup}>切分为五卷+清单</button>
        </div>
        {groups.length > 0 && (
          <div className="scroll-box" style={{ marginTop: 10, maxHeight: 180 }}>
            <table>
              <thead><tr><th>组身份</th><th>源</th><th className="right">源长度</th>
                <th className="right">块长</th><th className="right">条带数</th><th></th></tr></thead>
              <tbody>
                {groups.map((g) => (
                  <tr key={g.group_id}>
                    <td className="mono small-text">{g.group_id}</td>
                    <td className="small-text">{g.broken ? "（清单损坏）" : g.source_name}</td>
                    <td className="right mono small-text">{g.broken ? "—" : g.source_length.toLocaleString()}</td>
                    <td className="right mono small-text">{g.broken ? "—" : fmtBytes(g.block_size)}</td>
                    <td className="right mono small-text">{g.broken ? "—" : g.stripe_count}</td>
                    <td className="right">
                      <button className="small" onClick={() => setGroupId(g.group_id)}>
                        {groupId === g.group_id ? "已选中" : "选择"}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {detail && !detail.broken && (
        <section className="card">
          <h2><span className="step-no">2</span>组 {detail.group_id}：清单与卷</h2>
          <dl className="kv">
            <dt>源文件</dt><dd className="mono small-text">{detail.source_name}（{detail.source_length.toLocaleString()} 字节）</dd>
            <dt>源 SHA-256</dt><dd className="mono small-text">{detail.source_sha256}</dd>
            <dt>清单 SHA-256</dt><dd className="mono small-text">{detail.manifest_sha256}</dd>
            <dt>几何参数</dt><dd className="small-text">块长 {fmtBytes(detail.block_size)} · {detail.stripe_count} 条带 · 每卷 {detail.stripe_count} 块</dd>
          </dl>
          <h3 className="small-text" style={{ margin: "12px 0 6px" }}>原始卷（创建后不再修改）</h3>
          <table>
            <thead><tr><th>卷文件</th><th>角色</th><th className="right">大小</th><th>状态</th></tr></thead>
            <tbody>
              {detail.volumes.map((v) => (
                <tr key={v.name}>
                  <td className="mono small-text">{v.name}</td>
                  <td>{v.role || "—"}</td>
                  <td className="right mono small-text">{v.size.toLocaleString()}</td>
                  <td>{v.status === "ok" ? <span className="badge green">完整</span>
                    : <span className="badge red" title={v.reason}>{v.status}</span>}</td>
                </tr>
              ))}
            </tbody>
          </table>

          <h3 className="small-text" style={{ margin: "14px 0 6px" }}>演练接收区（异常只注入副本，原始卷不受影响）</h3>
          <div className="row">
            <button className="small" onClick={drillReset}>重置演练区</button>
            <select value={anomaly.type}
                    onChange={(e) => setAnomaly({ ...anomaly, type: e.target.value })}>
              <option value="truncate">截断最后一块</option>
              <option value="corrupt">损坏某块（SHA 必不符）</option>
              <option value="duplicate">重复角色卷</option>
              <option value="foreign">异组同名卷</option>
              <option value="manifest">错误清单</option>
              <option value="drop">移除一卷（输入缺失）</option>
            </select>
            {!["manifest"].includes(anomaly.type) && (
              <select value={anomaly.role}
                      onChange={(e) => setAnomaly({ ...anomaly, role: e.target.value })}>
                {ROLES.map((r) => <option key={r} value={r}>{r}</option>)}
              </select>
            )}
            {anomaly.type === "corrupt" && (
              <label className="small-text">条带
                <input type="number" min={0} value={anomaly.stripe} style={{ width: 70, marginLeft: 4 }}
                       onChange={(e) => setAnomaly({ ...anomaly, stripe: e.target.value })} />
              </label>
            )}
            {anomaly.type === "foreign" && (
              <select value={anomaly.from_group}
                      onChange={(e) => setAnomaly({ ...anomaly, from_group: e.target.value })}>
                <option value="">— 来源组 —</option>
                {groups.filter((g) => g.group_id !== groupId && !g.broken)
                  .map((g) => <option key={g.group_id} value={g.group_id}>{g.group_id}</option>)}
              </select>
            )}
            {anomaly.type === "manifest" && (
              <select value={anomaly.mode || "tamper"}
                      onChange={(e) => setAnomaly({ ...anomaly, mode: e.target.value })}>
                <option value="tamper">篡改源 SHA-256</option>
                <option value="structure">破坏结构（缺字段）</option>
              </select>
            )}
            <button className="small danger" onClick={injectAnomaly}
                    disabled={anomaly.type === "foreign" && !anomaly.from_group}>
              注入异常
            </button>
          </div>
          {detail.drill?.exists ? (
            <div className="scroll-box" style={{ marginTop: 8, maxHeight: 180 }}>
              <table>
                <thead><tr><th>演练区文件</th><th>角色</th><th className="right">大小</th><th>判定</th></tr></thead>
                <tbody>
                  {detail.drill.files.map((f) => (
                    <tr key={f.name}>
                      <td className="mono small-text">{f.name}</td>
                      <td>{f.role || "—"}</td>
                      <td className="right mono small-text">{f.size.toLocaleString()}</td>
                      <td className="small-text">
                        {f.status === "ok" ? <span className="badge green">可用</span>
                          : <span className="badge amber" title={f.reason}>{f.status}</span>}
                        {f.reason && <div className="muted small-text">{f.reason}</div>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {detail.drill.manifest_ok === false && (
                <div className="banner error" style={{ margin: 8 }}>{detail.drill.manifest_error}</div>
              )}
            </div>
          ) : <p className="muted small-text">演练区不存在；点「重置演练区」创建副本后再注入异常。</p>}
        </section>
      )}

      {detail && !detail.broken && (
        <section className="card">
          <h2><span className="step-no">3</span>遮蔽演练（模拟临时不可用，不修改输入卷）</h2>
          <div className="row" style={{ marginBottom: 8 }}>
            <span className="muted small-text">预设：</span>
            <label className="small-text">起始条带
              <input type="number" min={0} value={presetStripe} style={{ width: 70, margin: "0 6px" }}
                     onChange={(e) => setPresetStripe(e.target.value)} />
            </label>
            <button className="small" onClick={() => applyPreset("two-data")}>两个数据块缺失</button>
            <button className="small" onClick={() => applyPreset("data-parity")}>数据块+校验块缺失</button>
            <button className="small" onClick={() => applyPreset("two-parity")}>两个校验块缺失</button>
            <button className="small" onClick={() => applyPreset("staggered")}>不同条带错位损坏</button>
            <button className="small danger" onClick={() => applyPreset("insufficient")}>三块不足</button>
          </div>
          <div className="row" style={{ marginBottom: 8 }}>
            <span className="muted small-text">自定义：</span>
            <select value={maskRole} onChange={(e) => setMaskRole(e.target.value)}>
              {ROLES.map((r) => <option key={r} value={r}>{r}（{ROLE_KIND[r]}）</option>)}
            </select>
            <input placeholder="条带号（空=全部）" value={maskStripe} style={{ width: 130 }}
                   onChange={(e) => setMaskStripe(e.target.value)} />
            <button className="small" onClick={addMask}>加入遮蔽</button>
            <button className="small" onClick={() => setMasks([])}>清空</button>
          </div>
          <div className="row" style={{ marginBottom: 10 }}>
            {masks.length === 0 && <span className="muted small-text">当前无遮蔽（完整恢复）</span>}
            {masks.map((m, i) => (
              <span key={i} className="badge gray">
                {m.role}{m.stripes ? `#${m.stripes.join(",")}` : "#全部"}
                <a style={{ marginLeft: 6, cursor: "pointer" }}
                   onClick={() => setMasks(masks.filter((_, j) => j !== i))}>✕</a>
              </span>
            ))}
          </div>
          <div className="row">
            <label className="small-text">
              <input type="radio" checked={strategy === "whole"} onChange={() => setStrategy("whole")} />
              整卷载入（驻留复用，内存随包增长）
            </label>
            <label className="small-text">
              <input type="radio" checked={strategy === "stripe"} onChange={() => setStrategy("stripe")} />
              逐条带（工作集仅数块，重演练需重读）
            </label>
            <label className="small-text">
              <input type="radio" checked={source === "original"} onChange={() => setSource("original")} />
              原始卷
            </label>
            <label className="small-text">
              <input type="radio" checked={source === "drill"} onChange={() => setSource("drill")}
                     disabled={!detail.drill?.exists} />
              演练接收区
            </label>
            <label className="small-text muted">每条带延时 ms
              <input type="number" min={0} value={stepDelay} style={{ width: 70, marginLeft: 4 }}
                     onChange={(e) => setStepDelay(e.target.value)} />
            </label>
            <button className="primary" onClick={runRecovery}>开始恢复</button>
          </div>
        </section>
      )}

      {recovery && (
        <section className="card">
          <h2><span className="step-no">4</span>恢复报告（{recovery.id}）</h2>
          <dl className="kv">
            <dt>状态</dt>
            <dd>
              <span className={`badge ${REC_STATUS[recovery.status]?.[1] || "gray"}`}>
                {REC_STATUS[recovery.status]?.[0] || recovery.status}
              </span>
              {recovery.status === "running" && (
                <span className="muted small-text" style={{ marginLeft: 8 }}>
                  条带 {recovery.progress_json?.done ?? 0}/{recovery.progress_json?.total ?? 0}
                </span>
              )}
              {recovery.status === "running" && (
                <button className="small danger" style={{ marginLeft: 10 }} onClick={cancelRecovery}>取消</button>
              )}
            </dd>
            <dt>进度绑定</dt>
            <dd className="mono small-text">
              清单 {recovery.manifest_sha256?.slice(0, 16)}… · 输入指纹 {recovery.input_fingerprint?.slice(0, 16)}…
              <span className="muted">（重开不会把别组半成品拼进本组）</span>
            </dd>
            {recovery.error && <><dt>失败原因</dt><dd style={{ color: "var(--danger)" }}>{recovery.error}</dd></>}
          </dl>

          {report && (
            <>
              {report.ok ? (
                <div className="banner success">
                  字节恢复成功：{report.blocks_ok}/{report.blocks_total} 个数据块逐块核验通过，
                  源 SHA-256 一致；候选 {report.candidate.path.split("/").pop()}
                  （{fmtBytes(report.candidate.size)}）。
                  {report.zip_verdict && (
                    <div>基础 ZIP 读取器判定：{report.zip_verdict.usable ? "✅ " : "❌ "}{report.zip_verdict.detail}</div>
                  )}
                </div>
              ) : (
                <div className="banner error">
                  {(report.failure_reasons || []).slice(0, 6).join("\n")}
                  {(report.failure_reasons || []).length > 6 && `\n…共 ${report.failure_reasons.length} 条`}
                </div>
              )}
              {report.ok && (
                <div className="row" style={{ marginBottom: 10 }}>
                  <button className="small primary" onClick={registerCandidate}>把候选登记为归档（交基础读取器）</button>
                </div>
              )}
              <div className="stat-grid">
                <div className="stat"><div className="stat-num">{report.stats.read_calls}</div><div className="muted small-text">文件读调用</div></div>
                <div className="stat"><div className="stat-num">{fmtBytes(report.stats.bytes_read)}</div><div className="muted small-text">读取字节</div></div>
                <div className="stat"><div className="stat-num">{fmtBytes(report.stats.repeated_read_bytes)}</div><div className="muted small-text">重复读取量</div></div>
                <div className="stat"><div className="stat-num">{fmtBytes(report.stats.peak_working_bytes)}</div><div className="muted small-text">峰值工作字节</div></div>
              </div>
              {report.excluded_inputs?.length > 0 && (
                <div style={{ margin: "10px 0" }}>
                  <h3 className="small-text">被排除的输入（不混入）</h3>
                  <ul className="conflict-list">
                    {report.excluded_inputs.map((x, i) => <li key={i}>{x.name}：{x.reason}</li>)}
                  </ul>
                </div>
              )}
              <div className="row" style={{ margin: "10px 0 6px" }}>
                <h3 className="small-text" style={{ margin: 0 }}>按条带：可用角色 / 实际恢复方程 / 校验结果</h3>
                <span className="spacer" />
                <button className="small" disabled={stripePage === 0} onClick={() => setStripePage(stripePage - 1)}>上一页</button>
                <span className="muted small-text">{stripePage + 1}/{pageCount}</span>
                <button className="small" disabled={stripePage >= pageCount - 1} onClick={() => setStripePage(stripePage + 1)}>下一页</button>
              </div>
              <div className="scroll-box" style={{ maxHeight: 320 }}>
                <table>
                  <thead><tr><th>条带</th><th>五角色状态</th><th>实际恢复方程</th><th>结果</th></tr></thead>
                  <tbody>
                    {pageStripes.map((s) => (
                      <tr key={s.index}>
                        <td className="tag-seq">#{s.index}</td>
                        <td>
                          <div className="pill-group">
                            {ROLES.map((r) => (
                              <RoleChip key={r} role={r} status={s.roles[r] || "missing"}
                                        title={s.reasons[r]} />
                            ))}
                          </div>
                        </td>
                        <td className="mono small-text">
                          {s.equations.length ? s.equations.map((eq, i) => <div key={i}>{eq}</div>) : "—"}
                        </td>
                        <td className="small-text">
                          {s.ok ? <span className="badge green">✓ 逐块核验通过</span>
                            : <span className="badge red" title={s.reason}>✗ {s.reason}</span>}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
        </section>
      )}

      {detail && !detail.broken && (
        <section className="card">
          <h2><span className="step-no">5</span>策略对比（同一包反复遮蔽不同两块）</h2>
          <div className="row">
            <label className="small-text">演练轮数
              <input type="number" min={1} max={200} value={rounds} style={{ width: 70, margin: "0 6px" }}
                     onChange={(e) => setRounds(e.target.value)} />
            </label>
            <button className="small primary" onClick={runCompare}>运行对比</button>
            <span className="muted small-text">
              统计峰值工作字节、文件读调用与重复读取量（不只矩阵运算次数）
            </span>
          </div>
          {compare && (
            <>
              <table style={{ marginTop: 10 }}>
                <thead><tr><th>策略</th><th className="right">总读调用</th><th className="right">总读取字节</th>
                  <th className="right">重复读取量</th><th className="right">峰值工作字节</th><th>全部成功</th></tr></thead>
                <tbody>
                  {["whole", "stripe"].map((k) => {
                    const s = compare.strategies[k];
                    return (
                      <tr key={k}>
                        <td>{k === "whole" ? "整卷载入" : "逐条带"}</td>
                        <td className="right mono">{s.total_read_calls}</td>
                        <td className="right mono">{fmtBytes(s.total_bytes_read)}</td>
                        <td className="right mono">{fmtBytes(s.repeated_read_bytes)}</td>
                        <td className="right mono">{fmtBytes(s.max_peak_working_bytes)}</td>
                        <td>{s.all_ok ? "✅" : "❌"}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
              <p className="muted small-text" style={{ marginTop: 8 }}>
                整卷载入：首轮读入后驻留复用，重复读取量为 0，但峰值工作字节随整个包增长；
                逐条带：峰值只有少量块与矩阵，但每轮重新读卷，读调用与重复读取量随轮数累积。
              </p>
              <div className="scroll-box" style={{ maxHeight: 200, marginTop: 8 }}>
                <table>
                  <thead><tr><th>轮</th><th>遮蔽</th><th className="right">整卷读调用</th><th className="right">整卷峰值</th>
                    <th className="right">逐条带读调用</th><th className="right">逐条带峰值</th></tr></thead>
                  <tbody>
                    {compare.strategies.whole.drills.map((d, i) => {
                      const sd = compare.strategies.stripe.drills[i];
                      return (
                        <tr key={i}>
                          <td className="tag-seq">#{d.round}</td>
                          <td className="mono small-text">{d.masked.join(" ")}</td>
                          <td className="right mono small-text">{d.read_calls}</td>
                          <td className="right mono small-text">{fmtBytes(d.peak_working_bytes)}</td>
                          <td className="right mono small-text">{sd.read_calls}</td>
                          <td className="right mono small-text">{fmtBytes(sd.peak_working_bytes)}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </>
          )}
        </section>
      )}

      {detail && detail.recoveries?.length > 0 && (
        <section className="card">
          <h2><span className="step-no">6</span>恢复历史（绑定本组清单与输入身份）</h2>
          <table>
            <thead><tr><th>作业</th><th>策略</th><th>来源</th><th>状态</th><th>清单/指纹</th><th></th></tr></thead>
            <tbody>
              {[...detail.recoveries].reverse().map((r) => (
                <tr key={r.id}>
                  <td className="mono small-text">{r.id}</td>
                  <td className="small-text">{r.strategy === "whole" ? "整卷" : "逐条带"}</td>
                  <td className="small-text">{r.source === "drill" ? "演练区" : "原始卷"}</td>
                  <td><span className={`badge ${REC_STATUS[r.status]?.[1] || "gray"}`}>{REC_STATUS[r.status]?.[0] || r.status}</span></td>
                  <td className="mono small-text">{r.manifest_sha256.slice(0, 10)}…/{r.input_fingerprint.slice(0, 10)}…</td>
                  <td className="right">
                    <button className="small" onClick={() => { setRecovery(r); setStripePage(0); }}>查看</button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      )}
    </div>
  );
}
