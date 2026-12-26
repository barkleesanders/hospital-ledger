/**
 * Server-side data loaders. SSR pages read R2 first, fall through to ASSETS,
 * then return null (route layer renders the 404 panel).
 */

import { reduceHospital } from "./price-stream";
import { dropWithheld, withheld } from "./published";
import { getR2, readR2Json } from "./r2";

/**
 * Price files above this are read as a stream (src/lib/price-stream.ts).
 * A whole parse takes about 3x the file size in memory and streaming takes 2-3x
 * the CPU (measured 2026-12-26), so one file is parsed whole up to 24 MB, and
 * only up to 8 MB when a caller reads several at once (it passes `codes`).
 */
export const STREAM_ABOVE_BYTES = 24 * 1024 * 1024;
export const STREAM_ABOVE_BYTES_FANOUT = 8 * 1024 * 1024;

export type PriceTotals = {
	items: number;
	/** Rows typed CPT or HCPCS. */
	cpt: number;
	payers: number;
	newestChargeDate: string | null;
};

export type ProcedureStats = {
	hospital_count: number;
	cash_p50: number | null;
	cash_min: number | null;
	cash_max: number | null;
	gross_p50: number | null;
	flagged_low?: number;
	flagged_high?: number;
};

export type ProcedurePayer = { slug?: string; display?: string; rate?: number };

export type ProcedureHospital = {
	ccn: string;
	name: string;
	state: string;
	city?: string;
	gross: number | null;
	cash: number | null;
	min: number | null;
	max: number | null;
	payer_count?: number;
	payers?: ProcedurePayer[];
	quality?: "normal" | "low_outlier" | "high_outlier";
};

export type ProcedureData = {
	code: string;
	desc: string;
	type: string;
	stats: ProcedureStats;
	hospitals: ProcedureHospital[];
};

export type PayerData = {
	payer: {
		slug: string;
		display: string;
		category?: string;
		hospital_count?: number;
		raw_aliases?: string[];
		median_rate?: number | null;
		min_rate?: number | null;
		max_rate?: number | null;
	};
	hospital_count?: number;
	hospitals: Array<{
		ccn: string;
		name: string;
		state: string;
		city?: string;
		n_items_with_payer?: number;
		median_rate?: number | null;
		compliance_grade?: string | null;
		compliance_score?: number | null;
	}>;
};

export type HospitalItem = {
	code: string;
	type?: string;
	desc?: string;
	gross: number | null;
	cash: number | null;
	min: number | null;
	max: number | null;
	pc?: number;
	gross_charge_source?: {
		effective_date: string;
		header: string;
		column_1based: number;
	};
	payers?: Array<{ p: string; r: number | null }>;
};

export type HospitalData = {
	ccn: string;
	hospital_name: string;
	source_url?: string;
	format?: string;
	/** When Hospital Ledger retrieved the source file (ISO timestamp). */
	fetched_at?: string;
	/** Last-updated date declared inside the source file itself, when the
	 * file carries one (e.g. the CMS template's last_updated_on). */
	source_updated?: string;
	n_slim?: number;
	compliance?: {
		score?: number | null;
		grade?: string | null;
		elements?: Record<string, boolean>;
	};
	items: HospitalItem[];
	/** Set when `items` was cut down from a large file; see priceTotals(). */
	totals?: PriceTotals;
};

export type Bindings = {
	HL_MRF_PARSED: R2Bucket;
	ASSETS: Fetcher;
};

async function fetchAssetJson<T>(
	env: Bindings,
	request: Request,
	pathname: string,
): Promise<T | null> {
	if (!env.ASSETS || typeof env.ASSETS.fetch !== "function") return null;
	const url = new URL(request.url);
	url.pathname = pathname;
	url.search = "";
	const resp = await env.ASSETS.fetch(url.toString());
	const ct = resp.headers.get("content-type") ?? "";
	if (resp.status === 404 || ct.includes("text/html")) return null;
	try {
		return (await resp.json()) as T;
	} catch {
		return null;
	}
}

export async function loadProcedure(
	env: Bindings,
	request: Request,
	code: string,
): Promise<ProcedureData | null> {
	const upper = code.toUpperCase();
	const r2 = await readR2Json<ProcedureData>(
		env.HL_MRF_PARSED,
		`aggregates/cpt-detail/${upper}.json`,
	);
	if (r2) {
		await dropWithheld(env.HL_MRF_PARSED, r2);
		return r2;
	}
	return await fetchAssetJson<ProcedureData>(
		env,
		request,
		`/data/cpt-detail/${upper}.json`,
	);
}

export async function loadPayer(
	env: Bindings,
	request: Request,
	slug: string,
): Promise<PayerData | null> {
	const lower = slug.toLowerCase();
	const r2 = await readR2Json<PayerData>(
		env.HL_MRF_PARSED,
		`aggregates/payer/${lower}.json`,
	);
	if (r2) {
		await dropWithheld(env.HL_MRF_PARSED, r2);
		return r2;
	}
	return await fetchAssetJson<PayerData>(
		env,
		request,
		`/data/payer/${lower}.json`,
	);
}

