/**
 * Formatting helpers shared between SSR pages and client islands.
 * Mirrors the inline `fmtMoney` / `escapeHtml` helpers from the legacy
 * site/_*_template.html files.
 */

// Built once: toLocaleString with options builds a new Intl.NumberFormat on
// every call, which was two thirds of a procedure page's CPU (up to 500
// hospitals, each price printed for phone and desktop; measured 2026-12-30).
const CENTS = new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 });
const DOLLARS = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });

export function fmtMoney(n: unknown): string {
	if (n === null || n === undefined) return "—";
	const num = Number(n);
	if (!Number.isFinite(num)) return "—";
	return `$${(num < 100 ? CENTS : DOLLARS).format(num)}`;
}

const HTML_ESCAPES: Record<string, string> = {
	"&": "&amp;",
	"<": "&lt;",
	">": "&gt;",
	'"': "&quot;",
	"'": "&#39;",
};

export function escapeHtml(s: unknown): string {
	return String(s ?? "").replace(/[&<>"']/g, (c) => HTML_ESCAPES[c] ?? c);
}

export function slugify(s: string): string {
	return s
		.toLowerCase()
		.trim()
		.replace(/[^a-z0-9]+/g, "-")
		.replace(/^-+|-+$/g, "")
		.slice(0, 80);
}

export function titleCase(s: string): string {
	if (!s) return s;
	return s.charAt(0).toUpperCase() + s.slice(1).toLowerCase();
}

export function compactNumber(n: number): string {
	if (!Number.isFinite(n)) return "—";
	return n.toLocaleString("en-US");
}

/** Hospitals behind a list of price rows: one hospital can have several rows for a code. */
export const countHospitals = (rows: { ccn: string }[]): number =>
	new Set(rows.map((r) => r.ccn)).size;
