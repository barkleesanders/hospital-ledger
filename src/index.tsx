import type { Context } from "hono";
import { Hono } from "hono";
// Full top-5,000 CPT/HCPCS code list for the sitemap, extracted from the live
// CPT index at build time (public/data/cpt-codes.json). Codes change rarely;
// regenerate when the index meaningfully changes.
import CPT_CODES from "../public/data/cpt-codes.json";
import HOSPITAL_GEO from "../public/data/hospital-geo.json";
import summaryJson from "../public/data/summary.json";
import {
	loadFaqCorpus,
	recordContextDoc,
	SITE_NAME,
	SITE_ORIGIN,
} from "./faq/faq-corpus";
import {
	type FaqAi,
	type FaqRateLimiter,
	mountInfiniteFaq,
} from "./faq/faq-route";
import { agentProfileBackend } from "./faq/faq-ai";
import { askSearchDoc } from "./faq/faq-search";
import { r2Passthrough, readR2Json } from "./lib/r2";
import { mountTraks } from "./lib/traks";
import { wideEvent } from "./lib/wide-event";
import { aboutNumbersPageHandler } from "./routes/about-the-numbers";
import { aboutPageHandler } from "./routes/about";
import { fairnessMethodologyPageHandler } from "./routes/fairness-methodology";
import { complianceRankingHandler } from "./routes/api/compliance-ranking";
import { coverageHandler } from "./routes/api/coverage";
import { cptIndexHandler } from "./routes/api/cpt-index";
import { manifestHandler } from "./routes/api/manifest";
import { payerHandler } from "./routes/api/payer";
import { payersIndexHandler } from "./routes/api/payers-index";
import { pricesHandler } from "./routes/api/prices";
import { pricesIndexHandler } from "./routes/api/prices-index";
import { procedureHandler } from "./routes/api/procedure";
import {
	abortSubmission,
	completeSubmission,
	initSubmission,
	submissionNormalized,
	submissionReport,
	submissionStatus,
	uploadPart,
	verifySite,
} from "./routes/api/submissions";
import { homePageHandler } from "./routes/home";
import { hospitalPageHandler } from "./routes/hospital";
import {
	hospitalsIndexHandler,
	hospitalsStateHandler,
} from "./routes/hospitals";
import { payerPageHandler } from "./routes/payer";
import { procedurePageHandler } from "./routes/procedure";
import { submitPageHandler, submitStatusPageHandler } from "./routes/submit";

export type Env = {
	Bindings: {
		HL_MRF_PARSED: R2Bucket;
		HL_MRF_RAW: R2Bucket;
		ASSETS: Fetcher;
		SITE_NAME: string;
		/** Workers AI (wrangler.jsonc `ai`) — the "Ask anything" row's fallback model. */
		AI: FaqAi;
		/** Agentprofile front-door token (secret) — when set, the ask row is
		 * answered by auto-quick via the front door (src/faq/faq-ai.ts). */
		AGENTPROFILE_TOKEN?: string;
		/** Cloudflare Rate Limiting (wrangler.jsonc `ratelimits`) for /api/faq/ask: per IP. */
		FAQ_RATE_LIMITER?: FaqRateLimiter;
		/** The account-wide budget for /api/faq/ask, one shared key. */
		FAQ_RATE_LIMITER_GLOBAL?: FaqRateLimiter;
		/** Cloudflare Rate Limiting for the submission write endpoints
		 * (init + verify-site): per IP. Floors follow the ship skill's
		 * rate-limit rule — see wrangler.jsonc. */
		SUBMIT_RATE_LIMITER?: FaqRateLimiter;
		/** The account-wide budget for submission writes, one shared key. */
		SUBMIT_RATE_LIMITER_GLOBAL?: FaqRateLimiter;
	};
};

const app = new Hono<Env>();

// Wide-event logging (native observability): exactly one structured
// "http_request" JSON event per request, emitted from a finally — see
// src/lib/wide-event.ts. Registered first so it wraps every handler.
app.use("*", wideEvent);

