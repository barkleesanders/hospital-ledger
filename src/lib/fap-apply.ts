/**
 * Financial-assistance "how to apply" layer: variant selection, the
 * copy-paste AI prompt, and the copy-button installer.
 *
 * Honesty rules (locked 2026-12-23): a threshold, badge, link, or state
 * right is rendered only where Hospital Ledger actually holds it for this
 * hospital. The generic variant claims none of them and teaches the
 * patient how to ask instead. The 240-day application window is asserted
 * only for a corroborated nonprofit (501(r)); Oregon's pre-bill screening
 * ask is asserted only where the encoded Oregon screening duty applies.
 */

import {
	type BadgeTier,
	type FapTerms,
	STATE_NAMES,
	type StateLaw,
} from "./fap";

export type ApplyVariant = "nonprofit_terms" | "oregon_screening" | "generic";

export type ApplyInput = {
	hospitalName: string;
	tier: BadgeTier;
	terms: FapTerms | null;
	law: StateLaw | null;
};

export function hasHeldThresholds(terms: FapTerms | null): boolean {
	return (
		terms !== null &&
		(terms.free_fpg_pct !== null || terms.discount_fpg_pct !== null)
	);
}

export function isOregonScreening(law: StateLaw | null): boolean {
	return (
		law !== null && law.state === "OR" && law.screening_duty !== "none_found"
	);
}

/**
 * Variant selection: Oregon screening first (the ask-first duty applies
 * regardless of badge tier; threshold lines still render only if held),
 * then nonprofit-with-verified-terms, else generic how-to-ask.
 */
export function selectApplyVariant(input: {
	tier: BadgeTier;
	terms: FapTerms | null;
	law: StateLaw | null;
}): ApplyVariant {
	if (isOregonScreening(input.law)) return "oregon_screening";
	if (
		input.tier === "corroborated_nonprofit" &&
		hasHeldThresholds(input.terms)
	) {
		return "nonprofit_terms";
	}
	return "generic";
}

export function complaintRouteText(input: {
	tier: BadgeTier;
	law: StateLaw | null;
}): string {
	const parts: string[] = [];
	const route = input.law?.complaint_route;
	if (route) {
		parts.push(
			route.name +
				(route.phone ? `, ${route.phone}` : "") +
				(route.url ? `, ${route.url}` : ""),
		);
	}
	if (input.tier === "corroborated_nonprofit") {
		parts.push(
			"IRS Form 13909 (Tax-Exempt Organization Complaint (Referral) Form) reports possible 501(r) noncompliance; it is a pattern and exemption lever, not a bill-correction channel",
		);
	}
	if (parts.length === 0) {
		parts.push(
			"ask the hospital how to appeal and for a supervisor review, and contact a local legal aid office for free help, especially if the bill goes to collections or you are sued",
		);
	}
	return parts.join("; ");
}

export function stateRightText(law: StateLaw | null): string | null {
	if (!law) return null;
	const name = STATE_NAMES[law.state] ?? law.state;
	return `${name}: ${law.badge_copy} (${law.cite}; verified ${law.verified_date})`;
}

function heldLink(label: string, url: string | null): string {
	return `- ${label}: ${url ?? "not held by Hospital Ledger — ask the hospital's financial counselor for a copy"}`;
}

/**
 * The copy-paste AI prompt for one hospital. Hospital terms, links, and
 * any encoded state right are prefilled only where held; the patient's
 * own facts stay as bracketed placeholders for them to replace.
 */
