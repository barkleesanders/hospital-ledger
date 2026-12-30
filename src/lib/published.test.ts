import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import app from "../index";
import { aggregateResponse } from "./published";

// A takedown removes a CCN from prices/index.json and leaves every R2 object in
// place (nothing is ever deleted). The served pages must follow the index.
const origin = "https://hospitalledger.com";
const LISTED = "000001";
const DOWN = "000002";
const UPLOADED = new Date("2026-08-01T00:00:00Z");

const priceFile = (ccn: string) =>
	JSON.stringify({
		ccn,
		hospital_name: `Hospital ${ccn}`,
		items: [
			{ code: "70551", type: "CPT", desc: "MRI", gross: 10, cash: 5, min: 1, max: 9 },
		],
	});
const indexOf = (...ccns: string[]) =>
	JSON.stringify({ hospitals: ccns.map((ccn) => ({ ccn, n: 1, name: ccn })) });
const row = (ccn: string) => ({
	ccn,
	name: `Hospital ${ccn}`,
	state: "CA",
	gross: 10,
	cash: 5,
	min: 1,
	max: 9,
	compliance: { score: 100, grade: "A" },
	compliance_grade: "A",
	compliance_score: 100,
	median_rate: 3,
});
const DETAIL = JSON.stringify({
	code: "70551",
	desc: "MRI",
	type: "CPT",
	stats: { hospital_count: 2, cash_p50: 5, cash_min: 5, cash_max: 5, gross_p50: 10 },
	hospitals: [row(LISTED), row(DOWN)],
});

function environment(index: string | null | Error) {
	const objects = new Map<string, string>([
		[`prices/${LISTED}.json`, priceFile(LISTED)],
		[`prices/${DOWN}.json`, priceFile(DOWN)],
		["aggregates/cpt-detail/70551.json", DETAIL],
		[
			"aggregates/payer/aetna.json",
			JSON.stringify({
				payer: { slug: "aetna", display: "Aetna" },
				hospitals: [row(LISTED), row(DOWN)],
			}),
		],
		[
			"aggregates/compliance-ranking.json",
			JSON.stringify({
				hospitals: [row(LISTED), row(DOWN)],
				total: 2,
				grade_distribution: { A: 2, B: 0 },
			}),
		],
		[
			"indexes/cpt-index.json",
			JSON.stringify({ "70551": [row(LISTED), row(DOWN)], "70552": [row(DOWN)] }),
		],
	]);
	const state = { index };
	const get = vi.fn(async (key: string) => {
		let text = objects.get(key);
		if (key === "prices/index.json") {
			if (state.index instanceof Error) throw state.index;
			text = state.index ?? undefined;
		}
		if (text === undefined) return null;
		return {
			text: async () => text,
			body: new Response(text).body,
			size: text.length,
			etag: String(text.length),
			httpEtag: `"${text.length}"`,
			uploaded: UPLOADED,
		};
	});
	const put = vi.fn();
	const del = vi.fn();
	return {
		state,
		put,
		del,
		env: {
			HL_MRF_PARSED: { get, put, delete: del } as unknown as R2Bucket,
		},
	};
}

const call = (env: object, path: string) => app.request(origin + path, {}, env);

beforeEach(() => {
	vi.spyOn(console, "warn").mockImplementation(() => {});
	vi.spyOn(console, "log").mockImplementation(() => {});
});
afterEach(() => {
	vi.useRealTimers();
	vi.restoreAllMocks();
});

describe("a hospital taken off prices/index.json", () => {
	it.each([`/hospital/${DOWN}`, `/api/prices/${DOWN}`])(
		"is not served at %s, and nothing is deleted or written",
		async (path) => {
			const { env, put, del } = environment(indexOf(LISTED));
			expect((await call(env, path)).status).toBe(404);
			expect(put).not.toHaveBeenCalled();
			expect(del).not.toHaveBeenCalled();
		},
	);

	it("leaves listed hospitals served", async () => {
		const { env } = environment(indexOf(LISTED));
		expect((await call(env, `/hospital/${LISTED}`)).status).toBe(200);
		expect((await call(env, `/api/prices/${LISTED}`)).status).toBe(200);
	});

	it.each([
		["/api/procedure/70551", (b: any) => b.hospitals],
		["/api/payer/aetna", (b: any) => b.hospitals],
		["/api/compliance-ranking", (b: any) => b.hospitals],
		["/api/cpt-index", (b: any) => [...b["70551"], ...b["70552"]]],
	])("is dropped from the rows of %s", async (path, rows) => {
		const { env } = environment(indexOf(LISTED));
		const res = await call(env, path);
		expect(res.status).toBe(200);
		expect(rows(await res.json()).map((h: any) => h.ccn)).toEqual([LISTED]);
	});

	it.each(["/procedure/70551", "/payer/aetna"])(
		"is not named on the %s page",
		async (path) => {
			const { env } = environment(indexOf(LISTED));
			const html = await (await call(env, path)).text();
			expect(html).toContain(`Hospital ${LISTED}`);
			expect(html).not.toContain(`Hospital ${DOWN}`);
		},
	);

	it("recounts the ranking's own totals", async () => {
		const { env } = environment(indexOf(LISTED));
		const body: any = await (await call(env, "/api/compliance-ranking")).json();
		expect(body.total).toBe(1);
		expect(body.grade_distribution).toEqual({ A: 1, B: 0 });
	});

	it("passes an aggregate through byte for byte when no row is withheld", async () => {
		const { env } = environment(indexOf(LISTED, DOWN));
		const res = await call(env, "/api/procedure/70551");
		expect(await res.text()).toBe(DETAIL);
		expect(res.headers.get("etag")).toBeTruthy();
	});
});

