import { afterEach, describe, expect, it, vi } from "vitest";
import app from "../index";
import { TRAKS_SITE_KEY } from "./traks";

// Guard: a push deploys this build as is, so the build itself must serve Traks.
const env = {} as never;
const origin = "https://hospitalledger.com";
const post = (
	body: string,
	headers: Record<string, string> = { Origin: origin },
) =>
	app.request(
		`${origin}/__traks/event`,
		{ method: "POST", body, headers },
		env,
	);
const event = JSON.stringify({ s: TRAKS_SITE_KEY, h: "hospitalledger.com" });

afterEach(() => vi.unstubAllGlobals());

describe("Traks routes ship with the build", () => {
	it.each(["/__traks/t.js", "/__traks/attribution.js"])(
		"serves %s",
		async (path) => {
			const res = await app.request(origin + path, {}, env);
			expect(res.status).toBe(200);
			expect(res.headers.get("content-type")).toContain("javascript");
			expect(await res.text()).toContain("traksAttribution");
		},
	);

	it("renders the attribution tag and the source marker on HTML pages", async () => {
		const res = await app.request(`${origin}/submit`, {}, env);
		const html = await res.text();
		expect(html).toContain('src="/__traks/attribution.js"');
		expect(html).toContain('data-traks-attribution="1"');
		expect(html).toContain('data-traks-source="1"');
	});

	it("forwards a valid event without cookies", async () => {
		const upstream = vi.fn(
			async (_url: string, _init: RequestInit) =>
				new Response(null, { status: 202 }),
		);
		vi.stubGlobal("fetch", upstream);
		const res = await post(event, { Origin: origin, Cookie: "session=1" });
		expect(res.status).toBe(202);
		const sent = new Headers(upstream.mock.calls[0]?.[1].headers);
		expect(sent.has("cookie")).toBe(false);
	});

	it("rejects foreign origins, foreign keys and oversized bodies", async () => {
		const upstream = vi.fn();
		vi.stubGlobal("fetch", upstream);
		expect((await post(event, { Origin: "https://example.com" })).status).toBe(
			403,
		);
		expect(
			(await post(JSON.stringify({ s: "other", h: "hospitalledger.com" })))
				.status,
		).toBe(403);
		expect((await post("x".repeat(17000))).status).toBe(413);
		expect((await post("{")).status).toBe(400);
		expect(upstream).not.toHaveBeenCalled();
	});
});
