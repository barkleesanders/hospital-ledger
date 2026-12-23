/**
 * GET /fairness-methodology — sources, vintages, coverage and rules for the
 * "Fairness & finances" section of hospital pages. Everything listed here is
 * read from public/data/fairness/meta.json, written by
 * scripts/fairness/build_fairness.py, so the page cannot drift from the data.
 */

import type { Context } from "hono";
import { Breadcrumbs } from "../components/Breadcrumbs";
import { Layout } from "../components/Layout";
import type { Env } from "../index";
import type { FapMeta } from "../lib/fap";
import { breadcrumbListNode, type Crumb, graphJsonLd, webPageNode } from "../lib/seo";

type Source = { name: string; vintage: string; url: string };
type Meta = {
	generated_at: string;
	universe: { hospitals: number };
	layers: Record<string, { sources: Source[]; verified_fields?: string[] }>;
	coverage: Record<
		string,
		{
			hospitals?: number;
			match_rate_vs_universe?: number;
			notices_on_cms_page?: number;
			notices_mapped?: number;
			hospitals_mapped_in_universe?: number;
		}
	>;
};

const LAYERS: { key: string; title: string; body: string }[] = [
	{
		key: "quality",
		title: "Quality and safety penalties",
		body: "The overall star rating CMS publishes on Care Compare (1 to 5; some hospitals are not rated), and whether Medicare cut the hospital's payments under the Hospital-Acquired Condition Reduction Program for the fiscal year shown.",
	},
	{
		key: "cmp",
		title: "Price-transparency fines",
		body: "Civil monetary penalties CMS imposed for breaking the price-transparency rule (45 CFR § 180), with the dollar amount copied from each CMS notice and a link to the notice itself. A notice is attached to a hospital only when its CMS Certification Number is printed in the notice or the notice's name and address match exactly one Medicare enrollment; ambiguous notices are left off rather than guessed.",
	},
	{
		key: "finance",
		title: "Finances from the Medicare cost report",
		body: "Each hospital files a Medicare cost report (Form 2552-10) every year. Operating margin is net income from patient care divided by net patient revenue. “List price vs. cost” is 1 ÷ the cost-to-charge ratio: how many dollars the hospital lists for every dollar of cost. Charity care, bad debt and uncompensated care are the hospital's own Worksheet S-10 figures, at cost. When a hospital filed more than one report in the year, the latest full-year report is used; a partial-year report is shown as filed and labeled. Reports with a partial year, under $1M of net patient revenue, a margin beyond ±100% or an implausible cost-to-charge ratio are kept on the hospital's page but left out of state medians. A field is published only if it matched the raw CMS HCRIS worksheet cells for at least 98% of the reports checked: every selected report present in the FY2023–FY2025 raw HCRIS files.",
	},
	{
		key: "drg",
		title: "Billed vs. paid for Medicare inpatient stays",
		body: "From CMS's Medicare Inpatient Hospitals by Provider and Service file: the discharge-weighted average of what the hospital billed (covered charges) divided by what was actually paid (Medicare plus patient cost-sharing), across every diagnosis group CMS publishes for the hospital. CMS suppresses groups with fewer than 11 stays.",
	},
	{
		key: "owner",
		title: "Ownership",
		body: "Organizational owners with an ownership interest listed on the hospital's Medicare enrollment, CMS's private-equity and REIT flags from the same file, and the home office named on Worksheet S-2 of the cost report.",
	},
	{
		key: "charity",
		title: "Nonprofit filings",
		body: "For nonprofit hospitals that list themselves as a facility on IRS Form 990 Schedule H, the filing organization's EIN and a link to its filings. A link is shown only when the facility address in the filing matches the hospital's CMS address (same state, and the same ZIP or street number) and only one organization claims the hospital in the latest tax year. The financial assistance policy and its income limits live in those filings and on the hospital's own site.",
	},
	{
		key: "nearby",
		title: "Community health centers nearby",
		body: "Permanent, active HRSA-funded health centers and look-alikes within 10 miles of the hospital, measured from the hospital's geocoded street address (or its ZIP code's center when the address could not be geocoded). Health centers are required to offer a sliding fee scale based on income.",
	},
];

