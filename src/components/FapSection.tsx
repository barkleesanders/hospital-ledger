/**
 * "Financial assistance" on the hospital page: what law requires (federal
 * 501(r) badge gated on corroborated nonprofit status, plus the state-law
 * badge where encoded) kept visually distinct from what this hospital
 * reported (merged pilot + Schedule H terms, tax-year dated). Absence of
 * reported terms never renders as "no FAP"; unmatched ownership gets no federal
 * claim. Sources and coverage: /fairness-methodology.
 */

import type { FairnessRecord } from "../lib/fairness";
import {
	type BadgeTier,
	badgeTier,
	type FapMeta,
	type FapTerms,
	STATE_NAMES,
	type StateLaw,
	stateLawFor,
} from "../lib/fap";

const FEDERAL_NONPROFIT_COPY =
	"Federal law does not set an income cutoff. As a nonprofit hospital, it must publish its financial assistance policy and a plain-language summary, cap eligible patients at amounts generally billed to insured patients, and give you at least 240 days after the first post-discharge bill to apply, with extraordinary collections barred for at least the first 120 days and 30 days' written notice before they can start. Ask for the summary and application in writing.";

const FEDERAL_NOT_APPLICABLE_COPY =
	"Federal 501(r) financial-assistance rules do not apply to for-profit or government hospitals. State law or the hospital's own policy may still require discounts or screening, so ask for the written policy and check the state badge.";

const TIER_BADGE: Record<BadgeTier, { label: string; tone: string }> = {
	corroborated_nonprofit: {
		label: "Nonprofit hospital — federal financial-assistance rules apply",
		tone: "border-emerald-900/60 bg-emerald-950/20 text-emerald-200",
	},
	corroborated_for_profit: {
		label: "For-profit hospital — federal 501(r) rules do not apply",
		tone: "border-zinc-700 bg-zinc-900/60 text-zinc-200",
	},
	corroborated_government: {
		label: "Government hospital — federal 501(r) rules do not apply",
		tone: "border-zinc-700 bg-zinc-900/60 text-zinc-200",
	},
	uncorroborated: {
		label: "Federal financial-assistance status unverified",
		tone: "border-amber-900/60 bg-amber-950/20 text-amber-200",
	},
	unmatched: {
		label: "Ownership unverified",
		tone: "border-amber-900/60 bg-amber-950/20 text-amber-200",
	},
};

function FederalBlock(props: { tier: BadgeTier }) {
	const badge = TIER_BADGE[props.tier];
	return (
		<div>
			<div
				class={`inline-block rounded-full border px-3 py-1 text-xs font-medium ${badge.tone}`}
			>
				{badge.label}
			</div>
			{props.tier === "corroborated_nonprofit" ? (
				<p class="mt-2 text-sm text-zinc-300 leading-relaxed">
					{FEDERAL_NONPROFIT_COPY}
				</p>
			) : props.tier === "corroborated_for_profit" ||
				props.tier === "corroborated_government" ? (
				<p class="mt-2 text-sm text-zinc-300 leading-relaxed">
					{FEDERAL_NOT_APPLICABLE_COPY}
				</p>
			) : props.tier === "uncorroborated" ? (
				<p class="mt-2 text-sm text-zinc-300 leading-relaxed">
					Our ownership and control signals for this hospital do not corroborate
					nonprofit tax-exempt status, so we do not claim federal 501(r) duties
					here. The hospital may still be nonprofit, and it may have its own
					financial assistance policy either way — ask for the written policy
					and plain-language summary.
				</p>
			) : (
				<p class="mt-2 text-sm text-zinc-300 leading-relaxed">
					We could not match this hospital to Medicare ownership records, so we
					make no federal financial-assistance claim here. Ask the hospital for
					its written financial assistance policy and plain-language summary.
				</p>
			)}
		</div>
	);
}

function StateBlock(props: { law: StateLaw }) {
	const law = props.law;
	const name = STATE_NAMES[law.state] ?? law.state;
	return (
		<div class="mt-4 border-t border-zinc-800 pt-4">
			<div class="text-xs uppercase tracking-wider text-zinc-400">
				{law.program_note
					? `${name} — no state income-line statute; program condition below`
					: `${name} law`}
			</div>
			<p class="mt-2 text-sm text-zinc-300 leading-relaxed">{law.badge_copy}</p>
			{law.discount_ladder ? (
				<p class="mt-2 text-sm text-zinc-400 leading-relaxed">
					{law.discount_ladder}
				</p>
			) : null}
			{law.charge_cap ? (
				<p class="mt-2 text-sm text-zinc-400 leading-relaxed">
					Charge limit: {law.charge_cap}
				</p>
			) : null}
			{law.program_note ? (
				<p class="mt-2 text-sm text-amber-200 leading-relaxed">
					{law.program_note}
				</p>
			) : null}
			{law.future_note ? (
				<p class="mt-2 text-sm text-amber-200 leading-relaxed">
					{law.future_note}
				</p>
			) : null}
			<p class="mt-2 text-xs text-zinc-400 leading-relaxed">
				Who this covers: {law.scope_note}{" "}
				<a
					href={law.source_url}
					target="_blank"
					rel="noopener"
					class="text-emerald-300 hover:underline"
				>
					{law.cite} ↗
				</a>{" "}
				· verified {law.verified_date}
			</p>
		</div>
	);
}