export function buildApplyPrompt(input: ApplyInput): string {
	const { hospitalName, tier, terms, law } = input;
	const variant = selectApplyVariant(input);
	const nonprofit = tier === "corroborated_nonprofit";
	const oregon = variant === "oregon_screening";
	const free = terms?.free_fpg_pct ?? null;
	const discount = terms?.discount_fpg_pct ?? null;
	const stateRight = stateRightText(law);
	const complaint = complaintRouteText(input);

	const termLines: string[] = [`- Hospital: ${hospitalName}`];
	if (free !== null) {
		termLines.push(
			`- Free-care threshold: ${free}% of the Federal Poverty Guidelines (%FPG)`,
		);
	}
	if (discount !== null && discount !== free) {
		termLines.push(`- Discount threshold: ${discount}% FPG`);
	} else if (terms?.discount_tier === "none") {
		termLines.push(
			"- Discount threshold: no separate discounted tier above free care was reported for this hospital",
		);
	} else if (free === null && discount === null) {
		termLines.push(
			"- Free-care / discount thresholds: Hospital Ledger does not hold verified thresholds for this hospital. Do not invent any — tell me what to ask the hospital instead.",
		);
	}
	termLines.push(
		stateRight
			? `- State right that may apply: ${stateRight}`
			: "- State right that may apply: none encoded by Hospital Ledger for this hospital's state. Do not invent one — tell me what to ask instead.",
	);
	termLines.push(
		heldLink("Full Financial Assistance Policy", terms?.fap_url ?? null),
	);
	termLines.push(heldLink("Application form", terms?.application_url ?? null));
	termLines.push(
		heldLink("Plain-language summary", terms?.summary_url ?? null),
	);
	termLines.push(`- If I need to complain outside the hospital: ${complaint}`);

	const eligibility =
		free !== null || discount !== null
			? [
					"1. LIKELY ELIGIBILITY: Compare my household income and household size to",
					...(free !== null
						? [`   the free-care threshold (${free}% FPG)`]
						: []),
					...(discount !== null && discount !== free
						? [`   and the discount threshold (${discount}% FPG).`]
						: ["   ."]),
					"   Show your math step by step, including the Federal Poverty",
					"   Guideline figure you used for my household size and the year it",
					"   is from. Tell me whether I am likely to qualify for free care,",
					"   discounted care, or neither — and make clear this is an estimate",
					"   and the hospital makes the final decision.",
				]
			: [
					"1. LIKELY ELIGIBILITY: Hospital Ledger does not hold verified",
					"   free-care or discount thresholds for this hospital, so do not",
					"   estimate eligibility against an invented limit. Instead, list",
					"   the exact questions I should ask the hospital about its income",
					"   limits for a household of [household size] with income",
					"   [household income], and what documents prove them.",
				];

	const deadline = nonprofit
		? [
				"2. MY DEADLINE: Nonprofit hospitals usually allow 240 days from the",
				"   first bill to apply. Starting from my first bill date, [bill date],",
				"   calculate the exact calendar date 240 days later. Tell me how many",
				"   days I have left from today, and warn me clearly if the deadline is",
				"   near or has passed. If it has passed, tell me what to say to ask",
				"   the hospital to accept my application anyway.",
			]
		: [
				"2. MY DEADLINE: Do not assume a 240-day deadline applies at this",
				"   hospital. Tell me what to ask the hospital about its application",
				"   deadline, starting from my first bill date, [bill date], and how",
				"   to get that deadline confirmed in writing.",
			];

	const screening = oregon
		? [
				'   Oregon screening: include the question "Was I screened for',
				'   financial assistance before I was billed?" and what to say if',
				"   the answer is no (ask to be screened now, ask for billing to",
				"   pause while they screen, and ask them to note my request).",
			]
		: [];

	return [
		"You are helping me apply for hospital financial assistance (charity care).",
		"Use only the hospital terms I give you below — do not invent thresholds,",
		"deadlines, or state laws. If something is not in the information below,",
		"say so and tell me what to ask the hospital instead.",
		"",
		"HOSPITAL TERMS (from Hospital Ledger)",
		...termLines,
		"",
		"MY INFORMATION",
		"- Date of my first bill: [bill date]",
		"- Household income (per year, before taxes): [household income]",
		"- Household size (people in my household): [household size]",
		"- Insurance status: [insurance status]",
		"",
		"PLEASE DO THE FOLLOWING, IN PLAIN ENGLISH:",
		"",
		...eligibility,
		"",
		...deadline,
		"",
		`3. DRAFT MY APPLICATION LETTER: Write a short, polite cover letter I`,
		`   can print and send with my application to ${hospitalName}. Include: my`,
		"   request for financial assistance, my household size and income, my",
		"   insurance status, a list of the documents I am enclosing, a request",
		"   to pause billing and collections while my application is pending,",
		"   and a request for the decision in writing. Leave blanks like",
		"   [YOUR NAME], [YOUR ADDRESS], [ACCOUNT NUMBER] for me to fill in by",
		"   hand. Do not invent any facts about me.",
		"",
		"4. DOCUMENTS CHECKLIST: List the documents I will typically need for",
		"   this application, based on my situation (my income, household size,",
		"   and insurance status above). For each one, say where I can get it",
		"   and what to do if I don't have it.",
		"",
		"5. COUNSELOR CALL SCRIPT: Write a short script for my call with the",
		`   ${hospitalName} financial counselor: how to open the call, the exact`,
		"   questions to ask about eligibility, my deadline, a billing pause,",
		"   and required documents, and how to close by getting the counselor's",
		"   name and a reference number.",
		...screening,
		"",
		"6. IF I AM DENIED: Briefly tell me how to appeal — what to ask for in",
		"   writing, what to fix and resubmit, and how to use this complaint",
		`   route: ${complaint}`,
		"",
		"Keep every section short and clear. Use headings. End with a reminder",
		"that hospital policies change, the hospital's determination controls,",
		"and I should confirm the terms in the hospital's current policy before",
		"relying on them.",
	].join("\n");
}