const FAP_LAYERS: { key: string; title: string; body: string }[] = [
	{
		key: "badge",
		title: "Financial assistance: federal badge",
		body: "Federal 501(r) duties — a published financial assistance policy and plain-language summary, charges capped at amounts generally billed for eligible patients, at least 240 days after the first post-discharge bill to apply, and no extraordinary collections in the first 120 days — bind only 501(c)(3) hospital organizations, and federal law sets no income cutoff. The badge claims those duties only where nonprofit status is corroborated by three signals together: a Medicare ownership match, a cost-report control type of Nonprofit, and an IRS Form 990 Schedule H filing link. A for-profit or government badge likewise requires an ownership match and that control type with no Schedule H link; conflicting or missing signals render as unverified, and hospitals with no ownership match make no federal claim at all.",
	},
	{
		key: "state_law",
		title: "Financial assistance: state-law badges",
		body: "State badges cover 16 states whose hospital financial-assistance statutes were read in primary text and hand-encoded with the citation, scope, and complaint route shown on each hospital page. Tiered rules (for example a lower free-care line for rural hospitals) are shown as tier notes with their numbers; where a state sets no statewide income line, the badge says so instead of inventing one. A future duty is dated and labelled as future, and a program condition is never presented as a statute.",
	},
	{
		key: "terms",
		title: "Financial assistance: what the hospital reported",
		body: "For hospitals with a matched filing, the free-care and discounted-care income thresholds the hospital itself reported to the IRS on Form 990 Schedule H, shown with the filing tax year because Schedule H lags live policy at some hospitals. The dataset merges a cleaned, sample-verified pilot (437 hospitals; pilot values win where both sources cover a hospital) with a bulk Schedule H ingest matched from IRS TEOS filings to CMS Certification Numbers; as of the 2026-12-23 build, reported thresholds cover 2,681 hospitals in the price index. Eligibility criteria, policy, application and plain-language-summary links, and the amounts-generally-billed method are shown where the filing reported them; a missing or quarantined value is omitted, never estimated, and prose such as \u201cSee Part V\u201d in a URL field is never rendered as a link. \u201cNo separate discounted tier reported\u201d means the pilot verified free care with no discount tier above it — it is not a zero, and it is distinct from a filing that simply did not report a discounted-care ceiling. A hospital with no matched filing shows no reported thresholds, which does not mean it has no financial assistance policy — only tax-exempt hospital organizations file Schedule H. The hospital's current policy and determination control.",
	},
];

function pct(x: number | undefined) {
	return x === undefined ? "—" : `${(x * 100).toFixed(1)}%`;
}