const CRITERIA_LABELS: Record<string, string> = {
	family_income: "family income",
	asset_level: "asset level",
	medical_indigency: "medical indigency",
	insurance_status: "insurance status",
	underinsurance_status: "underinsurance status",
	residency: "residency",
};

const AGB_LABELS: Record<string, string> = {
	look_back_medicare_private:
		"look-back method using Medicare and private-insurer amounts",
	look_back_medicaid_medicare_private:
		"look-back method using Medicare, Medicaid and private-insurer amounts",
	look_back_medicare: "look-back method using Medicare amounts",
	prospective_medicare_medicaid:
		"prospective method using Medicare and Medicaid amounts",
	prospective_medicare: "prospective method using Medicare amounts",
};

function TermsBlock(props: { terms: FapTerms | null; meta: FapMeta | null }) {
	const terms = props.terms;
	const coverage = props.meta?.coverage?.terms?.hospitals;
	const built = props.meta?.generated_at?.slice(0, 10);
	// Dedupe links: filings often repeat one URL for policy, application
	// and summary; render each distinct URL once, with its first label.
	const links: { href: string; label: string }[] = [];
	if (terms) {
		const candidates: [string | null, string][] = [
			[terms.fap_url, "Financial assistance policy"],
			[terms.application_url, "Application"],
			[terms.summary_url, "Plain-language summary"],
			[terms.fap_site, "Hospital financial assistance site"],
			[terms.propublica, "IRS filing"],
		];
		for (const [href, label] of candidates) {
			if (href && !links.some((l) => l.href === href)) {
				links.push({ href, label });
			}
		}
	}
	const criteria = (terms?.criteria ?? [])
		.map((c) => CRITERIA_LABELS[c])
		.filter(Boolean);
	const agb = terms?.agb_method ? AGB_LABELS[terms.agb_method] : null;
	const enriched =
		terms !== null &&
		terms.provenance !== "schedule_h" &&
		terms.tax_year_end !== null &&
		(criteria.length > 0 || agb !== null || terms.fap_url !== null);
	return (
		<div class="rounded-lg border border-amber-900/50 bg-amber-950/10 p-4">
			<div class="text-xs uppercase tracking-wider text-amber-300">
				What this hospital reported
			</div>
			{terms ? (
				<>
					<p class="mt-2 text-sm text-zinc-200 leading-relaxed">
						{terms.provenance === "policy_verified" ? (
							<>
								Verified against the hospital's published financial assistance
								policy on 2026-12-23:{" "}
							</>
						) : terms.provenance === "pilot_schedule_h" ? (
							<>
								As reported to the IRS on Form 990 Schedule H (tax year{" "}
								{terms.tax_year}):{" "}
							</>
						) : (
							<>
								As reported to the IRS on Form 990 Schedule H (tax year ending{" "}
								{terms.tax_year_end}):{" "}
							</>
						)}
						{terms.free_fpg_pct !== null ? (
							<>
								free care at or below <strong>{terms.free_fpg_pct}%</strong> of
								the federal poverty guidelines
							</>
						) : terms.discount_fpg_pct !== null ? (
							<>no free-care threshold was reported in that filing</>
						) : (
							<>that filing did not report income thresholds we could verify</>
						)}
						{terms.discount_tier === "none" ? (
							<>; no separate discounted tier reported above that threshold.</>
						) : terms.discount_fpg_pct !== null &&
							terms.free_fpg_pct !== null &&
							terms.discount_fpg_pct === terms.free_fpg_pct ? (
							<>
								; discounted care reported up to the same{" "}
								{terms.discount_fpg_pct}% threshold, with no tier above free
								care in that filing.
							</>
						) : terms.discount_fpg_pct !== null ? (
							<>
								; discounted care up to{" "}
								<strong>{terms.discount_fpg_pct}%</strong>.
							</>
						) : terms.free_fpg_pct !== null ? (
							<>; discounted-care ceiling not reported in that filing.</>
						) : (
							<>.</>
						)}
					</p>
					{criteria.length > 0 ? (
						<p class="mt-2 text-sm text-zinc-300 leading-relaxed">
							Eligibility criteria reported in that filing:{" "}
							{criteria.join(", ")}.
						</p>
					) : null}
					{agb ? (
						<p class="mt-2 text-sm text-zinc-300 leading-relaxed">
							Amounts generally billed (AGB) method reported: {agb}.
						</p>
					) : null}
					<p class="mt-2 text-xs text-zinc-400 leading-relaxed">
						Income limits are the hospital's own policy as filed for that tax
						year — the current policy may differ.
						{enriched ? (
							<>
								{" "}
								Criteria, links and AGB method are from the hospital's Schedule
								H filing for the tax year ending {terms.tax_year_end}.
							</>
						) : null}
						{links.map((l) => (
							<>
								{" "}
								<a
									href={l.href}
									target="_blank"
									rel="noopener nofollow"
									class="text-emerald-300 hover:underline"
								>
									{l.label} ↗
								</a>
							</>
						))}
					</p>
				</>
			) : (
				<p class="mt-2 text-sm text-zinc-300 leading-relaxed">
					No hospital-reported income thresholds in our current dataset for this
					hospital. That does not mean the hospital has no financial assistance
					policy — ask for its written policy and plain-language summary.
				</p>
			)}
			{coverage && built ? (
				<p class="mt-2 text-xs text-zinc-400">
					Reported-terms dataset: thresholds for{" "}
					{coverage.toLocaleString("en-US")} hospitals, built {built}. Method
					and coverage on the{" "}
					<a
						href="/fairness-methodology"
						class="text-emerald-300 hover:underline"
					>
						methodology page
					</a>
					.
				</p>
			) : null}
		</div>
	);
}

