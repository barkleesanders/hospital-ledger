/**
 * Short-lived memo for /api/fetch liveness probes (Cache API, per data centre;
 * the Worker is placed in aws:us-east-1, so in practice one cache).
 *
 * Measured 2026-12-26 on 24,000 live requests: 73% HEAD, the same URLs probed
 * again by the next sweep ~90-130 min later, or within minutes by the same one.
 *
 * What may be stored (status + forwarded headers, and for a GET error its small,
 * completely-read body). Never a GET 2xx body, never a proxy-side error, never
 * 429/5xx, never a response the origin marks no-store/private:
 *
 *   HEAD 200            up to 3 h stale
 *   HEAD/GET 403/404/410  up to 15 min stale
 *
 * No stale-while-revalidate: after the window the hospital is asked again.
 * Requests with Range, If-None-Match, If-Modified-Since or
 * Cache-Control: no-cache always go to the origin.
 */

export const OK_TTL_S = 3 * 3600;
export const NEGATIVE_TTL_S = 15 * 60;
export const MAX_NEGATIVE_BODY = 64 * 1024;

const NEGATIVE = new Set([403, 404, 410]);

type Store = Pick<Cache, "match" | "put">;

function store(): Store | null {
	const c = (globalThis as { caches?: { default?: Store } }).caches;
	return c?.default ?? null;
}

export function ttlFor(method: string, status: number): number {
	if (NEGATIVE.has(status)) return NEGATIVE_TTL_S;
	return method === "HEAD" && status === 200 ? OK_TTL_S : 0;
}

/**
 * The cache key covers everything that can change the answer: the method, the
 * exact target, every header forwarded upstream that is allowed on a cacheable
 * request, and the bearer secret the caller proved (hashed).
 */
export async function cacheKey(parts: string[]): Promise<Request> {
	const digest = await crypto.subtle.digest(
		"SHA-256",
		new TextEncoder().encode(JSON.stringify(parts)),
	);
	const hex = [...new Uint8Array(digest)]
		.map((b) => b.toString(16).padStart(2, "0"))
		.join("");
	// Under this Worker's own route; the app serves nothing at this path.
	return new Request(`https://hospitalledger.com/api/fetch-cache/${hex}`);
}

/** The stored answer, or null. A cache failure is a miss, never an error. */
export async function readCached(key: Request): Promise<Response | null> {
	const hit = await store()
		?.match(key)
		.catch(() => undefined);
	if (!hit) return null;
	const status = Number(hit.headers.get("x-hl-status"));
	const storedAt = Number(hit.headers.get("x-hl-stored-at"));
	const ttl = Number(hit.headers.get("x-hl-ttl"));
	if (!status || !storedAt || !ttl) return null;
	const age = Math.max(0, Math.floor((Date.now() - storedAt) / 1000));
	// The stated window holds even if the cache keeps an entry longer.
	if (age >= ttl) return null;
	const headers = new Headers(hit.headers);
	for (const h of ["x-hl-status", "x-hl-stored-at", "x-hl-ttl", "cf-cache-status", "date"]) {
		headers.delete(h);
	}
	headers.set("cache-control", "no-store");
	headers.set("x-hl-cache", "HIT");
	headers.set("age", String(age));
	// A bodyless memo (HEAD) comes back as an empty stream; keep it bodyless.
	const body = hit.headers.get("x-hl-bodyless") ? null : hit.body;
	headers.delete("x-hl-bodyless");
	return new Response(body, { status, headers });
}

export function writeCached(
	key: Request,
	status: number,
	headers: Headers,
	body: Uint8Array | null,
	ttl: number,
): Promise<void> {
	const cache = store();
	if (!cache) return Promise.resolve();
	const h = new Headers(headers);
	h.delete("x-hl-cache");
	h.set("cache-control", `public, max-age=${ttl}`);
	h.set("x-hl-status", String(status));
	h.set("x-hl-ttl", String(ttl));
	h.set("x-hl-stored-at", String(Date.now()));
	if (!body) h.set("x-hl-bodyless", "1");
	return cache
		.put(key, new Response(body, { status: 200, headers: h }))
		.catch(() => {});
}
