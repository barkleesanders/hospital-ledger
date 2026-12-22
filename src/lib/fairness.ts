/**
 * Fairness & finances layer — loader.
 *
 * Built offline by scripts/fairness/build_fairness.py from federal primary
 * sources (CMS, HRSA, IRS) and bundled as static assets under
 * public/data/fairness/<p>.json, where <p> is the first two characters of the
 * CCN. Nothing here touches R2 or the price data: when a shard or a record is
 * missing, the hospital page renders exactly as it did before this layer.
 */

export type CmpAction = {
	date: string;
	effective: string;
	amount: number | null;
	status: "imposed" | "resolved";
	under_review: boolean;
	notice: string;
};

export type FairnessRecord = {
	state?: string;
	quality?: {
		star?: number | null;
		type?: string | null;
		hac_fy?: number;
		hac_penalty?: boolean | null;
	};
	cmp?: CmpAction[];
	finance?: {
		rpt: string;
		fy_end: string;
		days: number;
		partial: boolean;
		beds?: number | null;
		control?: string | null;
		control_detail?: string | null;
		npr?: number | null;
		op_margin?: number;
		net_income?: number | null;
		total_costs?: number | null;
		ccr?: number;
		markup?: number;
		charity_cost?: number | null;
		charity_pct?: number;
		bad_debt?: number | null;
		uncomp_cost?: number | null;
		quarantine?: string[];
	};
	drg?: {
		year: number;
		discharges: number;
		drg_count: number;
		charge_to_payment: number;
		top: { drg: string; desc: string; n: number; charge: number; paid: number }[];
	};
	owner?: {
		owners_listed: number;
		private_equity: boolean;
		reit: boolean;
		top_orgs: { name: string; pct: number | null }[];
		system?: string;
	};
	nearby?: {
		precision: "address" | "zip";
		radius_mi: number;
		count_in_radius: number;
		sites: {
			name: string;
			org: string;
			addr: string;
			phone: string | null;
			web: string | null;
			mi: number;
			lookalike: boolean;
		}[];
	};
	charity?: {
		ein: string;
		filer: string | null;
		tax_year: number | null;
		facility?: string | null;
		propublica: string;
	};
};

export type FairnessMeta = {
	generated_at: string;
	state_medians: Record<
		string,
		{
			op_margin?: number | null;
			markup?: number | null;
			charity_pct?: number | null;
			charge_to_payment?: number | null;
		}
	>;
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

/** The fairness record for a CCN, or null (no record, no shard, or any error). */
export async function loadFairness(
	env: AssetEnv,
	request: Request,
	ccn: string,
): Promise<{ record: FairnessRecord; meta: FairnessMeta | null } | null> {
	const p = ccn.slice(0, 2);
	if (!SHARD_RE.test(p)) return null;
	const shard = await assetJson<Record<string, FairnessRecord>>(
		env,
		request,
		`/data/fairness/${p}.json`,
	);
	const record = shard?.[ccn];
	if (!record) return null;
	const meta = await assetJson<FairnessMeta>(
		env,
		request,
		"/data/fairness/meta.json",
	);
	return { record, meta };
}
