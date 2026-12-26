import { afterEach, describe, expect, it, vi } from "vitest";
import {
	type HospitalData,
	loadHospital,
	PRICE_SUMMARY_VERSION,
	priceSummaryKey,
	STREAM_ABOVE_BYTES,
	STREAM_ABOVE_BYTES_FANOUT,
} from "./data";
import { reduceHospital, splitItems } from "./price-stream";
import { priceTotals } from "./price-totals";

const dated = (d: string) => ({
	effective_date: d,
	header: "h",
	column_1based: 1,
});

/** Awkward strings on purpose: quotes, backslashes, braces, "items":[ . */
const doc = {
	ccn: "420033",
	hospital_name: 'A "B" \\ {C} "items":[',
	compliance: { score: 85, elements: { mrf: true } },
	counts: { by_type: { CDM: 1 } },
	items: Array.from({ length: 120 }, (_, i) => ({
		code: i === 100 ? "27447" : `c${i}`,
		type: i % 10 === 0 ? "CPT" : "CDM",
		desc: `row ${i} } ] { [ \\" \u00e9\u2014 \\`,
		gross: 1000 - i,
		cash: i,
		min: null,
		max: null,
		payers: [{ p: `plan${i % 7}`, r: 1 }],
		...(i === 70 ? { gross_charge_source: dated("2024-02-01") } : {}),
		...(i === 90 ? { gross_charge_source: dated("2025-03-01") } : {}),
	})),
	trailer: [1, { a: "]" }],
};
const text = JSON.stringify(doc);

async function* chunks(s: string, size: number) {
	for (let i = 0; i < s.length; i += size) yield s.slice(i, i + size);
}

describe("splitItems", () => {
	it.each([1, 2, 3, 7, 64, 1000, 1_000_000])(
		"matches JSON.parse at chunk size %i",
		async (size) => {
			const seen: unknown[] = [];
			const header = await splitItems(chunks(text, size), (i) => seen.push(i));
			expect({ ...header, items: seen }).toEqual(JSON.parse(text));
		},
	);

	it("handles pretty-printed input", async () => {
		const seen: unknown[] = [];
		const header = await splitItems(
			chunks(JSON.stringify(doc, null, 2), 13),
			(i) => seen.push(i),
		);
		expect({ ...header, items: seen }).toEqual(JSON.parse(text));
	});

	it.each([
		["truncated mid-item", text.slice(0, text.length / 2)],
		["truncated after the items", text.slice(0, -2)],
		["no items key", '{"ccn":"1"}'],
		["a string item", '{"items":["x"]}'],
		["a number item", '{"items":[1]}'],
		["a number after an item", '{"items":[{},1]}'],
		["a nested array item", '{"items":[[]]}'],
		["a broken item", '{"items":[{"a":}]}'],
		["trailing garbage", '{"items":[]}}'],
	])("throws on %s rather than returning part", async (_, bad) => {
		await expect(splitItems(chunks(bad, 5), () => {})).rejects.toThrow();
	});
});

describe("reduceHospital", () => {
	it("keeps the listed rows and the asked codes, and counts the whole file", async () => {
		const r = await reduceHospital(chunks(text, 31), new Set(["27447", "c3"]));
		expect(r.items).toHaveLength(51);
		expect(r.items.slice(0, 50)).toEqual(doc.items.slice(0, 50));
		expect(r.items[50].code).toBe("27447");
		expect(r.totals).toEqual(priceTotals(doc as unknown as HospitalData));
		expect(r.totals).toEqual({
			items: 120,
			cpt: 12,
			payers: 7,
			newestChargeDate: "2025-03-01",
		});
		expect(r.hospital_name).toBe(doc.hospital_name);
	});
});

