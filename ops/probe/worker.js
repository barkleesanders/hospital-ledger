// hl-probe: parallel ranged-GET fingerprinting of hospital MRF URLs. Bearer-gated, read-only, no storage.
// same UA the parser uses (scripts/mrf_parse.py); hospital CDNs 403 bot agents
const UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36";
const HEAD_BYTES = 4096, TIMEOUT_MS = 25000, MAX_URLS = 40;
const hex = (b) => [...new Uint8Array(b)].map((x) => x.toString(16).padStart(2, "0")).join("");
const sha = async (s) => crypto.subtle.digest("SHA-256", typeof s === "string" ? new TextEncoder().encode(s) : s);
async function authed(req, token) {
	const given = (req.headers.get("authorization") || "").replace(/^Bearer /, "");
	const [a, b] = [new Uint8Array(await sha(given)), new Uint8Array(await sha(token))];
	let d = 0;
	for (let i = 0; i < a.length; i++) d |= a[i] ^ b[i];
	return d === 0;
}
function allowed(raw) {
	let u;
	try { u = new URL(raw); } catch { return false; }
	const h = u.hostname.toLowerCase();
	return /^https?:$/.test(u.protocol) && !u.username && !u.password && h.includes(".") &&
		!/^[\d.]+$/.test(h) && !h.startsWith("[") && h !== "hospitalledger.com" && !h.endsWith(".hospitalledger.com");
}
function updatedOn(t) {
	const m = t.match(/"last_updated_on"\s*:\s*"([^"]{6,20})"/);
	if (m) return m[1];
	const [h, v] = t.replace(/^\uFEFF/, "").split(/\r?\n/);
	if (!v) return null;
	const cells = (l) => [...l.matchAll(/("(?:[^"]|"")*"|[^,]*)(,|$)/g)].map((c) => c[1].replace(/^"|"$/g, ""));
	const i = cells(h).findIndex((k) => k.trim().toLowerCase() === "last_updated_on");
	return i < 0 ? null : (cells(v)[i] || "").trim() || null;
}
async function one(url) {
	const t0 = Date.now(), r = { url };
	if (!allowed(url)) return { ...r, status: null, error: "refused_url" };
	const ac = new AbortController();
	const timer = setTimeout(() => ac.abort(), TIMEOUT_MS);
	try {
		const res = await fetch(url, { headers: { "user-agent": UA, range: `bytes=0-${HEAD_BYTES - 1}`, accept: "*/*" }, signal: ac.signal, redirect: "follow" });
		r.status = res.status;
		if (res.status === 200 || res.status === 206) {
			const chunks = [];
			let n = 0;
			const reader = res.body.getReader();
			while (n < HEAD_BYTES) {
				const { done, value } = await reader.read();
				if (done) break;
				chunks.push(value);
				n += value.length;
			}
			await reader.cancel();
			const head = new Uint8Array(await new Blob(chunks).arrayBuffer()).subarray(0, HEAD_BYTES);
			const cr = res.headers.get("content-range") || "";
			const total = cr.includes("/") ? cr.split("/").pop() : res.headers.get("content-length");
			const text = new TextDecoder().decode(head);
			Object.assign(r, {
				total: /^\d+$/.test(total || "") ? Number(total) : null,
				etag: res.headers.get("etag"), last_modified: res.headers.get("last-modified"),
				ctype: res.headers.get("content-type"), head_sha: hex(await sha(head)),
				updated_on: updatedOn(text), html: /^\s*<(!doctype|html)/i.test(text),
			});
		} else await res.body?.cancel();
	} catch (e) {
		r.status = null;
		r.error = `${e.name}: ${e.message}`.slice(0, 160);
	} finally {
		clearTimeout(timer);
		r.ms = Date.now() - t0;
	}
	return r;
}
// Read-only: pull source_url/source_updated from the first 4 KiB of parsed/{ccn}.json.
async function source(bucket, ccn) {
	const o = await bucket.get(`parsed/${ccn}.json`, { range: { offset: 0, length: 4096 } });
	if (!o) return { ccn, missing: true };
	// source_updated is the LAST key of the parsed JSON, so read the tail too
	const tail = await bucket.get(`parsed/${ccn}.json`, { range: { suffix: 400 } });
	const t = (await o.text()) + "\n" + (await tail.text());
	const pick = (k) => { const m = t.match(new RegExp(`"${k}"\\s*:\\s*("(?:[^"\\\\]|\\\\.)*")`)); return m ? JSON.parse(m[1]) : null; };
	return { ccn, url: pick("source_url"), source_updated: pick("source_updated"), fetched_at: pick("fetched_at"), row_count: pick("row_count") };
}
export default {
	async fetch(req, env) {
		// RFC 10095: never accept plain HTTP on workers.dev; refuse before auth, no redirect.
		if (/^http:\/\/[^/]+\.workers\.dev(:\d+)?\//.test(req.url))
		  return new Response('HTTPS required\n', { status: 403, headers: { 'cache-control': 'no-store' } });
		if (!env.PROBE_TOKEN) return new Response("not configured", { status: 503 });
		if (!(await authed(req, env.PROBE_TOKEN))) return new Response("unauthorized", { status: 401 });
		if (req.method !== "POST") return new Response("method", { status: 405 });
		const { urls, ccns } = await req.json();
		if (new URL(req.url).pathname === "/sources") {
			if (!Array.isArray(ccns) || ccns.length > 200 || !ccns.every((c) => /^[0-9A-Z]{6}$/.test(c))) return new Response("bad request", { status: 400 });
			const rows = [];
			for (let i = 0; i < ccns.length; i += 6) rows.push(...(await Promise.all(ccns.slice(i, i + 6).map((c) => source(env.PARSED, c)))));
			return Response.json({ rows });
		}
		if (!Array.isArray(urls) || urls.length > MAX_URLS) return new Response("bad request", { status: 400 });
		const rows = new Array(urls.length);
		let next = 0;
		// 6 = the platform's simultaneous outgoing connection limit
		await Promise.all(Array.from({ length: 6 }, async () => {
			while (next < urls.length) { const i = next++; rows[i] = await one(urls[i]); }
		}));
		return Response.json({ rows });
	},
};