function ComplaintBlock(props: { tier: BadgeTier; law: StateLaw | null }) {
	const route = props.law?.complaint_route;
	return (
		<div class="mt-3 text-sm text-zinc-400 leading-relaxed">
			<div class="text-xs uppercase tracking-wider text-zinc-400">
				If the hospital gets it wrong
			</div>
			<ol class="mt-2 list-decimal space-y-1 pl-5">
				<li>
					Apply or appeal to the hospital first, in writing, and keep the
					screening result, denial letter, and policy version in force at first
					billing. That is the step that can directly correct the bill.
				</li>
				{route ? (
					<li>
						State route:{" "}
						{route.url ? (
							<a
								href={route.url}
								target="_blank"
								rel="noopener"
								class="text-emerald-300 hover:underline"
							>
								{route.name} ↗
							</a>
						) : (
							route.name
						)}
						{route.phone ? <> · {route.phone}</> : null}
					</li>
				) : null}
				{props.tier === "corroborated_nonprofit" ? (
					<li>
						IRS Form 13909 (Tax-Exempt Organization Complaint (Referral) Form)
						reports possible 501(r) noncompliance by a nonprofit hospital. It is
						a pattern and exemption lever, not a bill-correction channel: the
						IRS cannot advise you of action taken, and filing does not guarantee
						a bill reduction or assistance approval.
					</li>
				) : null}
			</ol>
		</div>
	);
}

export function FapSection(props: {
	record: FairnessRecord | null;
	terms: FapTerms | null;
	meta: FapMeta | null;
	stateCode: string | null;
}) {
	const tier = badgeTier(props.record);
	const law = stateLawFor(
		props.record?.state ?? props.stateCode ?? props.terms?.state,
	);
	return (
		<section id="financial-assistance" class="mb-8">
			<div class="flex items-baseline justify-between gap-2 mb-3">
				<h2 class="text-lg font-semibold">Financial assistance</h2>
				<a
					href="/fairness-methodology"
					class="text-xs text-emerald-300 hover:underline"
				>
					Sources &amp; method
				</a>
			</div>
			<div class="rounded-lg border border-emerald-900/60 bg-emerald-950/10 p-4 mb-3">
				<div class="text-xs uppercase tracking-wider text-emerald-300 mb-3">
					What law requires
				</div>
				<FederalBlock tier={tier} />
				{law ? <StateBlock law={law} /> : null}
			</div>
			<TermsBlock terms={props.terms} meta={props.meta} />
			<ComplaintBlock tier={tier} law={law} />
			<p class="mt-3 text-xs text-zinc-400 leading-relaxed">
				Policies change, and the hospital's determination controls — verify with
				the hospital's financial counselor before relying on this page. Where
				federal 501(r) rules apply, the application window runs at least 240
				days after the first post-discharge bill. This section is information
				about assistance rules, not legal advice.
			</p>
		</section>
	);
}