describe("loadHospital", () => {
	afterEach(() => vi.unstubAllGlobals());

	const big = JSON.stringify({
		...doc,
		pad: "x".repeat(STREAM_ABOVE_BYTES),
	});

	function env(body: string, etag = "e1") {
		const cancel = vi.fn(async () => {});
		const get = vi.fn(async () => ({
			size: body.length,
			etag,
			text: async () => body,
			body: Object.assign(new Response(body).body as ReadableStream, {
				cancel,
			}),
		}));
		return {
			cancel,
			env: {
				HL_MRF_PARSED: { get } as unknown as R2Bucket,
				ASSETS: {} as Fetcher,
			},
		};
	}
	const req = new Request("https://hospitalledger.com/hospital/420033");

	function stubCache() {
		const m = new Map<string, Response>();
		vi.stubGlobal("caches", {
			default: {
				match: async (k: Request) => m.get(k.url)?.clone(),
				put: async (k: Request, r: Response) => {
					m.set(k.url, r);
				},
			},
		});
		return m;
	}

	it("returns a small file whole", async () => {
		const r = await loadHospital(env(text).env, req, "420033");
		expect(r).toEqual(JSON.parse(text));
	});

	it("reduces a large file and memoises it by ETag and codes", async () => {
		const m = stubCache();
		const a = await loadHospital(env(big).env, req, "420033");
		expect(a?.items).toHaveLength(50);
		expect(a?.totals?.items).toBe(120);
		const again = env(big);
		expect(await loadHospital(again.env, req, "420033")).toEqual(a);
		expect(again.cancel).toHaveBeenCalled();
		await loadHospital(env(big, "e2").env, req, "420033");
		await loadHospital(env(big).env, req, "420033", new Set(["27447"]));
		expect(m.size).toBe(3);
	});

	it("streams a mid-size file only for callers that read several", async () => {
		stubCache();
		const mid = JSON.stringify({
			...doc,
			pad: "x".repeat(STREAM_ABOVE_BYTES_FANOUT),
		});
		const whole = await loadHospital(env(mid).env, req, "420033");
		expect(whole?.items).toHaveLength(120);
		const cut = await loadHospital(env(mid).env, req, "420033", new Set(["x"]));
		expect(cut?.items).toHaveLength(50);
	});

	it("never memoises a truncated file", async () => {
		const m = stubCache();
		const half = big.slice(0, -10);
		await expect(
			loadHospital(env(half).env, req, "420033"),
		).rejects.toThrow();
		expect(m.size).toBe(0);
	});

	/** A bucket holding the price file and whatever the loader stores. */
	function bucket(body: string, etag: string) {
		const source = { body, etag };
		const stored = new Map<string, { text: string; etag?: string }>();
		const api = {
			get: vi.fn(async (key: string) => {
				if (key === "prices/420033.json") {
					return env(source.body, source.etag).env.HL_MRF_PARSED.get(key);
				}
				const o = stored.get(key);
				if (!o) return null;
				return {
					customMetadata: { sourceEtag: o.etag },
					text: async () => o.text,
					body: { cancel: async () => {} },
				};
			}),
			put: vi.fn(
				async (
					key: string,
					value: string,
					o: { customMetadata: { sourceEtag: string } },
				) => {
					stored.set(key, { text: value, etag: o.customMetadata.sourceEtag });
				},
			),
		};
		const bindings = {
			HL_MRF_PARSED: api as unknown as R2Bucket,
			ASSETS: {} as Fetcher,
		};
		return { source, stored, api, env: bindings };
	}
	const KEY = priceSummaryKey("420033");

	it("serves another data centre the stored copy, identical to a parse", async () => {
		stubCache();
		const b = bucket(big, "e1");
		const parsed = await loadHospital(b.env, req, "420033");
		expect([...b.stored.keys()]).toEqual([KEY]);
		stubCache(); // a data centre that has never seen the page
		const again = await loadHospital(b.env, req, "420033");
		expect(JSON.stringify(again)).toBe(JSON.stringify(parsed));
		expect(b.api.put).toHaveBeenCalledTimes(1);
	});

	it("never serves a stored copy of an older price file", async () => {
		stubCache();
		const b = bucket(big, "e1");
		await loadHospital(b.env, req, "420033");
		b.source.body = big.replace('"gross":1000,', '"gross":4242,');
		b.source.etag = "e2";
		stubCache();
		const fresh = await loadHospital(b.env, req, "420033");
		expect(fresh?.items[0].gross).toBe(4242);
		expect(b.stored.get(KEY)?.etag).toBe("e2");
	});

	it("parses the price file when the stored copy is unreadable", async () => {
		stubCache();
		const b = bucket(big, "e1");
		b.stored.set(KEY, { text: "{broken", etag: "e1" });
		const r = await loadHospital(b.env, req, "420033");
		expect(r?.items[0].gross).toBe(1000);
		expect(JSON.parse(b.stored.get(KEY)?.text ?? "")).toEqual(r);
	});

	it("keeps per-question records out of R2, and stores nothing truncated", async () => {
		stubCache();
		const b = bucket(big, "e1");
		await loadHospital(b.env, req, "420033", new Set(["27447"]));
		b.source.body = big.slice(0, -10);
		b.source.etag = "e2";
		await expect(loadHospital(b.env, req, "420033")).rejects.toThrow();
		expect(b.api.put).not.toHaveBeenCalled();
	});

	it("pins the reduced record to PRICE_SUMMARY_VERSION", async () => {
		const r = await reduceHospital(chunks(text, 4096), new Set());
		const digest = await crypto.subtle.digest(
			"SHA-256",
			new TextEncoder().encode(JSON.stringify(r)),
		);
		const hex = [...new Uint8Array(digest).slice(0, 8)]
			.map((x) => x.toString(16).padStart(2, "0"))
			.join("");
		// A changed hash means stored copies are wrong: bump the version too.
		expect([PRICE_SUMMARY_VERSION, hex]).toEqual([1, "06e65b53479ad84a"]);
	});
});
