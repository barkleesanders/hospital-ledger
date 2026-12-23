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
import {
	buildApplyPrompt,
	complaintRouteText,
	hasHeldThresholds,
	selectApplyVariant,
} from "../lib/fap-apply";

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

function ApplyBlock(props: {
	hospitalName: string;
	tier: BadgeTier;
	terms: FapTerms | null;
	law: StateLaw | null;
}) {
	const { hospitalName, tier, terms, law } = props;
	const variant = selectApplyVariant({ tier, terms, law });
	const nonprofit = tier === "corroborated_nonprofit";
	const oregon = variant === "oregon_screening";
	const held = hasHeldThresholds(terms);
	const links: { href: string; label: string }[] = [];
	if (terms) {
		const candidates: [string | null, string][] = [
			[terms.fap_url, "Full Financial Assistance Policy"],
			[terms.application_url, "Application form"],
			[terms.summary_url, "Plain-language summary"],
			[terms.fap_site, "Hospital financial assistance site"],
		];
		for (const [href, label] of candidates) {
			if (href && !links.some((l) => l.href === href)) {
				links.push({ href, label });
			}
		}
	}
	return (
		<div class="mt-3 min-w-0 max-w-full break-words rounded-lg border border-emerald-900/60 bg-emerald-950/10 p-4 [overflow-wrap:anywhere]">
			<div class="text-xs uppercase tracking-wider text-emerald-300">
				How to apply
			</div>
			<h3 class="mt-2 text-base font-semibold text-zinc-100">
				How to apply for financial assistance at {hospitalName}
			</h3>
			{variant === "nonprofit_terms" ? (
				<p class="mt-2 text-sm text-zinc-300 leading-relaxed">
					{hospitalName} is a nonprofit hospital with a written Financial
					Assistance Policy. As verified by Hospital Ledger:
					{terms?.free_fpg_pct !== null && terms?.free_fpg_pct !== undefined ? (
						<>
							{" "}
							free care may be available at or below{" "}
							<strong>{terms.free_fpg_pct}% FPG</strong> (household income as a
							percentage of the Federal Poverty Guidelines, based on household
							size)
						</>
					) : null}
					{terms?.discount_fpg_pct !== null &&
					terms?.discount_fpg_pct !== undefined &&
					terms.discount_fpg_pct !== terms.free_fpg_pct ? (
						<>
							; discounted care may be available at or below{" "}
							<strong>{terms.discount_fpg_pct}% FPG</strong>
						</>
					) : terms?.discount_tier === "none" ? (
						<>; no separate discounted tier above free care was reported</>
					) : null}
					. You usually have <strong>240 days from your first bill</strong> to
					apply. Ask before you pay, apply in writing, and keep copies of
					everything.
				</p>
			) : oregon ? (
				<p class="mt-2 text-sm text-zinc-300 leading-relaxed">
					Oregon law requires hospitals to screen certain patients for financial
					assistance before billing them — you may not have to find the program
					on your own. <strong>Ask this first:</strong> "Was I screened for
					financial assistance before I was billed?" If the answer is no, say:
					"Please screen me now, pause billing and collections while you do, and
					note in my account that I asked." Write down the name of the person
					you spoke with and what they said.
					{held ? (
						<>
							{" "}
							As held by Hospital Ledger for {hospitalName}:
							{terms?.free_fpg_pct !== null &&
							terms?.free_fpg_pct !== undefined ? (
								<>
									{" "}
									free care may be available at or below{" "}
									<strong>{terms.free_fpg_pct}% FPG</strong>
								</>
							) : null}
							{terms?.discount_fpg_pct !== null &&
							terms?.discount_fpg_pct !== undefined &&
							terms.discount_fpg_pct !== terms.free_fpg_pct ? (
								<>
									, and discounted care at or below{" "}
									<strong>{terms.discount_fpg_pct}% FPG</strong>
								</>
							) : null}
							, based on household size and income.
						</>
					) : (
						<>
							{" "}
							Hospital Ledger does not hold verified free-care or discount
							thresholds for {hospitalName}, so no threshold is shown here — ask
							the hospital for its income limits in writing.
						</>
					)}
				</p>
			) : (
				<p class="mt-2 text-sm text-zinc-300 leading-relaxed">
					<strong>General guidance — how to ask.</strong>{" "}
					{held
						? `Reported terms for ${hospitalName} are shown above, but Hospital Ledger has not corroborated a federal financial-assistance badge for this hospital, so the steps below teach you how to ask rather than asserting a deadline or state right.`
						: `Hospital Ledger does not hold verified financial-assistance terms for ${hospitalName}, so we can't show you a free-care or discount threshold for this hospital. That does not mean help is unavailable: many for-profit and government hospitals offer charity care, hardship discounts, or payment plans even when they are not required to publish the same policy as a nonprofit hospital. You will need to ask the hospital directly — here is how.`}
				</p>
			)}
			{law ? (
				<p class="mt-2 text-sm text-zinc-400 leading-relaxed">
					State right that may apply: see the{" "}
					{STATE_NAMES[law.state] ?? law.state} badge above ({law.cite}).
				</p>
			) : null}
			<div class="mt-3 text-sm text-zinc-300 leading-relaxed">
				<div class="font-medium text-zinc-100">
					Read the policy before you apply
				</div>
				{links.length > 0 ? (
					<ul class="mt-1 list-disc space-y-1 pl-5">
						{links.map((l) => (
							<li>
								<a
									href={l.href}
									target="_blank"
									rel="noopener nofollow"
									class="text-emerald-300 hover:underline"
								>
									{l.label} ↗
								</a>
							</li>
						))}
					</ul>
				) : (
					<p class="mt-1 text-zinc-400">
						Hospital Ledger does not hold policy, summary, or application links
						for {hospitalName}. Ask the hospital's financial counselor for a
						paper copy of the policy, the plain-language summary, and the
						application.
						{nonprofit ? " Nonprofit hospitals must make these available." : ""}
					</p>
				)}
			</div>
			<div class="mt-3 text-sm text-zinc-300 leading-relaxed">
				<div class="font-medium text-zinc-100">Steps to apply</div>
				<ol class="mt-1 list-decimal space-y-1 pl-5">
					{oregon ? (
						<li>
							<strong>Ask about screening first.</strong> "Was I screened for
							financial assistance before I was billed?" If not, ask to be
							screened now, ask for billing to pause while they screen, and note
							the answer, date, and name.
						</li>
					) : null}
					<li>
						<strong>Note your first bill date.</strong>{" "}
						{nonprofit
							? "At nonprofit hospitals, you usually have 240 days from the first bill to apply. Write that deadline on a calendar and aim to apply well before it. If you are close to or past 240 days, apply anyway and ask the hospital to accept it."
							: "Ask the hospital what its application deadline is and get it in writing — do not assume a deadline applies or does not apply without asking."}
					</li>
					<li>
						<strong>Get the application.</strong>{" "}
						{terms?.application_url
							? "Download it from the application link above, pick it up at the hospital, or ask a financial counselor to mail or email it to you."
							: "Ask a financial counselor to mail or email it to you, or pick it up at the hospital. If there is no formal program, ask what hardship discount they can offer and to put that offer in writing."}
					</li>
					<li>
						<strong>Fill it out completely.</strong> List everyone in your
						household, all household income, and your insurance status
						(including no insurance, or insurance that paid part of the bill).
						Sign and date it — an incomplete application is the most common
						reason for delay or denial.
					</li>
					<li>
						<strong>Gather your documents</strong> (list below). Send copies,
						never originals.
					</li>
					<li>
						<strong>Submit in writing and keep copies.</strong> Portal upload
						with saved confirmation, tracked mail, fax with confirmation page,
						or hand delivery with a date-stamped copy. Keep a copy of the
						complete packet.
					</li>
					<li>
						<strong>Ask for a billing pause.</strong> In your cover letter and
						by phone, ask the hospital to pause billing and collections while
						your application is decided. Write down who you spoke with and when.
					</li>
					<li>
						<strong>Follow up.</strong> If you have not heard back in 2–3 weeks,
						call and ask: Was my application received? Is anything missing? When
						will a decision be made?
					</li>
					<li>
						<strong>Get the decision in writing.</strong> If you qualify,
						confirm the new balance in writing. If you are denied, use the
						appeal steps below.
					</li>
				</ol>
			</div>
			<details class="mt-3 text-sm text-zinc-300 leading-relaxed">
				<summary class="cursor-pointer font-medium text-zinc-100">
					Documents typically needed
				</summary>
				<p class="mt-2 text-zinc-400">
					Hospitals vary, so follow the list on the {hospitalName} application
					first. Typically some or all of: photo ID; proof of household size;
					proof of income (pay stubs, a benefits letter, or a signed statement
					if you have no income); most recent federal tax return if you filed
					one; recent bank statements if asked; proof of address; insurance card
					or explanation of benefits if you have insurance; and the hospital
					bill showing the account number. If you do not have a document, do not
					skip the application — write a short signed note explaining why and
					ask what substitute they will accept.
				</p>
			</details>
			<details class="mt-3 text-sm text-zinc-300 leading-relaxed">
				<summary class="cursor-pointer font-medium text-zinc-100">
					What to say to the financial counselor
				</summary>
				<blockquote class="mt-2 border-l-2 border-emerald-800 pl-3 text-zinc-300">
					"Hello, my name is [your name]. I received a bill from {hospitalName}{" "}
					for care on [date of care], account number [account number]. I can't
					afford to pay this bill in full, and I want to apply for financial
					assistance under your Financial Assistance Policy. Can you please: (1)
					send me the application, the full policy, and the plain-language
					summary; (2) tell me the income limit for free care and for discounted
					care for a household of [household size]; (3) confirm my deadline to
					apply, based on my first bill date of [first bill date]; (4) pause
					billing and collections on my account while my application is pending;
					and (5) tell me exactly which documents you need from me? Please send
					that to me in writing as well. What is your name, and what is the best
					number and reference for this call?"
					{oregon
						? ' In Oregon, also ask: "Was I screened for financial assistance before I was billed?"'
						: ""}
				</blockquote>
				<p class="mt-2 text-zinc-400">
					Also worth asking anywhere: Will assistance cover this whole bill or
					only part? Does it cover doctors' bills too, or only the hospital
					bill? If I already paid part, can I get a refund if I qualify? If I
					don't qualify for free care, what discount or payment plan can you
					offer — in writing?
				</p>
			</details>
			<div class="mt-3 text-sm text-zinc-300 leading-relaxed">
				<div class="font-medium text-zinc-100">
					If you are denied or the discount is too small: appeal
				</div>
				<ol class="mt-1 list-decimal space-y-1 pl-5">
					<li>
						<strong>Ask for the reason in writing</strong> — which income limit
						was applied, what household size and income were used, and whether
						any document was missing.
					</li>
					<li>
						<strong>Fix and resubmit</strong> with missing documents or
						corrected figures: "Please reconsider my application with this added
						information."
					</li>
					<li>
						<strong>Ask for a supervisor review</strong> and how to appeal, and
						the deadline.
					</li>
					<li>
						<strong>Complain outside the hospital if needed:</strong>{" "}
						{complaintRouteText({ tier, law })}.
					</li>
					<li>
						While an appeal is pending, ask again in writing for billing and
						collections to pause. If a bill goes to collections or you are sued,
						get legal help promptly — legal aid can often help for free.
					</li>
				</ol>
			</div>
			<div class="mt-4 border-t border-zinc-800 pt-4">
				<p class="text-sm text-zinc-300 leading-relaxed">
					Want help applying?{" "}
					<a href="#ai-prompt" class="text-emerald-300 hover:underline">
						Copy the ready-made AI prompt at the top of this page
					</a>{" "}
					— it is already filled in with this hospital's held terms.
				</p>
			</div>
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

/**
 * Copy-paste AI prompt at the TOP of the hospital page (Barklee,
 * 2026-12-23): one of the first things a visitor sees, not buried in
 * the financial-assistance card below the price tables. Prompt content
 * is buildApplyPrompt's, unchanged; the full how-to-apply steps stay
 * in FapSection and link back up here.
 */
export function FapPromptTop(props: {
	hospitalName: string;
	record: FairnessRecord | null;
	terms: FapTerms | null;
	stateCode: string | null;
}) {
	const { hospitalName, terms } = props;
	const tier = badgeTier(props.record);
	const law = stateLawFor(
		props.record?.state ?? props.stateCode ?? terms?.state,
	);
	const prompt = buildApplyPrompt({ hospitalName, tier, terms, law });
	return (
		<section
			id="ai-prompt"
			class="mb-6 min-w-0 max-w-full break-words rounded-lg border border-emerald-700/50 bg-emerald-950/20 p-4 sm:p-5 [overflow-wrap:anywhere]"
		>
			<div class="text-xs uppercase tracking-wider text-emerald-300">
				Financial assistance — start here
			</div>
			<h2 class="mt-2 text-lg sm:text-xl font-semibold text-zinc-100">
				Can't pay this hospital bill in full? Copy this prompt into an AI
				assistant.
			</h2>
			<p class="mt-1 text-sm text-zinc-300 leading-relaxed">
				It is already filled in with {hospitalName}'s held assistance terms.
				Replace the bracketed items ([bill date], [household income], [household
				size], [insurance status]) with your own information. Do not paste your
				full Social Security number, full account numbers, or bank logins into
				any AI tool — you do not need them for this.{" "}
				<a
					href="#financial-assistance"
					class="text-emerald-300 hover:underline"
				>
					Full how-to-apply steps below
				</a>
				.
			</p>
			<label for="fap-ai-prompt" class="sr-only">
				AI prompt for applying for financial assistance at {hospitalName}
			</label>
			<textarea
				id="fap-ai-prompt"
				readonly
				rows={8}
				class="mt-3 box-border w-full min-w-0 max-w-full rounded-md border border-zinc-700 bg-zinc-950 p-3 text-sm text-zinc-200"
			>
				{prompt}
			</textarea>
			<p class="mt-3 flex flex-wrap items-center gap-3">
				<button
					type="button"
					data-fap-copy="fap-ai-prompt"
					class="rounded-md bg-emerald-700 hover:bg-emerald-800 px-5 py-2.5 text-base font-semibold text-white"
				>
					Copy prompt
				</button>
				<span
					id="fap-ai-prompt-status"
					aria-live="polite"
					class="text-sm text-zinc-400"
				/>
			</p>
			<p class="mt-2 text-xs text-zinc-400 leading-relaxed">
				Policies change, and the hospital's determination controls. An AI
				estimate is not a decision — only {hospitalName} can decide your
				application. This is general information, not legal or financial advice.
			</p>
		</section>
	);
}

export function FapSection(props: {
	hospitalName: string;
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
			<ApplyBlock
				hospitalName={props.hospitalName}
				tier={tier}
				terms={props.terms}
				law={law}
			/>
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
