// Solo Lobby report relay (Cloudflare Worker).
//
// The app posts problem reports HERE instead of straight to Discord. The real
// Discord webhook lives only on Cloudflare as the secret DISCORD_WEBHOOK, so it
// never ships inside the .exe and cannot be extracted from a download.
//
// Accepts either JSON {content} or multipart/form-data with a "content" field,
// up to MAX_FILES "file" image parts (screenshots), and an optional "log" text
// part (the app log, already scrubbed of personal info by the app).
//
// Guards, so the public relay URL is not a free spam cannon:
//   - POST only, with the app's marker header
//   - size caps on the text, each image, and the whole request
//   - images only (PNG/JPEG - the app re-encodes everything to these)
//   - a per-IP limit (best effort: kept per worker instance)
//   - mentions disabled, so a report can never ping @everyone or a role

const MAX_LEN = 1800;                        // Discord's limit is 2000
const MAX_FILES = 3;
const MAX_FILE_BYTES = 4 * 1024 * 1024;      // per image
const MAX_REQUEST_BYTES = 9 * 1024 * 1024;   // whole report (Discord caps ~10 MB)
const ALLOWED_TYPES = new Set(["image/png", "image/jpeg"]);
const MAX_LOG_BYTES = 512 * 1024;            // the app log attached to a report
const WINDOW_MS = 60 * 60 * 1000;            // one hour
const MAX_PER_WINDOW = 5;                    // reports per IP per hour
const hits = new Map();

const reply = (text, status) => new Response(text, { status });

export default {
  async fetch(request, env) {
    if (request.method !== "POST") return reply("Not found", 404);
    if (request.headers.get("X-SoloLobby") !== "1") return reply("Forbidden", 403);
    if (!env.DISCORD_WEBHOOK) return reply("Relay not configured", 500);

    const declared = Number(request.headers.get("Content-Length") || 0);
    if (declared > MAX_REQUEST_BYTES) return reply("Report too large", 413);

    const ip = request.headers.get("CF-Connecting-IP") || "unknown";
    const now = Date.now();
    const recent = (hits.get(ip) || []).filter((t) => now - t < WINDOW_MS);
    if (recent.length >= MAX_PER_WINDOW) return reply("Too many reports, try later", 429);

    let content = "";
    let files = [];
    let log = null;
    const type = request.headers.get("Content-Type") || "";
    try {
      if (type.startsWith("multipart/form-data")) {
        const form = await request.formData();
        content = String(form.get("content") || "").trim();
        files = form.getAll("file").filter((f) => typeof f !== "string");
        const l = form.get("log");
        if (l && typeof l !== "string") log = l;
      } else {
        const body = await request.json();
        content = typeof body?.content === "string" ? body.content.trim() : "";
      }
    } catch {
      return reply("Bad request", 400);
    }
    if (!content) return reply("Bad request", 400);
    if (files.length > MAX_FILES) return reply("Too many images", 400);

    let total = 0;
    for (const f of files) {
      if (!ALLOWED_TYPES.has(f.type) || f.size > MAX_FILE_BYTES) {
        return reply("Bad image", 400);
      }
      total += f.size;
    }
    if (log) {
      if (!(log.type || "").startsWith("text/plain") || log.size > MAX_LOG_BYTES) {
        return reply("Bad log", 400);
      }
      total += log.size;
    }
    if (total > MAX_REQUEST_BYTES) return reply("Report too large", 413);

    recent.push(now);
    hits.set(ip, recent);

    const payload = {
      content: content.slice(0, MAX_LEN),
      allowed_mentions: { parse: [] },
    };

    let upstream;
    if (files.length || log) {
      const out = new FormData();
      out.append("payload_json", JSON.stringify(payload));
      files.forEach((f, i) => {
        const ext = f.type === "image/jpeg" ? "jpg" : "png";
        out.append(`files[${i}]`, f, `image-${i + 1}.${ext}`);
      });
      if (log) out.append(`files[${files.length}]`, log, "solo-lobby-log.txt");
      upstream = await fetch(env.DISCORD_WEBHOOK, { method: "POST", body: out });
    } else {
      upstream = await fetch(env.DISCORD_WEBHOOK, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
    }
    if (!upstream.ok) return reply("Upstream error", 502);
    return new Response(null, { status: 204 });
  },
};
