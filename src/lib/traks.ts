/**
 * Same-origin Traks routes, part of the repo build.
 *
 * Until 2026-12-26 these existed only in the wrapper that the fleet reconciler
 * (traks-site-discovery) uploaded over this Worker. Every push to main deployed
 * the bare build and dropped them until the reconciler's next run. Keep them
 * here: `traks.test.ts` fails if a build stops serving them.
 *
 * `data-traks-source` on the attribution tag (Layout.tsx) tells the reconciler
 * that this site integrates from source and must not be wrapped.
 */
import type { Context, Hono } from "hono";
import { ATTRIBUTION_JS, TRACKER_JS } from "./traks-client";

export const TRAKS_SITE_KEY = "pb_live_yx6qihmu9eceff3n9wcubpmr";
const COLLECTOR = "https://analytics-collect.aivaclaims.com/api/event";
const EVENT_LIMIT = 16384;

const script = (source: string) =>
	new Response(source, {
		headers: {
			"Content-Type": "application/javascript",
			"Cache-Control": "public, max-age=3600",
			"X-Content-Type-Options": "nosniff",
		},
	});

/** Reads at most `limit` bytes; null when the body is larger. */
async function boundedText(
	request: Request,
	limit: number,
): Promise<string | null> {
	if (!request.body) return "";
	const reader = request.body.getReader();
	const decoder = new TextDecoder();
	let text = "";
	let size = 0;
	try {
		while (true) {
			const { done, value } = await reader.read();
			if (done) return text + decoder.decode();
			size += value.length;
			if (size > limit) return null;
			text += decoder.decode(value, { stream: true });
		}
	} finally {
		await reader.cancel();
	}
}

/** Public collector proxy: never forwards cookies or authorization. */
async function forwardEvent(c: Context): Promise<Response> {
	const request = c.req.raw;
	const url = new URL(request.url);
	if (request.headers.get("Origin") !== url.origin)
		return new Response(null, { status: 403 });
	const text = await boundedText(request, EVENT_LIMIT);
	if (text === null) return new Response(null, { status: 413 });
	let event: { s?: unknown; h?: unknown } | null;
	try {
		event = JSON.parse(text);
	} catch {
		return new Response(null, { status: 400 });
	}
	if (event?.s !== TRAKS_SITE_KEY || event.h !== url.hostname)
		return new Response(null, { status: 403 });
	const headers = new Headers({
		"Content-Type": "text/plain",
		Origin: url.origin,
	});
	for (const name of ["User-Agent", "CF-Connecting-IP", "CF-IPCountry"]) {
		const value = request.headers.get(name);
		if (value) headers.set(name, value);
	}
	const response = await fetch(COLLECTOR, {
		method: "POST",
		headers,
		body: text,
		redirect: "manual",
	});
	return new Response(null, {
		status: response.status,
		headers: { "Cache-Control": "no-store" },
	});
}

// biome-ignore lint/suspicious/noExplicitAny: mounts on any app's env shape
export function mountTraks(app: Hono<any>): void {
	app.get("/__traks/t.js", () => script(TRACKER_JS));
	app.get("/__traks/attribution.js", () => script(ATTRIBUTION_JS));
	app.post("/__traks/event", forwardEvent);
}
