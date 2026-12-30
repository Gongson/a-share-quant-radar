import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const PUBLIC_DIR = path.join(__dirname, "public");
const DATA_DIR = path.join(__dirname, "data");
const LIVE_DATA_PATH = path.join(DATA_DIR, "unified_dashboard.json");
const DEMO_DATA_PATH = path.join(DATA_DIR, "unified_demo.json");
const INDEX_PATH = path.join(PUBLIC_DIR, "index.html");
const PORT = Number(process.env.PORT || 8794);
const HOST = process.env.HOST || "127.0.0.1";
const PLACEHOLDER = "__INITIAL_DATA__";
const CACHE_TTL_MS = 30_000;

// Data source priority:
//   1. DASHBOARD_FILE environment variable (absolute or relative to repo root)
//   2. data/unified_dashboard.json (real unified pipeline output)
//   3. data/unified_demo.json (demo fallback)
// The demo file is still only a synthetic snapshot; quality.is_demo travels
// with the data so the UI and /api/health can never silently present it as real.
const cache = { data: null, at: 0, path: null };

function resolveDataPath() {
  const explicit = process.env.DASHBOARD_FILE;
  const candidates = [];
  if (typeof explicit === "string" && explicit.trim()) {
    candidates.push(path.isAbsolute(explicit) ? explicit : path.resolve(__dirname, explicit));
  }
  candidates.push(LIVE_DATA_PATH, DEMO_DATA_PATH);
  for (const file of candidates) {
    try {
      if (fs.existsSync(file) && fs.statSync(file).isFile()) return file;
    } catch { /* try the next candidate */ }
  }
  return DEMO_DATA_PATH;
}

function dataFileLabel(file) {
  if (!file) return null;
  const rel = path.relative(__dirname, file);
  if (!rel || path.isAbsolute(rel) || rel.startsWith("..")) return file;
  return rel.split(path.sep).join("/");
}

function validateDashboard(data) {
  if (!data || typeof data !== "object") return false;
  if (!data.market || typeof data.market !== "object") return false;
  if (!data.industry || !Array.isArray(data.industry.candidates)) return false;
  if (!data.stock || !Array.isArray(data.stock.candidates)) return false;
  if (!data.parameters || typeof data.parameters !== "object") return false;
  if (!data.quality || typeof data.quality.is_demo !== "boolean") return false;
  return true;
}

function loadDashboard(force = false) {
  const now = Date.now();
  const dataPath = resolveDataPath();
  if (!force && cache.data && cache.path === dataPath && now - cache.at < CACHE_TTL_MS) return cache.data;
  const label = dataFileLabel(dataPath);
  const fail = (message) => {
    console.warn(message);
    cache.data = null;
    cache.at = 0;
    cache.path = null;
    return null;
  };
  if (!fs.existsSync(dataPath)) return fail(`[quant-radar] ${label} is missing`);
  try {
    const data = JSON.parse(fs.readFileSync(dataPath, "utf8"));
    if (!validateDashboard(data)) {
      return fail(`[quant-radar] ${label} failed contract validation`);
    }
    cache.data = data;
    cache.at = now;
    cache.path = dataPath;
    return data;
  } catch (err) {
    return fail(`[quant-radar] ${label} unreadable: ${err.message}`);
  }
}

function modeOf(data) {
  if (!data || !data.quality) return "unknown";
  if (data.quality.is_demo === true) return "demo";
  const declared = data.quality.mode || data.quality.data_mode;
  return typeof declared === "string" && declared ? declared : "live";
}

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".ico": "image/x-icon",
  ".woff2": "font/woff2",
  ".txt": "text/plain; charset=utf-8"
};

function baseHeaders(extra = {}) {
  return {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    ...extra
  };
}

function sendJson(res, status, obj) {
  const body = JSON.stringify(obj);
  res.writeHead(status, baseHeaders({
    "Content-Type": "application/json; charset=utf-8",
    "Cache-Control": "no-store",
    "Content-Length": Buffer.byteLength(body)
  }));
  res.end(body);
}

function sendText(res, status, text, extra = {}) {
  res.writeHead(status, baseHeaders({
    "Content-Type": "text/plain; charset=utf-8",
    "Cache-Control": "no-store",
    "Content-Length": Buffer.byteLength(text),
    ...extra
  }));
  res.end(text);
}

function serveIndex(res) {
  const data = loadDashboard();
  if (!data) {
    return sendText(res, 503,
      "Dashboard data file is missing or invalid (checked DASHBOARD_FILE, data/unified_dashboard.json, data/unified_demo.json).");
  }
  let html;
  let template;
  try {
    html = fs.readFileSync(INDEX_PATH, "utf8");
    template = html;
  } catch (err) {
    return sendText(res, 500, "public/index.html is missing or unreadable.");
  }
  const occurrences = template.split(PLACEHOLDER).length - 1;
  if (occurrences !== 1) {
    console.error(`[quant-radar] public/index.html must contain ${PLACEHOLDER} exactly once; found ${occurrences}`);
    return sendText(res, 500, "index.html placeholder error.");
  }
  // Escape characters that could break out of the JSON <script> island or the
  // inline script context. The payload is parsed with JSON.parse by public/app.js.
  const payload = JSON.stringify(data)
    .replace(/</g, "\\u003c")
    .replace(/>/g, "\\u003e")
    .replace(/&/g, "\\u0026")
    .replace(/\u2028/g, "\\u2028")
    .replace(/\u2029/g, "\\u2029");
  html = html.replace(PLACEHOLDER, () => payload);
  const body = Buffer.from(html, "utf8");
  res.writeHead(200, baseHeaders({
    "Content-Type": "text/html; charset=utf-8",
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Content-Length": body.length
  }));
  res.end(body);
}