// Security headers — ports site/_headers (defense-in-depth at the edge).
app.use("*", async (c, next) => {
	await next();
	const h = c.res.headers;
	if (!h.has("X-Frame-Options")) h.set("X-Frame-Options", "DENY");
	if (!h.has("X-Content-Type-Options"))
		h.set("X-Content-Type-Options", "nosniff");
	if (!h.has("Referrer-Policy"))
		h.set("Referrer-Policy", "strict-origin-when-cross-origin");
	if (!h.has("Permissions-Policy"))
		h.set("Permissions-Policy", "interest-cohort=()");
	// COOP/CORP — the two /ship Phase 4.05 baseline headers this site was missing.
	//
	// COOP severs the window.opener relationship, so a page this site opens (or
	// that opens this site) cannot reach back into its window. CORP is the more
	// consequential one here: this site's whole purpose is to serve public JSON
	// (/data/summary.json, /data/hospitals.json, and the per-hospital price
	// files), and `same-site` would break exactly that. `cross-origin` is the
	// correct value for a CC0 public dataset — it keeps the data embeddable by
	// anyone, which is the point, while still opting the responses out of being
	// silently pulled into another origin's process by Spectre-class attacks.
	//
	// Deliberately NOT setting COEP: it would require every cross-origin
	// subresource to opt in via CORP/CORS, and this page loads Tailwind's Play
	// CDN and Google Fonts, which do not. COEP's payoff is cross-origin isolation
	// (SharedArrayBuffer, precise timers) that a static data site has no use for.
	if (!h.has("Cross-Origin-Opener-Policy"))
		h.set("Cross-Origin-Opener-Policy", "same-origin");
	if (!h.has("Cross-Origin-Resource-Policy"))
		h.set("Cross-Origin-Resource-Policy", "cross-origin");
	if (!h.has("Strict-Transport-Security")) {
		h.set(
			"Strict-Transport-Security",
			"max-age=63072000; includeSubDomains; preload",
		);
	}
	// CSP (added 2026-07-06, /ship Phase 4.05b; FIXED 2026-08-02).
	//
	// The original directive allow-listed Google Fonts as "the only external loads
	// in rendered HTML" — that enumeration came from the <link> tags and MISSED the
	// <script src="https://cdn.tailwindcss.com"> in Layout.tsx (added 79e66b3,
	// 2026-05-13). Result: from 2026-07-06 the browser blocked Tailwind entirely
	// ("Loading the script ... violates the following Content Security Policy
	// directive"), so all ~484 utility classes in the markup rendered inert and the
	// site was visually unstyled in production for ~4 weeks. Only the ~1.9 KB inline
	// <style> below survived, which is why it looked broken but not blank.
	//
	// When changing this header, enumerate external hosts from EVERY tag that loads
	// a subresource (<script>, <link>, <img>, fetch/XHR) — not just <link> — and
	// then browser-verify: load the page and confirm zero "Refused to.../violates
	// the following Content Security Policy" console entries. A CSP that is merely
	// *present* is not a CSP that is *correct*.
	//
	// NOTE: cdn.tailwindcss.com is Tailwind's Play CDN, which Tailwind documents as
	// development-only, not for production (https://tailwindcss.com/docs/installation/play-cdn).
	// It is allow-listed here to restore production immediately; the correct
	// long-term fix is a Tailwind CLI build served from 'self' so this entry — and
	// the render-blocking third-party script — can be removed. See TODO below.
	if (!h.has("Content-Security-Policy")) {
		h.set(
			"Content-Security-Policy",
			"default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com https://analytics-collect.hospitalledger.com https://static.cloudflareinsights.com; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self' https://analytics-collect.hospitalledger.com https://cloudflareinsights.com; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'",
		);
	}
});

