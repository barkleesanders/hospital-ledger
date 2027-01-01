// hl-publish: the cloud publisher's only path to the hl-mrf-parsed bucket. Bearer-gated.
// No delete route. Live keys (prices/, meta/) and the totals need the publish lock; index and manifest are compare-and-swap.
const LOCK = "_pipeline/publish.lock";
const LIVE = /^(prices\/(index|[0-9]{6}|[0-9]{5}[A-Z])\.json|meta\/(manifest|summary|hospitals)\.json)$/;
// Totals rebuilt from the live price files. Written under the same lock as the live keys.
const TOTALS = /^(aggregates\/(cpt-detail\/[A-Z0-9][A-Z0-9-]{1,9}|payer\/[a-z0-9][a-z0-9-]*|compliance-ranking|payers-index)\.json|indexes\/cpt-index\.json)$/;
const CAS = /^(prices\/index\.json|meta\/manifest\.json)$/;
const SIDE = /^_pipeline\/(store|staging|cloud)\/[A-Za-z0-9._\/-]+$/;
// What the submissions processor writes back. Never the hospital's own upload (raw/).
const SUBMISSION = /^submissions\/[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\/(submission\.json|report\.(json|md)|normalized\/[A-Za-z0-9._-]+)$/;
const enc = new TextEncoder();
async function authed(req, token) {
	const given = (req.headers.get("authorization") || "").replace(/^Bearer /, "");
	const [a, b] = await Promise.all([given, token].map(async (s) => new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(s)))));
	let d = 0;
	for (let i = 0; i < a.length; i++) d |= a[i] ^ b[i];
	return !!token && d === 0;
}
const json = (o, status = 200) => Response.json(o, { status });
const writable = (k) => (LIVE.test(k) || TOTALS.test(k) || SIDE.test(k) || SUBMISSION.test(k)) && !k.includes("..") && !k.includes("150042");
async function readLock(env) {
	const o = await env.PARSED.get(LOCK);
	if (!o) return { cur: null, etag: null };
	let cur = null;
	try { cur = await o.json(); } catch {}
	return { cur, etag: o.etag };
}
const live = (cur) => !!cur && !!cur.owner && Date.now() / 1000 - (cur.ts || 0) <= (cur.ttl ?? 900) && cur.ttl !== 0;
async function lock(env, action, owner, ttl) {
	const { cur, etag } = await readLock(env);
	const held = live(cur);
	if (action === "status") return json({ lock: held ? cur : null });
	if (action === "acquire" && held && cur.owner !== owner) return json({ ok: false, holder: cur.owner }, 409);
	if (action === "release" && !held) return json({ ok: true });
	if (action !== "acquire" && (!held || cur.owner !== owner)) return json({ ok: false, holder: held ? cur.owner : null }, 409);
	const body = action === "release" ? { owner, ts: 0, ttl: 0 } : { owner, ts: Math.floor(Date.now() / 1000), ttl };
	const put = await env.PARSED.put(LOCK, JSON.stringify(body), {
		onlyIf: etag ? { etagMatches: etag } : { etagDoesNotMatch: "*" },
		httpMetadata: { contentType: "application/json" },
	});
	return put ? json({ ok: true }) : json({ ok: false, holder: "raced" }, 409);
}
// null when the request may write key, else the refusal
async function refuse(req, env, key) {
	if (!writable(key)) return json({ error: "key not writable" }, 403);
	if (!LIVE.test(key) && !TOTALS.test(key)) return null;
	const { cur } = await readLock(env);
	if (!live(cur) || cur.owner !== req.headers.get("x-lock-owner")) return json({ error: "publish lock not held" }, 409);
	if (CAS.test(key) && !req.headers.get("x-if-match")) return json({ error: "x-if-match required" }, 428);
	return null;
}
const meta = (key) => ({ httpMetadata: { contentType: key.endsWith(".json") ? "application/json" : "application/octet-stream" } });
export default {
	async fetch(req, env) {
		// RFC 10095: never accept plain HTTP on workers.dev; refuse before auth, no redirect.
		if (/^http:\/\/[^/]+\.workers\.dev(:\d+)?\//.test(req.url))
		  return new Response('HTTPS required\n', { status: 403, headers: { 'cache-control': 'no-store' } });
		if (!(await authed(req, env.PUBLISH_TOKEN))) return json({ error: "unauthorized" }, 401);
		const url = new URL(req.url);
		const [, route, ...rest] = url.pathname.split("/");
		const key = rest.map(decodeURIComponent).join("/");
		if (route === "lock" && req.method === "POST") {
			const owner = url.searchParams.get("owner") || "";
			if (!["status", "acquire", "refresh", "release"].includes(key) || (key !== "status" && !owner)) return json({ error: "bad lock request" }, 400);
			return lock(env, key, owner, Math.min(Number(url.searchParams.get("ttl")) || 900, 7200));
		}
		if (route === "list" && key === "submissions" && req.method === "GET") {
			const page = await env.PARSED.list({ prefix: "submissions/", delimiter: "/", cursor: url.searchParams.get("cursor") || undefined });
			return json({ ids: page.delimitedPrefixes.map((p) => p.split("/")[1]), cursor: page.truncated ? page.cursor : null });
		}
		if (route === "o" && (req.method === "GET" || req.method === "HEAD")) {
			const o = req.method === "GET" ? await env.PARSED.get(key) : await env.PARSED.head(key);
			if (!o) return json({ error: "not found" }, 404);
			return new Response(req.method === "GET" ? o.body : null, { headers: { "x-etag": o.etag, "x-size": String(o.size), "content-type": "application/octet-stream" } });
		}
		if (route === "o" && req.method === "PUT") {
			const no = await refuse(req, env, key);
			if (no) return no;
			const match = req.headers.get("x-if-match");
			const opts = meta(key);
			if (match) opts.onlyIf = { etagMatches: match };
			else if (req.headers.get("x-if-absent")) opts.onlyIf = { etagDoesNotMatch: "*" };
			const put = await env.PARSED.put(key, req.body, opts);
			return put ? json({ ok: true, etag: put.etag, size: put.size }) : json({ error: "precondition failed" }, 412);
		}
		if (route === "mp" && req.method === "POST") {
			const no = CAS.test(key) ? json({ error: "no multipart for compare-and-swap keys" }, 403) : await refuse(req, env, key);
			if (no) return no;
			const id = url.searchParams.get("id");
			if (!id) return json({ id: (await env.PARSED.createMultipartUpload(key, meta(key))).uploadId });
			const up = env.PARSED.resumeMultipartUpload(key, id);
			const part = Number(url.searchParams.get("part"));
			if (part) return json(await up.uploadPart(part, req.body));
			const done = await up.complete(await req.json());
			return json({ ok: true, etag: done.etag, size: done.size });
		}
		return json({ error: "not found" }, 404);
	},
};