export function fairnessMethodologyPage(url: string, meta: Meta | null, fapMeta: FapMeta | null = null) {
	const crumbs: Crumb[] = [
		{ name: "Home", path: "/" },
		{ name: "Fairness methodology", path: "/fairness-methodology" },
	];
	const jsonLd = graphJsonLd(
		webPageNode({ name: "Fairness & finances — sources and method", url, dateModified: meta?.generated_at }),
		breadcrumbListNode(crumbs),
	);
	const live = LAYERS.filter((l) => meta?.layers?.[l.key]);
	const fapLive = FAP_LAYERS.filter((l) => fapMeta?.layers?.[l.key]);
	const openpipeUses = [
		meta?.layers?.finance ? "to cross-check the cost-report figures" : "",
		meta?.layers?.charity ? "for the IRS Schedule H facility-to-hospital links" : "",
	].filter(Boolean);
	return (
		<Layout
			title="Fairness & finances: sources and method — Hospital Ledger"
			description="Where the quality, penalty, finance, ownership, nearby-clinic and financial-assistance figures on Hospital Ledger hospital pages come from: sources, vintages and coverage."
			url={url}
			jsonLd={jsonLd}
		>
			<main class="mx-auto max-w-3xl px-4 sm:px-6 py-10 sm:py-14">
				<Breadcrumbs items={crumbs} />
				<h1 class="mt-3 serif text-3xl sm:text-4xl tracking-tight leading-tight">
					Fairness &amp; finances: sources and method
				</h1>
				{meta ? (
					<p class="mt-4 text-zinc-400 text-sm">
						Built <span class="tab-num">{meta.generated_at.slice(0, 10)}</span> from free federal data,
						joined to the {meta.universe.hospitals.toLocaleString("en-US")} hospitals in the price index by
						CMS Certification Number. Prices on hospital pages are unaffected; a hospital without a match
						simply shows no section.
					</p>
				) : (
					<p class="mt-4 text-zinc-400 text-sm">The fairness dataset is not available right now.</p>
				)}
				{live.map((l) => {
					const m = meta?.layers[l.key];
					const c = meta?.coverage?.[l.key];
					return (
						<section class="mt-10" id={l.key}>
							<h2 class="text-xl font-semibold tracking-tight">{l.title}</h2>
							<p class="mt-3 text-zinc-300 leading-relaxed">{l.body}</p>
							{c ? (
								<p class="mt-2 text-sm text-zinc-400">
									{c.hospitals !== undefined
										? `Coverage: ${c.hospitals.toLocaleString("en-US")} hospitals (${pct(c.match_rate_vs_universe)} of the price index).`
										: `Coverage: ${c.notices_mapped} of ${c.notices_on_cms_page} CMS notices attached to ${c.hospitals_mapped_in_universe} hospitals in the price index.`}
								</p>
							) : null}
							<ul class="mt-3 space-y-1 text-sm">
								{m?.sources.map((s) => (
									<li>
										<a href={s.url} target="_blank" rel="noopener" class="text-emerald-300 hover:underline">
											{s.name}
										</a>{" "}
										<span class="text-zinc-400">· {s.vintage}</span>
									</li>
								))}
							</ul>
						</section>
					);
				})}
				{fapLive.map((l) => {
					const m = fapMeta?.layers?.[l.key];
					const c = fapMeta?.coverage?.[l.key];
					const tiers = l.key === "badge" ? fapMeta?.badge_tiers : undefined;
					const detail =
						l.key === "terms" ? fapMeta?.terms_detail : undefined;
					return (
						<section class="mt-10" id={`fap-${l.key}`}>
							<h2 class="text-xl font-semibold tracking-tight">{l.title}</h2>
							<p class="mt-3 text-zinc-300 leading-relaxed">{l.body}</p>
							{c?.hospitals !== undefined && fapMeta ? (
								<p class="mt-2 text-sm text-zinc-400">
									Coverage: {c.hospitals.toLocaleString("en-US")} hospitals (
									{pct(c.match_rate_vs_universe)} of the{" "}
									{fapMeta.universe.hospitals.toLocaleString("en-US")} hospitals in
									the price index), built {fapMeta.generated_at.slice(0, 10)}.
								</p>
							) : null}
							{tiers ? (
								<p class="mt-2 text-sm text-zinc-400">
									Badge tiers in that build: corroborated nonprofit{" "}
									{(tiers.corroborated_nonprofit ?? 0).toLocaleString("en-US")},
									corroborated for-profit{" "}
									{(tiers.corroborated_for_profit ?? 0).toLocaleString("en-US")},
									corroborated government{" "}
									{(tiers.corroborated_government ?? 0).toLocaleString("en-US")},
									uncorroborated {(tiers.uncorroborated ?? 0).toLocaleString("en-US")},
									ownership unmatched {(tiers.unmatched ?? 0).toLocaleString("en-US")}.
								</p>
							) : null}
							{detail ? (
								<p class="mt-2 text-sm text-zinc-400">
									Of those, {(detail.pilot_records ?? 0).toLocaleString("en-US")}{" "}
									come from the cleaned pilot and{" "}
									{(detail.schedule_h_only_records ?? 0).toLocaleString("en-US")}{" "}
									only from the Schedule H bulk ingest. Eligibility criteria are
									reported for {(detail.criteria ?? 0).toLocaleString("en-US")}{" "}
									hospitals, a policy link for{" "}
									{(detail.fap_links ?? 0).toLocaleString("en-US")}, and an
									amounts-generally-billed method for{" "}
									{(detail.agb_method ?? 0).toLocaleString("en-US")}.
								</p>
							) : null}
							<ul class="mt-3 space-y-1 text-sm">
								{m?.sources.map((s) => (
									<li>
										<a href={s.url} target="_blank" rel="noopener" class="text-emerald-300 hover:underline">
											{s.name}
										</a>{" "}
										<span class="text-zinc-400">· {s.vintage}</span>
									</li>
								))}
							</ul>
						</section>
					);
				})}

				<section class="mt-10" id="fap-apply">
					<h2 class="text-xl font-semibold tracking-tight">
						Financial assistance: how-to-apply guidance
					</h2>
					<p class="mt-3 text-zinc-300 leading-relaxed">
						Each hospital page turns the badge, state-law, and reported-terms
						layers above into step-by-step application guidance, a document
						list, a financial-counselor script, appeal steps, and a
						copy-paste prompt the patient can give an AI assistant. The
						variant is chosen from that hospital's own data only: a
						corroborated nonprofit with held thresholds shows those
						thresholds; an Oregon hospital with the encoded pre-bill
						screening duty leads with the screening question (thresholds
						only where also held); every other hospital gets clearly
						labelled general how-to-ask guidance that claims no threshold,
						badge, deadline right, or state right for that hospital. The
						prompt is generated from the same held terms, links, and
						encoded state right shown on the page — a value Hospital Ledger
						does not hold is written as not held, never estimated — and the
						patient's own bill date, household income, household size, and
						insurance status stay as bracketed placeholders for the patient
						to fill in. Policies change, and the hospital's determination
						controls; the guidance is general information, not legal or
						financial advice.
					</p>
				</section>
				<section class="mt-10">
					<h2 class="text-xl font-semibold tracking-tight">Credits</h2>
					<p class="mt-3 text-zinc-300 leading-relaxed">
						Source data: the federal agencies named above (U.S. government works, public domain).
						{openpipeUses.length
							? ` Openpipe Health's open hospital tables (MIT license) were used ${openpipeUses.join(" and ")}.`
							: ""}{" "}
						Hospital Ledger writes its own labels; none of these figures is a rating of care.
					</p>
				</section>
			</main>
		</Layout>
	);
}

export async function fairnessMethodologyPageHandler(c: Context<Env>): Promise<Response> {
	async function assetMeta<T>(pathname: string): Promise<T | null> {
		try {
			if (c.env.ASSETS && typeof c.env.ASSETS.fetch === "function") {
				const u = new URL(c.req.url);
				u.pathname = pathname;
				u.search = "";
				const r = await c.env.ASSETS.fetch(u.toString());
				if (r.ok && !(r.headers.get("content-type") ?? "").includes("text/html")) return (await r.json()) as T;
			}
		} catch {
			return null;
		}
		return null;
	}
	const [meta, fapMeta] = await Promise.all([
		assetMeta<Meta>("/data/fairness/meta.json"),
		assetMeta<FapMeta>("/data/fap/meta.json"),
	]);
	return c.html(fairnessMethodologyPage("https://hospitalledger.com/fairness-methodology", meta, fapMeta), 200, {
		"cache-control": "public, max-age=300",
		"x-hl-template": "fairness-methodology-ssr",
	});
}
