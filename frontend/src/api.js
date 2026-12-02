const TOKEN_KEY = "zwb_token";

export function getToken() {
  return localStorage.getItem(TOKEN_KEY);
}
export function setToken(token) {
  localStorage.setItem(TOKEN_KEY, token);
}
export function clearToken() {
  localStorage.removeItem(TOKEN_KEY);
}

export class ApiError extends Error {
  constructor(status, payload) {
    super(payload?.detail || payload?.error || `HTTP ${status}`);
    this.status = status;
    this.payload = payload;
  }
}

async function request(method, path, body) {
  const headers = {};
  const token = getToken();
  if (token) headers.Authorization = `Bearer ${token}`;
  if (body !== undefined && !(body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
  }
  const resp = await fetch(path, {
    method,
    headers,
    body:
      body === undefined
        ? undefined
        : body instanceof FormData
          ? body
          : JSON.stringify(body),
  });
  if (resp.status === 401) {
    clearToken();
  }
  const text = await resp.text();
  const data = text ? JSON.parse(text) : {};
  if (!resp.ok) throw new ApiError(resp.status, data);
  return data;
}

export const api = {
  login: (username, password) => request("POST", "/api/auth/login", { username, password }),
  health: () => request("GET", "/api/health"),

  sampleArchive: (kind) => request("POST", `/api/samples/archive?kind=${kind}`),
  sampleBad: (kind) => request("POST", `/api/samples/bad-archive?kind=${kind}`),
  sampleTarget: (target_id) => request("POST", "/api/samples/target", { target_id }),
  registerSample: (kind) => request("POST", `/api/archives/register-sample?kind=${kind}`),
  registerBad: (kind) => request("POST", `/api/archives/register-bad?kind=${kind}`),
  upload: (file) => {
    const fd = new FormData();
    fd.append("file", file);
    return request("POST", "/api/archives/upload", fd);
  },
  archives: () => request("GET", "/api/archives"),
  archive: (id) => request("GET", `/api/archives/${id}`),

  targets: () => request("GET", "/api/targets"),
  createTarget: (target_id) => request("POST", "/api/targets", { target_id }),
  targetTree: (id) => request("GET", `/api/targets/${id}/tree`),

  createJob: (archive_id, target_id) =>
    request("POST", "/api/jobs", { archive_id, target_id }),
  jobs: () => request("GET", "/api/jobs"),
  job: (id) => request("GET", `/api/jobs/${id}`),
  plan: (id, payload) => request("POST", `/api/jobs/${id}/plan`, payload),
  stage: (id) => request("POST", `/api/jobs/${id}/stage`),
  commit: (id) => request("POST", `/api/jobs/${id}/commit`),
  cancel: (id) => request("POST", `/api/jobs/${id}/cancel`),
  failInject: (id, payload) => request("POST", `/api/jobs/${id}/fail-inject`, payload),
  recover: (id) => request("POST", `/api/jobs/${id}/recover`),
  verify: (id) => request("GET", `/api/jobs/${id}/verify`),

  // ---- 分卷外壳（应用级，非标准多卷 ZIP） ----
  shellCreate: (archive_id, block_size) =>
    request("POST", "/api/shells", { archive_id, block_size }),
  shells: () => request("GET", "/api/shells"),
  shell: (gid) => request("GET", `/api/shells/${gid}`),
  shellRecover: (gid, payload) =>
    request("POST", `/api/shells/${gid}/recoveries`, payload),
  shellRecovery: (gid, rid) =>
    request("GET", `/api/shells/${gid}/recoveries/${rid}`),
  shellCancelRecovery: (gid, rid) =>
    request("POST", `/api/shells/${gid}/recoveries/${rid}/cancel`),
  shellRegister: (gid, rid) =>
    request("POST", `/api/shells/${gid}/recoveries/${rid}/register`),
  shellCompare: (gid, payload) =>
    request("POST", `/api/shells/${gid}/compare`, payload),
  shellDrillReset: (gid) => request("POST", `/api/shells/${gid}/drill/reset`),
  shellDrill: (gid) => request("GET", `/api/shells/${gid}/drill`),
  shellAnomaly: (gid, spec) =>
    request("POST", `/api/shells/${gid}/drill/anomaly`, { spec }),
};

export const TRANSIENT_PHASES = new Set([
  "planning", "staging", "applying", "verifying",
]);

export const PHASE_LABELS = {
  draft: "草稿", planning: "规划中", staging: "暂存中", staged: "暂存完成",
  applying: "提交应用中", verifying: "目标核验中", committed: "已提交",
  failed: "失败", cancelled: "已取消", rolled_back: "已回滚",
  needs_manual_recovery: "待人工恢复",
};
