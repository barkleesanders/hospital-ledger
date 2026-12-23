import { describe, expect, it, vi } from "vitest";
import type { FapTerms, StateLaw } from "./fap";
import {
	buildApplyPrompt,
	type CopyButton,
	type CopyDocument,
	installFapCopy,
	selectApplyVariant,
} from "./fap-apply";

function terms(over: Partial<FapTerms> = {}): FapTerms {
	return {
		free_fpg_pct: 250,
		discount_fpg_pct: 500,
		discount_tier: "reported",
		tax_year: 2025,
		tax_year_end: "2025-06-30",
		ein: null,
		facility: null,
		state: "CA",
		provenance: "schedule_h",
		criteria: [],
		agb_method: null,
		fap_url: "https://example.org/fap",
		application_url: "https://example.org/apply",
		summary_url: null,
		fap_site: null,
		propublica: null,
		schedule_h_object_id: null,
		...over,
	};
}

function oregonLaw(): StateLaw {
	return {
		state: "OR",
		badge_copy: "Oregon hospitals must screen you before billing.",
		discount_ladder: null,
		charge_cap: null,
		scope_note: "Licensed hospitals.",
		cite: "ORS 442.612",
		source_url: "https://example.org/ors",
		verified_date: "2026-12-23",
		free_line_fpg_pct: 200,
		discount_ceiling_fpg_pct: 400,
		screening_duty: "presumptive_pre_bill",
		complaint_route: {
			name: "Oregon Health Authority",
			phone: "971-673-0540",
			url: null,
		},
		future_note: null,
		program_note: null,
	};
}

describe("apply variant selection", () => {
	it("nonprofit with held thresholds gets nonprofit_terms", () => {
		expect(
			selectApplyVariant({
				tier: "corroborated_nonprofit",
				terms: terms(),
				law: null,
			}),
		).toBe("nonprofit_terms");
	});
	it("Oregon screening wins, with or without held thresholds", () => {
		expect(
			selectApplyVariant({
				tier: "corroborated_nonprofit",
				terms: terms({ free_fpg_pct: 200, discount_fpg_pct: 400 }),
				law: oregonLaw(),
			}),
		).toBe("oregon_screening");
		expect(
			selectApplyVariant({
				tier: "corroborated_for_profit",
				terms: null,
				law: oregonLaw(),
			}),
		).toBe("oregon_screening");
	});
	it("for-profit, government, uncorroborated, unmatched, and nonprofit without terms are generic", () => {
		for (const tier of [
			"corroborated_for_profit",
			"corroborated_government",
			"uncorroborated",
			"unmatched",
		] as const) {
			expect(selectApplyVariant({ tier, terms: null, law: null })).toBe(
				"generic",
			);
		}
		expect(
			selectApplyVariant({
				tier: "corroborated_nonprofit",
				terms: null,
				law: null,
			}),
		).toBe("generic");
		expect(
			selectApplyVariant({
				tier: "corroborated_nonprofit",
				terms: terms({ free_fpg_pct: null, discount_fpg_pct: null }),
				law: null,
			}),
		).toBe("generic");
	});
});