type SummaryCache = Pick<Cache, "match" | "put">;

/**
 * Names the reduced shape; bump it when reduceHospital's output changes
 * (price-stream.test.ts pins the output to this number).
 */
export const PRICE_SUMMARY_VERSION = 1;

/**
 * The stored copy shared by every data centre: one object per hospital,
 * overwritten when the price file changes, served only while its recorded ETag
 * is the price file's current ETag.
 */
export const priceSummaryKey = (ccn: string) =>
	`derived/price-summary/v${PRICE_SUMMARY_VERSION}/${ccn}.json`;

async function readStoredSummary(
	bucket: R2Bucket,
	ccn: string,
	etag: string,
): Promise<HospitalData | null> {
	try {
		const stored = await bucket.get(priceSummaryKey(ccn));
		if (!stored) return null;
		if (stored.customMetadata?.sourceEtag !== etag) {
			await stored.body.cancel();
			return null;
		}
		return JSON.parse(await stored.text()) as HospitalData;
	} catch {
		return null; // only a shortcut: the price file is still there to read
	}
}

/**
 * A large file's reduced record, memoised under the price file's ETag, so a
 * republished file is read again. Two layers: this data centre's cache, then
 * (for the page's own record, not per-question `codes`) a copy in R2, without
 * which every data centre re-parses the whole file (measured 2026-12-26:
 * 420033, 121 MB, 2.6-7.8 s).
 */
async function loadLarge(
	bucket: R2Bucket,
	obj: R2ObjectBody,
	ccn: string,
	codes: ReadonlySet<string>,
): Promise<HospitalData | null> {
	const cache = (globalThis as { caches?: { default?: SummaryCache } }).caches
		?.default;
	const key = new Request(
		`https://hospitalledger.com/__hl/price-summary/v${PRICE_SUMMARY_VERSION}/${ccn}?etag=${encodeURIComponent(obj.etag)}&codes=${encodeURIComponent([...codes].sort().join(","))}`,
	);
	const started = Date.now();
	const log = (source: "cache" | "r2" | "parsed") =>
		console.log({
			event: "price_summary",
			ccn,
			source,
			ms: Date.now() - started,
		});
	const hit = await cache?.match(key).catch(() => undefined);
	if (hit) {
		log("cache");
		await obj.body.cancel();
		return (await hit.json()) as HospitalData;
	}
	const shared = codes.size === 0;
	let data = shared ? await readStoredSummary(bucket, ccn, obj.etag) : null;
	if (data) {
		await obj.body.cancel();
		log("r2");
	} else {
		try {
			data = await reduceHospital(
				obj.body.pipeThrough(new TextDecoderStream()),
				codes,
			);
		} catch (error) {
			// Same outcome as unparseable JSON on the small-file path: not found.
			if (!(error instanceof SyntaxError)) throw error;
			return null;
		}
		log("parsed");
		if (shared) {
			try {
				await bucket.put(priceSummaryKey(ccn), JSON.stringify(data), {
					httpMetadata: { contentType: "application/json" },
					customMetadata: { sourceEtag: obj.etag },
				});
			} catch {
				/* the page is already built; the next cold read stores it */
			}
		}
	}
	await cache
		?.put(
			key,
			new Response(JSON.stringify(data), {
				headers: {
					"content-type": "application/json",
					"cache-control": "public, max-age=86400",
				},
			}),
		)
		.catch(() => {});
	return data;
}

/**
 * `codes` names the procedure codes the caller looks up in `items`; a large
 * file's record keeps only those rows and the first ones the page lists.
 */
export async function loadHospital(
	env: Bindings,
	request: Request,
	ccn: string,
	codes: ReadonlySet<string> = new Set(),
): Promise<HospitalData | null> {
	const obj = await getR2(env.HL_MRF_PARSED, `prices/${ccn}.json`);
	const hidden = async () =>
		(await withheld(env.HL_MRF_PARSED, [ccn])).size > 0;
	// Asked only once there is a record to show: a made-up id costs one read.
	if (obj && (await hidden())) {
		await obj.body?.cancel();
		return null;
	}
	const limit = codes.size ? STREAM_ABOVE_BYTES_FANOUT : STREAM_ABOVE_BYTES;
	if (obj && obj.size > limit) {
		const large = await loadLarge(env.HL_MRF_PARSED, obj, ccn, codes);
		if (large) return large;
	} else if (obj) {
		// A failed read throws; only unparseable JSON falls back.
		const text = await obj.text();
		try {
			return JSON.parse(text) as HospitalData;
		} catch {
			/* fall through to the bundled copy */
		}
	}
	const bundled = await fetchAssetJson<HospitalData>(
		env,
		request,
		`/data/prices/${ccn}.json`,
	);
	return bundled && !(await hidden()) ? bundled : null;
}