/** Minimal structural DOM surface the copy installer needs (testable). */
export type CopyButton = {
	getAttribute(name: string): string | null;
	addEventListener(type: string, handler: () => void): void;
	textContent: string | null;
};
export type CopyTextarea = {
	value: string;
	focus(): void;
	select(): void;
};
export type CopyDocument = {
	querySelectorAll(selector: string): Iterable<CopyButton>;
	getElementById(
		id: string,
	):
		| (CopyTextarea & { textContent: string | null })
		| { textContent: string | null }
		| null;
	execCommand?: (command: string) => boolean;
};
export type CopyNavigator = {
	clipboard?: { writeText(text: string): Promise<void> };
};

/**
 * One-tap copy for [data-fap-copy="<textarea id>"] buttons: async
 * clipboard first, then select + execCommand, then select-all so the
 * patient can copy manually. Self-contained (no closure references) so
 * it can be serialized into the Layout inlineScript.
 */
export function installFapCopy(doc: CopyDocument, nav: CopyNavigator): void {
	const buttons = doc.querySelectorAll("[data-fap-copy]");
	for (const button of buttons) {
		button.addEventListener("click", () => {
			const id = button.getAttribute("data-fap-copy") || "";
			const area = doc.getElementById(id) as CopyTextarea | null;
			const status = doc.getElementById(`${id}-status`);
			if (!area) return;
			const done = (message: string) => {
				if (status) status.textContent = message;
				button.textContent = "Copied";
			};
			const fallback = () => {
				area.focus();
				area.select();
				let copied = false;
				try {
					copied = Boolean(doc.execCommand?.("copy"));
				} catch {
					copied = false;
				}
				if (copied) {
					done("Copied — paste it into an AI assistant you trust.");
				} else if (status) {
					status.textContent =
						"Prompt selected — press Ctrl+C (or Cmd+C on a Mac) to copy it.";
				}
			};
			if (nav.clipboard?.writeText) {
				nav.clipboard
					.writeText(area.value)
					.then(
						() => done("Copied — paste it into an AI assistant you trust."),
						fallback,
					);
			} else {
				fallback();
			}
		});
	}
}

export const FAP_COPY_SCRIPT = `(${installFapCopy.toString()})(document,navigator);`;