describe("AI prompt generation", () => {
	it("prefills held nonprofit terms, links, placeholders, and the 240-day ask", () => {
		const prompt = buildApplyPrompt({
			hospitalName: "Saint Mary's Hospital",
			tier: "corroborated_nonprofit",
			terms: terms(),
			law: null,
		});
		expect(prompt).toContain("Hospital: Saint Mary's Hospital");
		expect(prompt).toContain("Free-care threshold: 250%");
		expect(prompt).toContain("Discount threshold: 500% FPG");
		expect(prompt).toContain("https://example.org/fap");
		expect(prompt).toContain("https://example.org/apply");
		expect(prompt).toContain("Plain-language summary: not held");
		expect(prompt).toContain("240 days");
		expect(prompt).toContain("IRS Form 13909");
		for (const ph of [
			"[bill date]",
			"[household income]",
			"[household size]",
			"[insurance status]",
		]) {
			expect(prompt).toContain(ph);
		}
	});
	it("Oregon prompt carries the screening ask and state complaint route", () => {
		const prompt = buildApplyPrompt({
			hospitalName: "Salem Hospital",
			tier: "corroborated_nonprofit",
			terms: terms({ free_fpg_pct: 200, discount_fpg_pct: 400 }),
			law: oregonLaw(),
		});
		expect(prompt).toContain("Was I screened for");
		expect(prompt).toContain("Oregon Health Authority");
		expect(prompt).toContain("971-673-0540");
		expect(prompt).toContain("Free-care threshold: 200%");
	});
	it("generic for-profit prompt invents no threshold, deadline right, or state right", () => {
		const prompt = buildApplyPrompt({
			hospitalName: "North Alabama Medical Center",
			tier: "corroborated_for_profit",
			terms: null,
			law: null,
		});
		expect(prompt).toContain("does not hold verified thresholds");
		expect(prompt).not.toContain("Free-care threshold:");
		expect(prompt).not.toContain("usually allow 240 days");
		expect(prompt).toContain("Do not assume a 240-day deadline");
		expect(prompt).not.toContain("IRS Form 13909");
		expect(prompt).toContain("none encoded by Hospital Ledger");
		expect(prompt).toContain("[household income]");
	});
	it("none-tier discount is stated, never rendered as a number", () => {
		const prompt = buildApplyPrompt({
			hospitalName: "Example Hospital",
			tier: "corroborated_nonprofit",
			terms: terms({ discount_fpg_pct: null, discount_tier: "none" }),
			law: null,
		});
		expect(prompt).toContain("no separate discounted tier");
		expect(prompt).not.toContain("Discount threshold: null");
	});
});

function fakeDom(execResult: boolean) {
	const handlers: (() => void)[] = [];
	const button: CopyButton = {
		getAttribute: () => "fap-ai-prompt",
		addEventListener: (_type, handler) => handlers.push(handler),
		textContent: "Copy prompt",
	};
	const area = {
		value: "PROMPT TEXT",
		textContent: null,
		focus: vi.fn(),
		select: vi.fn(),
	};
	const status = { textContent: "" as string | null };
	const doc: CopyDocument = {
		querySelectorAll: () => [button],
		getElementById: (id) => (id === "fap-ai-prompt" ? area : status),
		execCommand: vi.fn(() => execResult),
	};
	return { doc, button, area, status, click: () => handlers[0]?.() };
}

describe("copy-button flow (driven twice per path)", () => {
	it("clipboard path: two clicks each write the textarea value and confirm", async () => {
		const { doc, button, status, click } = fakeDom(false);
		const writeText = vi.fn(async () => {});
		installFapCopy(doc, { clipboard: { writeText } });
		click();
		await vi.waitFor(() => expect(status.textContent).toContain("Copied"));
		click();
		await vi.waitFor(() => expect(writeText).toHaveBeenCalledTimes(2));
		expect(writeText).toHaveBeenCalledWith("PROMPT TEXT");
		expect(button.textContent).toBe("Copied");
	});
	it("fallback path: clipboard rejection selects all, twice, with manual-copy status", async () => {
		const { doc, area, status, click } = fakeDom(false);
		const writeText = vi.fn(async () => {
			throw new Error("denied");
		});
		installFapCopy(doc, { clipboard: { writeText } });
		click();
		await vi.waitFor(() =>
			expect(status.textContent).toContain("press Ctrl+C"),
		);
		click();
		await vi.waitFor(() => expect(area.select).toHaveBeenCalledTimes(2));
		expect(area.focus).toHaveBeenCalledTimes(2);
	});
	it("no-clipboard path: execCommand copy confirms", () => {
		const { doc, status, click } = fakeDom(true);
		installFapCopy(doc, {});
		click();
		expect(status.textContent).toContain("Copied");
		click();
		expect(status.textContent).toContain("Copied");
	});
});