describe("an index that cannot be used withholds nothing", () => {
	it.each([
		["missing", null],
		["not JSON", "<html>"],
		["empty", indexOf()],
		["the wrong shape", '{"hospitals":{}}'],
		["unreadable", new Error("R2 down")],
	])("%s: every hospital stays up and it is logged", async (_, index) => {
		const { env } = environment(index);
		for (const ccn of [LISTED, DOWN]) {
			expect((await call(env, `/hospital/${ccn}`)).status).toBe(200);
			expect((await call(env, `/api/prices/${ccn}`)).status).toBe(200);
		}
		const body: any = await (await call(env, "/api/procedure/70551")).json();
		expect(body.hospitals).toHaveLength(2);
		expect(console.warn).toHaveBeenCalledWith(
			expect.objectContaining({ event: "published_index_unavailable" }),
		);
	});

	it("but keeps the last good index through a failed read", async () => {
		vi.useFakeTimers({ toFake: ["Date"] });
		const { env, state } = environment(indexOf(LISTED));
		expect((await call(env, `/api/prices/${DOWN}`)).status).toBe(404);
		state.index = new Error("R2 down");
		vi.advanceTimersByTime(120_000);
		expect((await call(env, `/api/prices/${DOWN}`)).status).toBe(404);
		expect((await call(env, `/api/prices/${LISTED}`)).status).toBe(200);
	});
});

describe("index changes take effect", () => {
	it("serves a newly listed hospital at once", async () => {
		const { env, state } = environment(indexOf(LISTED));
		expect((await call(env, `/api/prices/${DOWN}`)).status).toBe(404);
		state.index = indexOf(LISTED, DOWN);
		expect((await call(env, `/api/prices/${DOWN}`)).status).toBe(200);
	});

	it("withholds a takedown within a minute", async () => {
		vi.useFakeTimers({ toFake: ["Date"] });
		const { env, state } = environment(indexOf(LISTED, DOWN));
		expect((await call(env, `/api/prices/${DOWN}`)).status).toBe(200);
		state.index = indexOf(LISTED);
		vi.advanceTimersByTime(61_000);
		expect((await call(env, `/api/prices/${DOWN}`)).status).toBe(404);
	});
});

describe("aggregate age is visible to the monitor", () => {
	it.each([
		"/api/procedure/70551",
		"/api/payer/aetna",
		"/api/compliance-ranking",
		"/api/cpt-index",
	])("%s reports the stored object's upload time", async (path) => {
		for (const index of [indexOf(LISTED), indexOf(LISTED, DOWN)]) {
			const res = await call(environment(index).env, path);
			expect(res.headers.get("last-modified")).toBe(UPLOADED.toUTCString());
		}
	});
});

// A large aggregate is parsed once per stored version, then streamed; a takedown
// after that first read must still be applied.
describe("a large aggregate read again in the same isolate", () => {
	const big = JSON.stringify({
		hospitals: [row(LISTED), row(DOWN)],
		total: 2,
		pad: "x".repeat(300 * 1024),
	});
	const state = { index: indexOf(LISTED, DOWN), etag: "v1", stored: big };
	const text = vi.fn(async () => state.stored);
	const bucket = {
		get: async (key: string) => {
			const body = key === "prices/index.json" ? state.index : state.stored;
			const etag = key === "prices/index.json" ? `i${body.length}` : state.etag;
			return {
				text: key === "prices/index.json" ? async () => body : text,
				body: new Response(body).body,
				size: body.length,
				etag,
				httpEtag: `"${etag}"`,
			};
		},
	} as unknown as R2Bucket;
	const read = async () => {
		const res = await aggregateResponse(bucket, "indexes/cpt-index.json");
		return { etag: res?.headers.get("etag"), body: await res?.text() };
	};

	it("streams the stored bytes, filters a takedown, and reads a new version", async () => {
		vi.useFakeTimers();
		try {
			expect(await read()).toEqual({ etag: '"v1"', body: big });
			expect(await read()).toEqual({ etag: '"v1"', body: big });
			expect(text).toHaveBeenCalledTimes(1);
			state.index = indexOf(LISTED);
			vi.advanceTimersByTime(61_000);
			const after = await read();
			expect(after.etag).toBeNull();
			expect(JSON.parse(after.body ?? "").hospitals).toEqual([row(LISTED)]);
			state.index = indexOf(LISTED, DOWN);
			state.stored = big.replace("MRI", "CT").replace('"total":2', '"total":9');
			state.etag = "v2";
			vi.advanceTimersByTime(61_000);
			expect(await read()).toEqual({ etag: '"v2"', body: state.stored });
		} finally {
			vi.useRealTimers();
		}
	});
});