// URL normalization: 301-redirect trailing-slash and uppercase entity paths
// to a single canonical form. Skips /api/* (case-/slash-strict by contract).
app.use("*", async (c, next) => {
	const url = new URL(c.req.url);
	if (url.pathname.startsWith("/api/")) return next();
	// Trailing slash → no slash (except root)
	if (url.pathname.length > 1 && url.pathname.endsWith("/")) {
		return c.redirect(url.pathname.slice(0, -1) + url.search, 301);
	}
	// Hospital IDs are case-sensitive R2 keys: preserve legacy suffixes such
	// as 25063E. Keep the existing normalization for procedure/payer URLs.
	const normalized = /^\/hospital\//i.test(url.pathname)
		? url.pathname.replace(/^\/hospital\//i, "/hospital/")
		: url.pathname.toLowerCase();
	if (
		normalized !== url.pathname &&
		/^\/(procedure|payer|hospital)\//i.test(url.pathname)
	) {
		return c.redirect(normalized + url.search, 301);
	}
	return next();
});

// "Ask anything" — POST /api/faq/ask streams a model answer grounded in the
// site's own pages (src/faq/faq-corpus.ts), in a live search of the site's price
// data run for the question itself (src/faq/faq-search.ts), and, on a detail page,
// in the record on screen. The model is auto-quick via the agentprofile front
// door when its token is configured, else Workers AI (src/faq/faq-ai.ts).
// Registered with the API routes, above every SSR handler. The rules below
// are the site's anti-fabrication contract: this is a price database, so a number the
// model "completes" is worse than no answer.
mountInfiniteFaq(app, {
	siteName: SITE_NAME,
	fallbackUrl: `${SITE_ORIGIN}/about-the-numbers`,
	corpus: loadFaqCorpus,
	contextDoc: recordContextDoc,
	searchDoc: askSearchDoc,
	backend: (env) => agentProfileBackend(env),
	rateLimiter: (env) => env.FAQ_RATE_LIMITER,
	globalRateLimiter: (env) => env.FAQ_RATE_LIMITER_GLOBAL,
	extraRules: [
		"Prices, counts, grades, dates and dollar amounts must be copied whole and exactly as the reference material states them, or reported as not listed — never rounded, completed or estimated.",
		"Prices are what each hospital published in its own machine-readable file: they are not a quote, and what a patient pays depends on their insurance, deductible and the services provided; say so when a visitor asks what something will cost them.",
		"The site has no phone numbers, email addresses, street addresses, charity-care or financial-assistance data: when asked for one, say the site does not list it and point the visitor to the hospital directly.",
		"Never speak for CMS, HHS or a hospital, and never say whether a hospital is breaking the law; describe only what it published and the compliance grade the site gave it.",
	],
});

// API routes (preserve byte-similar shapes with the legacy Pages Functions).
app.get("/api/prices-index", pricesIndexHandler);
app.get("/api/coverage", coverageHandler);
app.get("/api/manifest", manifestHandler);
app.get("/api/cpt-index", cptIndexHandler);
app.get("/api/payers-index", payersIndexHandler);
app.get("/api/compliance-ranking", complianceRankingHandler);
app.get("/api/prices/:ccn", pricesHandler);
app.get("/api/payer/:slug", payerHandler);
app.get("/api/procedure/:code", procedureHandler);

// WebMCP usage beacon (ship skill shared/webmcp.md, "Usage beacon"): the
// registrar in public/webmcp.js POSTs one anonymous event per tool
// registration and per tool execution so real agent usage is measurable —
// tool execution happens in the visitor's browser and is otherwise
// invisible in server logs. Whitelisted fields only, never argument
// values; always 204, bad input is dropped silently. Events land as
// per-event objects under webmcp-beacon/ in HL_MRF_PARSED (read-back in
// WEBMCP.md).
app.post("/api/webmcp-beacon", async (c) => {
	try {
		const ct = c.req.header("content-type") ?? "";
		if (ct.includes("application/json")) {
			const raw = await c.req.text();
			if (raw.length <= 2048) {
				const b = JSON.parse(raw) as Record<string, unknown>;
				const event =
					b.event === "register" || b.event === "execute" ? b.event : null;
				if (event) {
					const str = (v: unknown, n: number) =>
						typeof v === "string" ? v.slice(0, n) : null;
					const strArr = (v: unknown) =>
						Array.isArray(v)
							? v
									.filter((x) => typeof x === "string")
									.slice(0, 32)
									.map((x) => (x as string).slice(0, 128))
							: [];
					const tool = str(b.tool, 128);
					if (event === "register" || tool) {
						const ts = new Date().toISOString();
						const payload = {
							ts,
							event,
							tool,
							tools: strArr(b.tools),
							argKeys: strArr(b.argKeys),
							path: str(b.path, 512),
							ua: (c.req.header("user-agent") ?? "").slice(0, 512),
						};
						const rand = Math.random().toString(36).slice(2, 10);
						const key = `webmcp-beacon/${ts.slice(0, 10)}/${ts.replace(/[:.]/g, "-")}-${event}-${tool ?? "register"}-${rand}.json`;
						c.executionCtx.waitUntil(
							c.env.HL_MRF_PARSED.put(key, JSON.stringify(payload), {
								httpMetadata: { contentType: "application/json" },
							})
								.then(() => {})
								.catch(() => {}),
						);
					}
				}
			}
		}
	} catch {
		/* the beacon endpoint never surfaces an error */
	}
	return new Response(null, { status: 204 });
});

// Legacy /api/{hospitals,summary}.json shorthands → /data fallback.
app.get("/api/hospitals.json", (c) => c.redirect("/data/hospitals.json", 301));
app.get("/api/summary.json", (c) => c.redirect("/data/summary.json", 301));

// Site data, R2-first. These paths are in wrangler.jsonc assets.run_worker_first,
// so the request reaches the Worker instead of the static asset bundled at
// build time. The muse.ai wave publishes meta/summary.json, meta/hospitals.json
// and prices/index.json to R2; the bundled public/data copies are the fallback
// (env.ASSETS.fetch reads the static asset directly, never re-entering here).
async function metaOrAsset(
	c: Context<Env>,
	key: string,
	assetPath: string,
): Promise<Response> {
	const r2 = await r2Passthrough(c.env.HL_MRF_PARSED, key, {
		cacheControl: "public, max-age=300",
		source: "r2",
	});
	if (r2) return r2;
	const url = new URL(c.req.url);
	url.pathname = assetPath;
	url.search = "";
	const resp = await c.env.ASSETS.fetch(url.toString());
	const out = new Response(resp.body, resp);
	out.headers.set("x-hl-source", "bundled");
	return out;
}
app.get("/data/summary.json", (c) =>
	metaOrAsset(c, "meta/summary.json", "/data/summary.json"),
);
app.get("/data/hospitals.json", (c) =>
	metaOrAsset(c, "meta/hospitals.json", "/data/hospitals.json"),
);
app.get("/data/prices/index.json", pricesIndexHandler);

// XML sitemap — top procedures, top payers, top hospitals, plus the home page.
app.get("/sitemap.xml", async (c) => {
	const SITE = "https://hospitalledger.com";
	// lastmod is the DATA's generation date, not `new Date()`.
	//
	// It used to be `new Date().toISOString().slice(0,10)`, which told crawlers
	// that every URL in the sitemap had changed today — every day, forever. That
	// is not a stale-date bug, it is the opposite one, and it costs more: Google
	// documents that it "uses the <lastmod> value if it's consistently and
	// verifiably (for example by comparing to the last modification of the page)
	// accurate" (developers.google.com/search/docs/crawling-indexing/sitemaps/
	// build-sitemap, checked 2026-08-24). An always-today value fails that
	// comparison on every page, so the signal is discarded wholesale — including
	// for the pages that genuinely did change.
	//
	// This site's pages are renderings of one dataset, so the honest answer to
	// "when did this page last significantly change?" is "when the data was
	// regenerated" — the same timestamp the home page's Dataset node already
	// publishes as `dateModified`. It is stable between refreshes (so Google can
	// verify it), it advances on its own the next time `npm run refresh` runs,
	// and it cannot drift from the page, because it IS the page's source.
	//
	// Read it from LIVE R2, not the build-time bundle: the bundled
	// public/data/summary.json only changes on deploy, while the data refreshes
	// weekly. (A stale bundled copy is exactly how the sitemap served a June
	// lastmod in September.)
	const liveSummary = await readR2Json<{ generated_at?: string }>(
		c.env.HL_MRF_PARSED,
		"meta/summary.json",
	);
	const lastmod = (liveSummary?.generated_at ?? summaryJson.generated_at).slice(
		0,
		10,
	);

	// Hospitals: try R2 prices/index.json first; fall back to static
	// /data/hospitals.json filtered to has_live_mrf=true. No cap — every
	// hospital page belongs in the sitemap (Google allows 50,000 URLs/file).
	let hospitalCcns: string[] = [];
	const pricesIndex = await readR2Json<{ hospitals?: { ccn?: string }[] }>(
		c.env.HL_MRF_PARSED,
		"prices/index.json",
	);
	if (pricesIndex?.hospitals?.length) {
		hospitalCcns = pricesIndex.hospitals
			.map((h) => String(h.ccn ?? ""))
			.filter(Boolean);
	} else if (c.env.ASSETS && typeof c.env.ASSETS.fetch === "function") {
		const url = new URL(c.req.url);
		url.pathname = "/data/hospitals.json";
		url.search = "";
		const resp = await c.env.ASSETS.fetch(url.toString());
		if (resp.ok) {
			const arr = (await resp.json()) as Array<{
				ccn?: string;
				has_live_mrf?: boolean;
			}>;
			hospitalCcns = arr
				.filter((h) => h.has_live_mrf && h.ccn)
				.map((h) => String(h.ccn));
		}
	}

	// Payers: R2 only (no static fallback); skip silently if missing.
	let payerSlugs: string[] = [];
	const payersIndex = await readR2Json<{
		featured?: { slug?: string }[];
		payers?: { slug?: string }[];
	}>(c.env.HL_MRF_PARSED, "aggregates/payers-index.json");
	const payerList = payersIndex?.featured ?? payersIndex?.payers ?? [];
	if (payerList.length) {
		payerSlugs = payerList
			.map((p) => String(p.slug ?? ""))
			.filter(Boolean)
			.slice(0, 100);
	}

	// CPT codes: the full top-5,000 index (bundled snapshot), not just the 103
	// curated homepage codes. Every listed code has a /procedure/:code page.
	const cptCodes = CPT_CODES as string[];

	// States present in the hospital directory (for /hospitals/:state URLs).
	const states = new Set<string>();
	for (const g of Object.values(HOSPITAL_GEO)) {
		if (g?.[1]) states.add(g[1]);
	}

	const urls: string[] = [
		`<url><loc>${SITE}/</loc><lastmod>${lastmod}</lastmod><priority>1.0</priority></url>`,
		`<url><loc>${SITE}/about-the-numbers</loc><lastmod>${lastmod}</lastmod><priority>0.8</priority></url>`,
		`<url><loc>${SITE}/fairness-methodology</loc><lastmod>${lastmod}</lastmod><priority>0.6</priority></url>`,
		`<url><loc>${SITE}/about</loc><lastmod>${lastmod}</lastmod><priority>0.8</priority></url>`,
		`<url><loc>${SITE}/submit</loc><lastmod>${lastmod}</lastmod><priority>0.6</priority></url>`,
		`<url><loc>${SITE}/hospitals</loc><lastmod>${lastmod}</lastmod><priority>0.9</priority></url>`,
	];
	for (const st of [...states].sort()) {
		urls.push(
			`<url><loc>${SITE}/hospitals/${st}</loc><lastmod>${lastmod}</lastmod><priority>0.8</priority></url>`,
		);
	}
	for (const code of cptCodes) {
		urls.push(
			`<url><loc>${SITE}/procedure/${code}</loc><lastmod>${lastmod}</lastmod><priority>0.9</priority></url>`,
		);
	}
	for (const slug of payerSlugs) {
		urls.push(
			`<url><loc>${SITE}/payer/${slug}</loc><lastmod>${lastmod}</lastmod><priority>0.8</priority></url>`,
		);
	}
	for (const ccn of hospitalCcns) {
		urls.push(
			`<url><loc>${SITE}/hospital/${ccn}</loc><lastmod>${lastmod}</lastmod><priority>0.7</priority></url>`,
		);
	}

	const xml = `<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
${urls.join("\n")}
</urlset>`;

	return new Response(xml, {
		headers: {
			"content-type": "application/xml; charset=utf-8",
			"cache-control": "public, max-age=3600",
		},
	});
});

// SSR pages — preserve original URLs (/procedure/:code, /payer/:slug, /hospital/:ccn).
app.get("/procedure/:code", procedurePageHandler);
app.get("/payer/:slug", payerPageHandler);
app.get("/hospital/:ccn", hospitalPageHandler);
app.get("/hospitals", hospitalsIndexHandler);
app.get("/hospitals/:state", hospitalsStateHandler);

// Same-origin Traks routes; see src/lib/traks.ts for why they live in the build.
mountTraks(app);

// SSR home page.
app.get("/", homePageHandler);

// SSR methodology page explaining the gap between CMS-required, live MRF,
// and standardized-price counts. Linked from the home-page hero + Section 03.
app.get("/about-the-numbers", aboutNumbersPageHandler);

// SSR story page: what the site is, how to use it, why it matters, and how
// it was built. Linked from the site footer.
app.get("/about", aboutPageHandler);

// Sources, vintages and coverage for the hospital-page "Fairness & finances" section.
app.get("/fairness-methodology", fairnessMethodologyPageHandler);

// Hospital file submissions: the form + status pages, and the multipart
// upload API behind them (processing itself runs in the fleet — see
// src/routes/api/submissions.ts).
app.get("/submit", submitPageHandler);
app.get("/submit/status/:id", submitStatusPageHandler);
app.post("/api/submissions/init", initSubmission);
app.post("/api/submissions/:id/parts/:n", uploadPart);
app.post("/api/submissions/:id/complete", completeSubmission);
app.post("/api/submissions/:id/abort", abortSubmission);
app.get("/api/submissions/:id/status", submissionStatus);
app.get("/api/submissions/:id/report", submissionReport);
app.get("/api/submissions/:id/normalized", submissionNormalized);
app.post("/api/submissions/:id/verify-site", verifySite);
app.get("/security.txt", (c) => c.redirect("/.well-known/security.txt", 301));

export default app;
