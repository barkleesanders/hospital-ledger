/**
 * Financial assistance (FAP) layer — loader, badge gate, state-law table.
 *
 * Reported terms are static assets under public/data/fap/<p>.json, built
 * offline by scripts/fap/build_fap.py from the cleaned pilot merged with
 * the Schedule H bulk ingest (pilot values win on conflict; Schedule H
 * fills criteria, links and AGB method). The badge gate reads the fairness
 * record already loaded for the page (owner layer, cost-report control
 * type, Schedule H EIN link) — there is no second ownership dataset.
 * The state-law table is bundled JSON (16 states, verified 2026-12-23).
 *
 * Badge rule (locked 2026-12-23): the federal 501(r) badge renders only
 * for a corroborated nonprofit — owner-matched AND control type
 * "Nonprofit" AND a Schedule H EIN link. Corroborated for-profit /
 * government requires owner-matched, that control type, and NO Schedule H
 * link (a link against a for-profit/government control type is a
 * conflicting signal). Other owner-matched hospitals are uncorroborated;
 * hospitals with no owner layer are unmatched and get no federal claim.
 * Absence of reported terms never renders as "no FAP".
 */

import type { FairnessRecord } from "./fairness";
import STATE_LAW from "./fap-state-law.json";

export type FapTerms = {
	/** null = no usable free-care threshold reported; the term is omitted. */
	free_fpg_pct: number | null;
	discount_fpg_pct: number | null;
	/**
	 * "reported": numeric discounted-care ceiling. "none": pilot-verified
	 * no separate discounted tier above free care. "not_reported": the
	 * filing gave no usable ceiling — distinct from "none", never zero.
	 */
	discount_tier: "reported" | "none" | "not_reported";
	tax_year: number | null;
	/** Schedule H filing tax-year end (enrichment filing for pilot rows). */
	tax_year_end: string | null;
	ein: string | null;
	facility: string | null;
	state: string | null;
	provenance: "policy_verified" | "pilot_schedule_h" | "schedule_h";
	/** Eligibility-criteria flags the filing reported (true indicators). */
	criteria: string[];
	agb_method: string | null;
	fap_url: string | null;
	application_url: string | null;
	summary_url: string | null;
	fap_site: string | null;
	propublica: string | null;
	schedule_h_object_id: string | null;
};

export type FapRecord = { terms: FapTerms };

export type FapMeta = {
	generated_at: string;
	universe: { hospitals: number };
	coverage: Record<
		string,
		{ hospitals?: number; match_rate_vs_universe?: number }
	>;
	badge_tiers?: Record<string, number>;
	terms_detail?: {
		records?: number;
		with_thresholds?: number;
		free_reported?: number;
		discount_reported?: number;
		none_tier?: number;
		criteria?: number;
		agb_method?: number;
		fap_links?: number;
		pilot_records?: number;
		schedule_h_only_records?: number;
	};
	layers?: Record<
		string,
		{ sources: { name: string; vintage: string; url: string }[] }
	>;
};

export type BadgeTier =
	| "corroborated_nonprofit"
	| "corroborated_for_profit"
	| "corroborated_government"
	| "uncorroborated"
	| "unmatched";

/** Same rule as scripts/fap/build_fap.py badge_tier(); keep the two in sync. */
export function badgeTier(record: FairnessRecord | null): BadgeTier {
	if (!record?.owner) return "unmatched";
	const control = (record.finance?.control ?? "").trim();
	const charity = Boolean(record.charity);
	if (control === "Nonprofit" && charity) return "corroborated_nonprofit";
	if (control === "For-profit" && !charity) return "corroborated_for_profit";
	if (control === "Government" && !charity) return "corroborated_government";
	return "uncorroborated";
}

export type StateLaw = {
	state: string;
	badge_copy: string;
	discount_ladder: string | null;
	charge_cap: string | null;
	scope_note: string;
	cite: string;
	source_url: string;
	verified_date: string;
	free_line_fpg_pct: number | null;
	discount_ceiling_fpg_pct: number | null;
	screening_duty: string;
	complaint_route: { name: string; phone: string | null; url: string | null };
	future_note: string | null;
	program_note: string | null;
};

const STATE_LAW_BY_CODE: Record<string, StateLaw> = Object.fromEntries(
	(STATE_LAW.states as StateLaw[]).map((s) => [s.state, s]),
);

export function stateLawFor(state: string | null | undefined): StateLaw | null {
	if (!state) return null;
	return STATE_LAW_BY_CODE[state.toUpperCase()] ?? null;
}

export const STATE_NAMES: Record<string, string> = {
	CA: "California",
	CO: "Colorado",
	CT: "Connecticut",
	IL: "Illinois",
	MD: "Maryland",
	ME: "Maine",
	MN: "Minnesota",
	NC: "North Carolina",
	NJ: "New Jersey",
	NV: "Nevada",
	NY: "New York",
	OR: "Oregon",
	RI: "Rhode Island",
	VA: "Virginia",
	VT: "Vermont",
	WA: "Washington",
};

type AssetEnv = { ASSETS?: Fetcher };

const SHARD_RE = /^[0-9A-Z]{2}$/;

async function assetJson<T>(
	env: AssetEnv,
	request: Request,
	pathname: string,
): Promise<T | null> {
	if (!env.ASSETS || typeof env.ASSETS.fetch !== "function") return null;
	try {
		const url = new URL(request.url);
		url.pathname = pathname;
		url.search = "";
		const resp = await env.ASSETS.fetch(url.toString());
		const ct = resp.headers.get("content-type") ?? "";
		if (!resp.ok || ct.includes("text/html")) return null;
		return (await resp.json()) as T;
	} catch {
		return null;
	}
}

/**
 * Reported terms + layer meta for a CCN. Terms is null when the hospital
 * has no merged pilot/Schedule H record (the badge/state layer still
 * renders); meta is null on any asset miss.
 */
export async function loadFap(
	env: AssetEnv,
	request: Request,
	ccn: string,
): Promise<{ terms: FapTerms | null; meta: FapMeta | null }> {
	const p = ccn.slice(0, 2);
	if (!SHARD_RE.test(p)) return { terms: null, meta: null };
	const [shard, meta] = await Promise.all([
		assetJson<Record<string, FapRecord>>(env, request, `/data/fap/${p}.json`),
		assetJson<FapMeta>(env, request, "/data/fap/meta.json"),
	]);
	return { terms: shard?.[ccn]?.terms ?? null, meta };
}