function serveStatic(req, res, pathname) {
  let rel;
  try {
    rel = decodeURIComponent(pathname);
  } catch {
    return sendText(res, 400, "Bad request");
  }
  if (rel === "/") rel = "/index.html";
  const filePath = path.resolve(PUBLIC_DIR, `.${rel}`);
  if (filePath !== PUBLIC_DIR && !filePath.startsWith(PUBLIC_DIR + path.sep)) {
    return sendText(res, 403, "Forbidden");
  }
  fs.stat(filePath, (err, stat) => {
    if (err || !stat.isFile()) return sendText(res, 404, "Not found");
    const ext = path.extname(filePath).toLowerCase();
    const headers = baseHeaders({
      "Content-Type": MIME[ext] || "application/octet-stream",
      "Cache-Control": ext === ".html" ? "no-cache" : "public, max-age=60",
      "Content-Length": stat.size
    });
    res.writeHead(200, headers);
    if (req.method === "HEAD") { res.end(); return; }
    fs.createReadStream(filePath).on("error", () => { try { res.destroy(); } catch { /* ignore */ } }).pipe(res);
  });
}

function summaryOf(data) {
  const dataFile = dataFileLabel(cache.path || resolveDataPath());
  const demo = data.quality.is_demo === true;
  const limitation = Array.isArray(data.quality.limitations) && data.quality.limitations.length
    ? data.quality.limitations[0]
    : null;
  return {
    ok: true,
    mode: modeOf(data),
    demo,
    asOf: data.as_of || null,
    generatedAt: data.generated_at || null,
    snapshotId: data.snapshot_id || null,
    schemaVersion: data.schema_version || null,
    dataFile,
    smoke: data.quality.is_smoke === true,
    directionOverride: data.quality.direction_override === true,
    productionReady: data.quality.production_ready === true,
    counts: {
      directions: data.industry.candidates.length,
      selectedDirections: Array.isArray(data.industry.selected) ? data.industry.selected.length : 0,
      stocks: data.stock.candidates.length,
      finalTopN: Array.isArray(data.stock.final_top20) ? data.stock.final_top20.length : 0,
      gateFailed: Array.isArray(data.stock.gate_failed) ? data.stock.gate_failed.length : 0
    },
    notice: demo
      ? "当前提供 DEMO 演示快照；真实后端计算尚未接入。"
      : (limitation || "统一管线快照；请核对质量清单与限制。")
  };
}

const server = http.createServer((req, res) => {
  try {
    const url = new URL(req.url || "/", `http://${req.headers.host || "localhost"}`);
    const pathname = url.pathname;

    if (pathname === "/api/health") {
      const data = loadDashboard();
      if (!data) return sendJson(res, 503, { ok: false, message: "Dashboard data file is missing or invalid" });
      return sendJson(res, 200, summaryOf(data));
    }

    if (pathname === "/api/dashboard") {
      const data = loadDashboard();
      if (!data) return sendJson(res, 503, { ok: false, message: "Dashboard data file is missing or invalid" });
      return sendJson(res, 200, data);
    }

    if (pathname === "/api/refresh") {
      if (req.method !== "POST") return sendJson(res, 405, { ok: false, message: "Use POST" });
      const data = loadDashboard(true);
      if (!data) return sendJson(res, 503, { ok: false, message: "Dashboard data file is missing or invalid" });
      const dataFile = dataFileLabel(cache.path);
      return sendJson(res, 200, {
        ok: true,
        message: `Re-read ${dataFile} from disk. This only reloads the JSON snapshot; it does not run the pipeline, fetch network data, or recompute indicators.`,
        dataFile,
        mode: modeOf(data),
        demo: data.quality.is_demo === true,
        asOf: data.as_of || null,
        generatedAt: data.generated_at || null,
        snapshotId: data.snapshot_id || null
      });
    }

    if (pathname.startsWith("/api/")) return sendJson(res, 404, { ok: false, message: "Not found" });

    if (req.method !== "GET" && req.method !== "HEAD") return sendText(res, 405, "Method not allowed", { Allow: "GET, HEAD" });

    if (pathname === "/" || pathname === "/index.html") return serveIndex(res);
    return serveStatic(req, res, pathname);
  } catch (err) {
    console.error("[quant-radar] server error", err);
    if (!res.headersSent) sendJson(res, 500, { ok: false, message: "Internal server error" });
    else res.end();
  }
});

server.on("clientError", (err, socket) => {
  try { socket.end("HTTP/1.1 400 Bad Request\r\n\r\n"); } catch { /* ignore */ }
});

server.listen(PORT, HOST, () => {
  const initial = loadDashboard();
  console.log(`[quant-radar] http://${HOST}:${PORT}`);
  console.log(`[quant-radar] data: ${dataFileLabel(resolveDataPath())} (mode=${initial ? modeOf(initial) : "unavailable"})`);
  console.log("[quant-radar] priority: DASHBOARD_FILE > data/unified_dashboard.json > data/unified_demo.json");
  console.log("[quant-radar] endpoints: /api/health, /api/dashboard, POST /api/refresh");
});

function shutdown() {
  server.close(() => process.exit(0));
  setTimeout(() => process.exit(0), 2000).unref();
}
process.on("SIGINT", shutdown);
process.on("SIGTERM", shutdown);
