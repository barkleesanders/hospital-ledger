/**
 * GET / — SSR home page.
 *
 * SSR portion: editorial hero, featured spread (hip replacement), trust strip,
 * 4 patient KPIs, "find a price" cards, "how it works", "why this exists",
 * methodology. The dynamic tables (worst offenders, state compliance, facility
 * type bars, cross-hospital CPT search, hospital list) hydrate from the
 * client-side bundle at /home-client.js, which fetches /data/summary.json,
 * /data/hospitals.json, /api/prices-index, and /api/cpt-index lazily.
 *
 * Replaces site/index.html.
 */

import type { Context } from "hono";
import { Layout } from "../components/Layout";
import { ProcedureCarousel } from "../components/ProcedureCarousel";
import { FaqAskRow } from "../faq/faq-section";
import type { Env } from "../index";
import { priceCoverage } from "../lib/price-coverage";
import {
	bundledSummary,
	loadSummary,
	REGISTRY_TRACKED_FACILITIES,
	type Summary,
} from "../lib/site-data";

const fmt = (n: number) => n.toLocaleString("en-US");

/** Exported so the "Ask anything" corpus (src/faq/faq-corpus.ts) renders the served copy. */
export function homePage(url: string, SITE_COUNTS: Summary = bundledSummary) {
	const totalFacilities = SITE_COUNTS.total_facilities ?? 5426;
	const cmsRequiredTotal = SITE_COUNTS.cms_required_total;
	const liveMrfRequired = SITE_COUNTS.compliant;
	const standardizedPriceHospitals =
		SITE_COUNTS.standardized_price_hospitals ??
		SITE_COUNTS.standardized_price_index_hospitals ??
		4358;
	const coverage = priceCoverage(SITE_COUNTS);
	const parsedMrfOutputs =
		SITE_COUNTS.standardized_price_index_hospitals ?? 4427;
	const parseHours = Math.round((parsedMrfOutputs * 77) / 60);
	const findHours = Math.round((cmsRequiredTotal * 5) / 60);
	const totalHours =
		parseHours + findHours + 120 + 250 + 50 + 30 + 10 + 40 + 300;
	const standardizedPriceRows = SITE_COUNTS.standardized_price_rows ?? 75126977;
	const cptIndexedRows = SITE_COUNTS.cpt_indexed_rows ?? 15830405;
	const updatedDate = SITE_COUNTS.generated_at.slice(0, 10);
	return (
		<Layout
			title="Hospital Ledger — what the law required hospitals to charge"
			description={`Search U.S. hospital prices for free. Every price comes from the hospital's own published price file, checked against the hospital that posted it: ${fmt(standardizedPriceHospitals)} hospitals with searchable prices. Prices aren't quotes — what you pay depends on your plan. CC0 data, no signup.`}
			ogTitle="Hospital Ledger"
			url={url}
			scriptSrc={["/cpt-names.js", "/home-client.js", "/procedure-carousel.js"]}
			stylesheets={["/faq.css"]}
			moduleScripts={["/faq-island.js"]}
			summary={SITE_COUNTS}
		>
			<header class="border-b border-zinc-800 bg-gradient-to-b from-zinc-900 to-zinc-950">
				<div class="mx-auto max-w-6xl px-4 sm:px-6 pt-8 pb-10 sm:pt-10 sm:pb-12 md:pt-14 md:pb-16">
					<div class="flex items-center gap-3 text-xs uppercase tracking-widest text-emerald-400">
						<span class="inline-block w-2 h-2 rounded-full bg-emerald-400 animate-pulse" />
						<span>Hospital Ledger</span>
						<span class="text-zinc-600">·</span>
						<span class="text-zinc-500">
							Free forever · No signup · No cookies
						</span>
					</div>

					<h1 class="mt-5 serif text-4xl sm:text-5xl md:text-6xl lg:text-7xl leading-[1.05] tracking-tight max-w-4xl">
						What does your hospital <em class="text-emerald-300">actually</em>{" "}
						charge?
					</h1>
					<p class="mt-5 text-base sm:text-lg md:text-xl text-zinc-300 max-w-2xl leading-snug">
						Compare prices from{" "}
						<span
							id="hero-hospital-count"
							class="font-semibold text-white tab-num"
						>
							{fmt(standardizedPriceHospitals)}
						</span>{" "}
						U.S. hospitals. Every price comes straight from that hospital's
						own published price file — the file federal law requires it to
						post.
					</p>
					<p class="mt-4 text-base sm:text-lg md:text-xl text-zinc-400 max-w-2xl leading-snug">
						How it works: CMS makes hospitals post their prices, but it
						doesn't collect them in one place — each file sits on its own
						hospital's website, in its own format. We find each hospital's
						file, verify it is the live one, and convert it into one
						standard format you can search.
					</p>
					<p
						id="coverage-gap"
						class="mt-4 text-base sm:text-lg md:text-xl text-zinc-400 max-w-2xl leading-snug"
					>
						The law covers{" "}
						<span
							id="hero-required-visible"
							class="font-semibold text-white tab-num"
						>
							{fmt(cmsRequiredTotal)}
						</span>{" "}
						hospitals, and we have verified a live file for{" "}
						<span
							id="hero-live-mrf-count"
							class="font-semibold text-white tab-num"
						>
							{fmt(liveMrfRequired)}
						</span>{" "}
						of them.
						{coverage ? (
							<>
								{" "}
								<span class="font-semibold text-white tab-num">
									{fmt(coverage.required_live_price_hospitals)}
								</span>{" "}
								of those have prices you can search here — the other{" "}
								<span class="font-semibold text-white tab-num">
									{fmt(
										coverage.required_live_zero_price_hospitals +
											coverage.required_live_unindexed_hospitals,
									)}
								</span>{" "}
								are in the index without prices yet, or not yet indexed.
								Another{" "}
								<span class="font-semibold text-white tab-num">
									{fmt(coverage.price_hospitals_outside_required_live)}
								</span>{" "}
								hospitals post a file even though they aren't on CMS's
								required list:{" "}
								<span class="font-semibold text-white tab-num">
									{fmt(coverage.required_live_price_hospitals)}
								</span>{" "}
								+{" "}
								<span class="font-semibold text-white tab-num">
									{fmt(coverage.price_hospitals_outside_required_live)}
								</span>{" "}
								is the{" "}
								<span class="font-semibold text-white tab-num">
									{fmt(standardizedPriceHospitals)}
								</span>{" "}
								in the headline.
							</>
						) : null}{" "}
						Our registry tracks{" "}
						<span class="font-semibold text-white tab-num">
							{fmt(REGISTRY_TRACKED_FACILITIES)}
						</span>{" "}
						facilities in all — more than the{" "}
						<span class="font-semibold text-white tab-num">
							{fmt(totalFacilities)}
						</span>{" "}
						on CMS's list — and the ones not here yet are still being
						found and checked.
					</p>
					{/* "Ask anything" — the first interactive control on the page, in the
					    same column as the lead paragraph (max-w-2xl). The hero's own CTA
					    buttons sit under the carousel and the KPI cards, below the fold on
					    a phone, so the row lives here, where a visitor's eye lands first. */}
					<div class="mt-5 max-w-2xl">
						<FaqAskRow variant="hero" />
					</div>
					<p class="mt-5 text-sm sm:text-base text-zinc-400 max-w-2xl leading-relaxed">
						<span class="font-semibold text-zinc-200">How we count:</span> the
						headline number counts only hospitals whose file gave us at least
						one usable price, and an entry with no prices doesn't mean the
						hospital broke the rule — its file may have failed to download
						or parse, and those are still being investigated. The index
						holds{" "}
						<span class="tab-num text-zinc-200">
							{fmt(standardizedPriceRows)}
						</span>{" "}
						prices. The full counts are in{" "}
						<a
							href="/data/summary.json"
							class="underline hover:text-emerald-300"
						>
							/data/summary.json
						</a>{" "}
						and{" "}
						<a
							href="/api/prices-index"
							class="underline hover:text-emerald-300"
						>
							/api/prices-index
						</a>
						{coverage ? (
							<>
								; the method and the hospital-by-hospital breakdown are
								in{" "}
								<a
									href="/about-the-numbers"
									class="underline hover:text-emerald-300"
								>
									/about-the-numbers
								</a>{" "}
								and{" "}
								<a
									href="/api/coverage"
									class="underline hover:text-emerald-300"
								>
									/api/coverage
								</a>
							</>
						) : (
							<>
								{" "}
								— a consistent hospital-by-hospital breakdown isn't
								available yet
							</>
						)}
						. For scale, the American Hospital Association counts 6,100 U.S.
						hospitals, and CMS says the rule reaches over 7,000 licensed
						facilities.
					</p>
					
					<p class="mt-6 max-w-2xl border-t border-zinc-800 pt-4 text-sm text-zinc-400 leading-relaxed">
						<span class="font-semibold text-zinc-200">Disclaimer:</span> prices
						are reproduced as published in each hospital's machine-readable file
						and may be incomplete, outdated, or inconsistent. They are not a
						quote and not a guarantee of cost — what you actually pay depends on
						your insurance, the specific services, and negotiated rates. Always
						confirm directly with the hospital and your insurer before relying
						on any figure here. Hospital Ledger is an independent
						public-interest project, not affiliated with CMS, HHS, or any
						hospital.
					</p>

					<ProcedureCarousel />

					<div class="mt-6 grid grid-cols-2 md:grid-cols-4 gap-3 text-xs text-zinc-400">
						<div class="flex items-start gap-2">
							<svg
								class="w-4 h-4 mt-0.5 text-emerald-400 shrink-0"
								fill="none"
								stroke="currentColor"
								stroke-width="2"
								viewBox="0 0 24 24"
								aria-hidden="true"
							>
								<path
									d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z"
									stroke-linecap="round"
									stroke-linejoin="round"
								/>
							</svg>
							<span>Free forever, no signup</span>
						</div>
						<div class="flex items-start gap-2">
							<svg
								class="w-4 h-4 mt-0.5 text-emerald-400 shrink-0"
								fill="none"
								stroke="currentColor"
								stroke-width="2"
								viewBox="0 0 24 24"
								aria-hidden="true"
							>
								<path
									d="M12 15v2m-6 4h12a2 2 0 002-2v-6a2 2 0 00-2-2H6a2 2 0 00-2 2v6a2 2 0 002 2zm10-10V7a4 4 0 00-8 0v4h8z"
									stroke-linecap="round"
									stroke-linejoin="round"
								/>
							</svg>
							<span>Cookieless analytics — no ad trackers</span>
						</div>
						<div class="flex items-start gap-2">
							<svg
								class="w-4 h-4 mt-0.5 text-emerald-400 shrink-0"
								fill="none"
								stroke="currentColor"
								stroke-width="2"
								viewBox="0 0 24 24"
								aria-hidden="true"
							>
								<path
									d="M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z"
									stroke-linecap="round"
									stroke-linejoin="round"
								/>
							</svg>
							<span>Built from each hospital's MRF (45 CFR § 180)</span>
						</div>
						<div class="flex items-start gap-2">
							<svg
								class="w-4 h-4 mt-0.5 text-emerald-400 shrink-0"
								fill="none"
								stroke="currentColor"
								stroke-width="2"
								viewBox="0 0 24 24"
								aria-hidden="true"
							>
								<path
									d="M10 20l4-16m4 4l4 4-4 4M6 16l-4-4 4-4"
									stroke-linecap="round"
									stroke-linejoin="round"
								/>
							</svg>
							<span>Open source · CC0 public data</span>
						</div>
					</div>

					<div class="mt-8 grid grid-cols-1 sm:grid-cols-2 md:grid-cols-4 gap-3">
						<div class="rounded-lg bg-zinc-900 border border-zinc-800 p-4">
							<div class="text-xs uppercase tracking-wider text-zinc-500">
								Hospitals · with prices
							</div>
							<div
								id="kpi-patient-hospitals"
								class="mt-1 text-3xl font-semibold tab-num text-emerald-300"
							>
								{fmt(standardizedPriceHospitals)}
							</div>
							<div class="text-xs text-zinc-500 mt-1">
								with searchable prices
							</div>
						</div>
						<div class="rounded-lg bg-zinc-900 border border-zinc-800 p-4">
							<div class="text-xs uppercase tracking-wider text-zinc-500">
								Procedures
							</div>
							<div
								id="kpi-patient-procedures"
								class="mt-1 text-3xl font-semibold tab-num text-emerald-300"
							>
								5,000
							</div>
							<div class="text-xs text-zinc-500 mt-1">
								comparable across hospitals
							</div>
						</div>
						<div class="rounded-lg bg-zinc-900 border border-zinc-800 p-4">
							<div class="text-xs uppercase tracking-wider text-zinc-500">
								Insurance plans
							</div>
							<div
								id="kpi-patient-payers"
								class="mt-1 text-3xl font-semibold tab-num text-emerald-300"
							>
								200+
							</div>
							<div class="text-xs text-zinc-500 mt-1">
								canonical brands · 21,600+ raw plan names
							</div>
						</div>
						<div class="rounded-lg bg-zinc-900 border border-zinc-800 p-4">
							<div class="text-xs uppercase tracking-wider text-zinc-500">
								Cost
							</div>
							<div class="mt-1 text-3xl font-semibold tab-num text-emerald-300">
								$0
							</div>
							<div class="text-xs text-zinc-500 mt-1">
								always free, public benefit
							</div>
						</div>
					</div>
					<div class="hidden">
						<span id="kpi-compliance">—</span>
						<span id="kpi-missing">—</span>
						<span id="kpi-enforcement">—</span>
						<span id="kpi-actions">—</span>
						<span id="hero-required">{fmt(cmsRequiredTotal)}</span>
					</div>

					<div class="mt-8 flex flex-wrap gap-3 text-sm">
						<a
							href="#for-patients"
							class="rounded-md bg-emerald-500 px-5 py-2.5 font-medium text-zinc-950 hover:bg-emerald-400 transition"
						>
							Find a price →
						</a>
						<a
							href="#how-it-works"
							class="rounded-md border border-zinc-700 px-5 py-2.5 text-zinc-200 hover:bg-zinc-800 transition"
						>
							How it works
						</a>
						<a
							href="#methodology"
							class="rounded-md border border-zinc-700 px-5 py-2.5 text-zinc-200 hover:bg-zinc-800 transition"
						>
							Where this data comes from
						</a>
						<a
							href="/submit"
							class="rounded-md border border-emerald-700 px-5 py-2.5 text-emerald-200 hover:bg-emerald-950 transition"
						>
							For hospitals: submit your file →
						</a>
					</div>
				</div>
			</header>

			<main class="mx-auto max-w-6xl px-4 sm:px-6 py-8 sm:py-10 space-y-10 sm:space-y-12">
				<section
					id="for-patients"
					class="rounded-xl border border-emerald-700/30 bg-gradient-to-br from-emerald-950/30 to-zinc-900/40 p-4 sm:p-6 fade-in"
				>
					<div class="section-rule">
						<span class="num">01</span>
						<span class="label">Find a price</span>
						<span class="line" />
					</div>
					<h2 class="serif text-2xl sm:text-3xl md:text-4xl mb-2">
						Three ways to start.
					</h2>
					<p class="text-zinc-400 mb-5 max-w-2xl">
						Search by what you need, your insurance, or the hospital you're
						going to. Every price is straight from that hospital's own published
						file.
					</p>
					<div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
						<form
							id="by-proc-form"
							class="rounded-lg border border-zinc-800 bg-zinc-950/60 p-4 lift min-w-0"
							autocomplete="off"
						>
							<div class="flex items-center gap-2 mb-1">
								<span class="num-step text-xs">A.</span>
								<span class="text-xs uppercase tracking-wider text-zinc-400">
									What you need
								</span>
							</div>
							<label
								for="by-proc-input"
								class="block serif text-xl mb-1 text-zinc-100"
							>
								A procedure or test
							</label>
							<div class="text-sm text-zinc-400 mb-3">
								Type the name (<em>"colonoscopy"</em>) or the CPT/HCPCS code (
								<code class="mono text-emerald-300">45378</code>).
							</div>
							<div class="flex gap-2 min-w-0">
								<input
									id="by-proc-input"
									type="search"
									name="procedure_query"
									list="proc-suggestions"
									placeholder="colonoscopy, MRI, 99213…"
									required
									autocomplete="off"
									autocorrect="off"
									autocapitalize="off"
									spellcheck={false}
									inputmode="search"
									data-1p-ignore="true"
									data-lpignore="true"
									data-form-type="other"
									class="flex-1 min-w-0 rounded-md border border-zinc-700 bg-zinc-900 px-3 py-2 text-sm"
								/>
								<button
									type="submit"
									class="shrink-0 rounded-md bg-emerald-600 hover:bg-emerald-500 px-3 py-2 text-sm font-medium"
								>
									Compare
								</button>
							</div>
							<datalist id="proc-suggestions" />
							<div
								id="by-proc-msg"
								class="mt-2 text-xs text-zinc-500 min-h-4"
							/>
						</form>
						<form
							id="by-payer-form"
							class="rounded-lg border border-zinc-800 bg-zinc-950/60 p-4 lift min-w-0"
						>
							<div class="flex items-center gap-2 mb-1">
								<span class="num-step text-xs">B.</span>
								<span class="text-xs uppercase tracking-wider text-zinc-400">
									What you have
								</span>
							</div>
							<label
								for="by-payer-select"
								class="block serif text-xl mb-1 text-zinc-100"
							>
								Your insurance
							</label>
							<div class="text-sm text-zinc-400 mb-3">
								See every hospital that has a negotiated rate with your plan.
							</div>
							<div class="flex gap-2 min-w-0">
								<select
									id="by-payer-select"
									required
									class="flex-1 min-w-0 rounded-md border border-zinc-700 bg-zinc-900 px-3 py-2 text-sm"
								>
									<option value="">Loading insurers…</option>
								</select>
								<button
									type="submit"
									class="shrink-0 rounded-md bg-emerald-600 hover:bg-emerald-500 px-3 py-2 text-sm font-medium"
								>
									Go
								</button>
							</div>
						</form>
						<form
							id="by-hosp-form"
							class="rounded-lg border border-zinc-800 bg-zinc-950/60 p-4 lift min-w-0"
						>
							<div class="flex items-center gap-2 mb-1">
								<span class="num-step text-xs">C.</span>
								<span class="text-xs uppercase tracking-wider text-zinc-400">
									Where you're going
								</span>
							</div>
							<label
								for="by-hosp-input"
								class="block serif text-xl mb-1 text-zinc-100"
							>
								A specific hospital
							</label>
							<div class="text-sm text-zinc-400 mb-3">
								Get its compliance grade plus its top procedure prices.
							</div>
							<div class="flex gap-2 min-w-0">
								<input
									id="by-hosp-input"
									type="text"
									placeholder="Hospital name or 6-character ID"
									class="flex-1 min-w-0 rounded-md border border-zinc-700 bg-zinc-900 px-3 py-2 text-sm"
								/>
								<button
									type="submit"
									class="shrink-0 rounded-md bg-emerald-600 hover:bg-emerald-500 px-3 py-2 text-sm font-medium"
								>
									Find
								</button>
							</div>
						</form>
					</div>
					<p class="mt-4 text-xs text-zinc-500">
						Every price comes straight from the hospital's own published
						price file. The "cash price" is the discount for paying yourself
						that the law makes them publish. What you actually pay depends on
						your plan, your deductible, and your copay.
					</p>
				</section>

				<section id="how-it-works">
					<div class="section-rule">
						<span class="num">02</span>
						<span class="label">How it works</span>
						<span class="line" />
					</div>
					<h2 class="serif text-2xl sm:text-3xl md:text-4xl mb-6">
						Three steps. No fees, no signup.
					</h2>
					<div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4 md:gap-6">
						<div>
							<div class="num-step text-2xl mb-2">01</div>
							<h3 class="serif text-2xl mb-2">Search</h3>
							<p class="text-zinc-400">
								Type a procedure name (<em>"MRI knee"</em>), a CPT code (
								<code class="mono text-emerald-300">73721</code>), an insurer,
								or a hospital. We match it against{" "}
								{fmt(standardizedPriceHospitals)} U.S. hospitals' published
								price files.
							</p>
						</div>
						<div>
							<div class="num-step text-2xl mb-2">02</div>
							<h3 class="serif text-2xl mb-2">Compare</h3>
							<p class="text-zinc-400">
								See the gross price, the cash discount, and the rate every
								insurance plan negotiated — side by side across hundreds of
								hospitals.
							</p>
						</div>
						<div>
							<div class="num-step text-2xl mb-2">03</div>
							<h3 class="serif text-2xl mb-2">Decide</h3>
							<p class="text-zinc-400">
								Pick the hospital that costs less for the procedure you need.
								Bring the price to your appointment if there's a dispute.{" "}
								<span class="text-zinc-500">
									(Always confirm directly — we publish what they published.)
								</span>
							</p>
						</div>
					</div>
				</section>


				<section
					id="financial-assistance"
					class="rounded-xl border border-emerald-700/30 bg-gradient-to-br from-emerald-950/30 to-zinc-900/40 p-4 sm:p-6 fade-in"
				>
					<div class="section-rule">
						<span class="num">03</span>
						<span class="label">Financial assistance</span>
						<span class="line" />
					</div>
					<h2 class="serif text-2xl sm:text-3xl md:text-4xl mb-2">
						You may not have to pay that hospital bill in full. Ask before
						you pay.
					</h2>
					<div class="space-y-3 text-zinc-300 leading-relaxed max-w-3xl">
						<p>
							Most hospitals have to help patients who can't pay. Nonprofit
							hospitals are required to have a written financial assistance
							policy — often called charity care or a Financial Assistance
							Policy (FAP) — and to tell patients about it. Many other
							hospitals offer help too, even when the law does not require
							the same policy.
						</p>
						<p>
							Under those policies, care can be free for patients below an
							income limit, and discounted for patients somewhat above it.
							The limit is usually stated as a percentage of the Federal
							Poverty Guidelines (%FPG) and depends on your household size
							and income. As of Dec 23, 2026, 47.8% of the 5,612 hospitals
							in Hospital Ledger show a verified free-care %FPG threshold —
							for those hospitals, you can see the actual number before you
							apply, not just a promise that help exists.
						</p>
						<p>
							Timing matters. At nonprofit hospitals, you usually have 240
							days from your first bill to apply for financial assistance.
							Do not wait for a collections notice, and do not put the bill
							on a credit card or sign a payment plan before you ask —
							applying first can reduce or erase the balance, and a payment
							plan can lock in an amount you never owed.
						</p>
					</div>
					<ul class="mt-4 space-y-2 text-zinc-300 leading-relaxed max-w-3xl list-disc pl-5">
						<li>
							<strong>Check the hospital first.</strong> Look up the hospital
							that billed you and see its free-care and discount thresholds,
							if verified.
						</li>
						<li>
							<strong>Apply in writing and keep copies.</strong> A written
							application creates a record. Keep copies of everything you
							send and note every name, date, and call.
						</li>
						<li>
							<strong>Ask for a pause.</strong> While your application is
							pending, ask the hospital to pause billing and collections
							activity on the account.
						</li>
						<li>
							<strong>If you are denied, ask why — in writing.</strong> You
							can appeal, add missing documents, and ask what income limit
							was applied to you.
						</li>
					</ul>
					<p class="mt-5">
						<a
							href="#search"
							class="inline-block rounded-md bg-emerald-600 hover:bg-emerald-500 px-4 py-2 text-sm font-medium text-white"
						>
							Search for your hospital →
						</a>
					</p>
					<p class="mt-2 text-sm text-zinc-400">
						Find your hospital, see what help it offers, and get step-by-step
						instructions to apply.
					</p>
					<p class="mt-3 text-xs text-zinc-400 leading-relaxed max-w-3xl">
						Policies change, and the hospital's determination controls.
						Hospital Ledger shows verified policy terms where held and
						explains how to ask where they are not. This is general
						information, not legal or financial advice.
					</p>
				</section>

				<section
					id="why"
					class="grid grid-cols-1 md:grid-cols-3 gap-4 md:gap-6"
				>
					<div class="md:col-span-2">
						<div class="section-rule">
							<span class="num">04</span>
							<span class="label">Why this exists</span>
							<span class="line" />
						</div>
						<h2 class="serif text-2xl sm:text-3xl md:text-4xl mb-3">
							The law's been on the books since 2021. The database wasn't.
						</h2>
						<ul class="space-y-3 text-zinc-300 leading-relaxed">
							<li class="flex gap-3">
								<span class="text-emerald-400 mt-1">▸</span>
								<span>
									Under{" "}
									<a
										href="https://www.ecfr.gov/current/title-45/subtitle-A/subchapter-E/part-180"
										class="text-emerald-300 underline"
									>
										45 CFR § 180
									</a>
									, every hospital the rule covers must publish a
									price file — gross charges, cash prices,
									negotiated rates, and min/max — free, public, no signup.
								</span>
							</li>
							<li class="flex gap-3">
								<span class="text-emerald-400 mt-1">▸</span>
								<span>
									Hospitals publish files in many different formats. We have
									verified a live file for{" "}
									<span class="tab-num">{fmt(liveMrfRequired)}</span> of the{" "}
									<span class="tab-num">{fmt(cmsRequiredTotal)}</span>{" "}
									hospitals the law covers. Separately, prices are live here
									for{" "}
									<span class="tab-num">{fmt(standardizedPriceHospitals)}</span>{" "}
									hospitals.
								</span>
							</li>
							<li class="flex gap-3">
								<span class="text-emerald-400 mt-1">▸</span>
								<span>
									A working file link and a searchable price are two different
									things. We measure the gap hospital by hospital, not by
									subtracting totals that count different groups. See{" "}
									<a
										href="/about-the-numbers"
										class="text-emerald-300 underline"
									>
										/about-the-numbers
									</a>{" "}
									for the live breakdown.
								</span>
							</li>
							<li class="flex gap-3">
								<span class="text-emerald-400 mt-1">▸</span>
								<span>
									Mark Cuban built{" "}
									<a
										href="https://costplusdrugs.com"
										class="text-emerald-300 underline"
									>
										Cost Plus Drugs
									</a>{" "}
									for the same reason — pricing transparency in healthcare.
									We're doing it for hospitals.
								</span>
							</li>
						</ul>
					</div>
					<aside class="rounded-lg border border-zinc-800 bg-zinc-900 p-5">
						<div class="text-xs uppercase text-zinc-500 tracking-wider">
							Penalty for non-compliance
						</div>
						<div class="mt-2 text-zinc-100">
							<strong>$300/day</strong> for hospitals ≤30 beds.
							<br />
							<strong>Up to $5,500/day</strong> for hospitals &gt;550 beds.
							<br />
							<span class="text-zinc-400 text-sm">
								42 USC § 300gg-18 · 45 CFR § 180.90
							</span>
						</div>
						<hr class="my-4 border-zinc-800" />
						<div class="text-xs uppercase text-zinc-500 tracking-wider">
							CMS escalation ladder
						</div>
						<ol class="mt-2 text-sm text-zinc-300 space-y-1 list-decimal pl-4">
							<li>Warning Notice</li>
							<li>Corrective Action Plan (CAP) Request</li>
							<li>Civil Monetary Penalty (CMP)</li>
							<li>Closure Notice</li>
						</ol>
					</aside>
				</section>

				<section
					id="how-we-built-this"
					class="rounded-xl border border-emerald-700/30 bg-gradient-to-br from-emerald-950/30 to-zinc-900/40 p-4 sm:p-6 fade-in"
				>
					<div class="section-rule">
						<span class="num">05</span>
						<span class="label">How we built this</span>
						<span class="line" />
					</div>
					<h2 class="serif text-2xl sm:text-3xl md:text-4xl mb-3">
						Three days to launch. Rebuilt deeper.{" "}
						<em class="text-emerald-300">
							~{Math.round(totalHours / 2080)} person-years
						</em>{" "}
						of human work — updated daily.
					</h2>
					<p class="text-zinc-300 max-w-3xl leading-relaxed">
						Hospital Ledger launched in May 2026 from a three-day build by two
						AI coding agents —{" "}
						<a
							class="text-emerald-300 underline"
							href="https://www.anthropic.com/claude-code"
						>
							Claude Code
						</a>{" "}
						and{" "}
						<a
							class="text-emerald-300 underline"
							href="https://github.com/openai/codex"
						>
							OpenAI Codex
						</a>{" "}
						— working in parallel under one operator. In September 2026 the
						dataset was rebuilt from scratch at greater depth — a 5,000-code CPT
						index, payer files, CMS enforcement records — and put on an
						autonomous pipeline that keeps it current: pricing waves re-ingest
						changed hospital files every day, and compliance is re-verified
						every week. The headline number isn't a vibe — it's a sum of real
						per-step rates a competent analyst with Excel, Power Query, and
						Python would actually hit. Every hospital labels "gross charge",
						"cash price", "negotiated rate", and "CPT code" differently; the CMS
						rule mandates the data points, not the column names. So every file
						is a new schema-mapping problem.
					</p>

					<div class="mt-5 rounded-lg border border-zinc-800 bg-zinc-950/60 p-4 sm:p-5">
						<div class="text-xs uppercase tracking-wider text-emerald-400 mb-3">
							Show the math (per step, defensible rates)
						</div>
						<div class="overflow-x-auto">
							<table class="w-full text-sm tab-num">
								<thead class="text-zinc-500 text-left">
									<tr class="border-b border-zinc-800">
										<th class="py-2 pr-3 font-medium">Step</th>
										<th class="py-2 pr-3 font-medium">Volume</th>
										<th class="py-2 pr-3 font-medium">Per-unit rate (human)</th>
										<th class="py-2 pr-3 font-medium text-right">Hours</th>
									</tr>
								</thead>
								<tbody class="text-zinc-300 divide-y divide-zinc-800/60">
									<tr>
										<td class="py-2 pr-3">
											Parse each MRF (download · open · map columns · normalize
											· QA)
										</td>
										<td class="py-2 pr-3">
											{fmt(parsedMrfOutputs)} parsed outputs;{" "}
											{fmt(standardizedPriceHospitals)} with rows
										</td>
										<td class="py-2 pr-3">
											~77 min avg (90% × 66 min clean + 10% × 180 min hard)
										</td>
										<td class="py-2 pr-3 text-right text-emerald-300">
											{fmt(parseHours)}
										</td>
									</tr>
									<tr>
										<td class="py-2 pr-3">
											Find candidate MRF URLs from CMS + transparency pages
										</td>
										<td class="py-2 pr-3">{fmt(cmsRequiredTotal)} hospitals</td>
										<td class="py-2 pr-3">~5 min / hospital</td>
										<td class="py-2 pr-3 text-right text-emerald-300">
											{fmt(findHours)}
										</td>
									</tr>
									<tr>
										<td class="py-2 pr-3">
											Probe URLs for liveness (curl / browser open)
										</td>
										<td class="py-2 pr-3">7,191 URLs</td>
										<td class="py-2 pr-3">~1 min / URL</td>
										<td class="py-2 pr-3 text-right text-emerald-300">120</td>
									</tr>
									<tr>
										<td class="py-2 pr-3">
											Rediscover dead links by hunting each hospital's site
										</td>
										<td class="py-2 pr-3">~1,000 dead/missing</td>
										<td class="py-2 pr-3">~15 min each</td>
										<td class="py-2 pr-3 text-right text-emerald-300">250</td>
									</tr>
									<tr>
										<td class="py-2 pr-3">
											Canonicalize payer names (Aetna vs AETNA vs Aetna Health
											Inc.)
										</td>
										<td class="py-2 pr-3">68,528 raw rows</td>
										<td class="py-2 pr-3">
											~250 wpm reading + ~500 unique merges
										</td>
										<td class="py-2 pr-3 text-right text-emerald-300">50</td>
									</tr>
									<tr>
										<td class="py-2 pr-3">
											Validate CPT / HCPCS codes against AMA reference
										</td>
										<td class="py-2 pr-3">5,000 codes</td>
										<td class="py-2 pr-3">
											~3 codes / min spot-check + cleanup
										</td>
										<td class="py-2 pr-3 text-right text-emerald-300">30</td>
									</tr>
									<tr>
										<td class="py-2 pr-3">
											Ingest + link CMS enforcement actions to CCNs
										</td>
										<td class="py-2 pr-3">8,642 records</td>
										<td class="py-2 pr-3">structured CSV, mostly automated</td>
										<td class="py-2 pr-3 text-right text-emerald-300">10</td>
									</tr>
									<tr>
										<td class="py-2 pr-3">
											Build the cross-hospital price index (joins, dedup,
											pivots)
										</td>
										<td class="py-2 pr-3">
											{fmt(cptIndexedRows)} CPT / HCPCS rows
										</td>
										<td class="py-2 pr-3">
											Excel/Power Query at solo-analyst pace
										</td>
										<td class="py-2 pr-3 text-right text-emerald-300">40</td>
									</tr>
									<tr>
										<td class="py-2 pr-3">
											Design + build the SSR site, API, search, charts
										</td>
										<td class="py-2 pr-3">7 page types, 10 API endpoints</td>
										<td class="py-2 pr-3">solo full-stack dev</td>
										<td class="py-2 pr-3 text-right text-emerald-300">300</td>
									</tr>
									<tr class="bg-emerald-950/20 font-semibold">
										<td class="py-2 pr-3">Total</td>
										<td class="py-2 pr-3"></td>
										<td class="py-2 pr-3 text-zinc-400">
											≈ 2,080 hr / person-year (full-time)
										</td>
										<td class="py-2 pr-3 text-right text-emerald-300">
											~{fmt(totalHours)}
										</td>
									</tr>
								</tbody>
							</table>
						</div>
						<p class="mt-3 text-xs text-zinc-500">
							≈{" "}
							<span class="text-emerald-300">
								{(totalHours / 2080).toFixed(2)} person-years
							</span>{" "}
							at 40 hr/week fully-utilized, or roughly{" "}
							<span class="text-emerald-300">
								{Math.floor(totalHours / 1040)}–{Math.ceil(totalHours / 1040)}{" "}
								calendar years
							</span>{" "}
							for one analyst working a sustainable 20 hr/week on the side. And
							that is just the build — keeping it current never ends: the
							pipeline re-checks dozens of hospitals every night and re-verifies
							compliance weekly, work a human team would have to staff forever.
							The 99 GB of raw MRF data is too large to retype — nobody types
							it; they normalize. The cost is mapping, not keystrokes. Reading
							speed (~250 wpm) and typing speed (~40 wpm) only show up inside
							the per-MRF column-mapping pass and the payer-name
							canonicalization row.
						</p>
					</div>

					<div class="mt-5 rounded-lg border border-zinc-800 bg-zinc-950/60 p-4 sm:p-5">
						<div class="text-xs uppercase tracking-wider text-emerald-400 mb-3">
							What this would cost if I charged for it
						</div>
						<div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
							<div class="rounded-lg border border-zinc-800 bg-zinc-900/60 p-4">
								<div class="text-xs uppercase tracking-wider text-zinc-500">
									If a contracting firm built it
								</div>
								<div class="mt-2 text-xl sm:text-3xl font-semibold tab-num text-zinc-100">
									~${fmt(Math.round((totalHours * 100) / 1000) * 1000)}
								</div>
								<div class="text-xs text-zinc-500 mt-2 leading-relaxed">
									{fmt(totalHours)} hr × $100/hr — the midpoint of published US
									healthcare data-analyst freelance rates ($93–$160/hr per{" "}
									<a
										class="underline hover:text-zinc-300"
										href="https://www.ziprecruiter.com/Salaries/Healthcare-Data-Analytics-Salary"
									>
										ZipRecruiter
									</a>{" "}
									+{" "}
									<a
										class="underline hover:text-zinc-300"
										href="https://golance.com/hiring/best-freelance-data-analysts-hourly-rate"
									>
										goLance 2026
									</a>
									). Senior healthcare specialists quote ~$200/hr — that's a $
									{((totalHours * 200) / 1000000).toFixed(2)}M build.
								</div>
							</div>
							<div class="rounded-lg border border-zinc-800 bg-zinc-900/60 p-4">
								<div class="text-xs uppercase tracking-wider text-zinc-500">
									Commercial alternative
								</div>
								<div class="mt-2 text-xl sm:text-3xl font-semibold tab-num text-zinc-100">
									"Contact sales"
								</div>
								<div class="text-xs text-zinc-500 mt-2 leading-relaxed">
									Every aggregator selling this data (
									<a
										class="underline hover:text-zinc-300"
										href="https://turquoise.health/"
									>
										Turquoise Health
									</a>
									,{" "}
									<a
										class="underline hover:text-zinc-300"
										href="https://www.serifhealth.com/"
									>
										Serif Health
									</a>
									, PayerPrice, Trilliant) hides pricing behind a sales call.
									None publishes a number on its public site. The absence is the
									answer.
								</div>
							</div>
							<div class="rounded-lg border border-emerald-700/50 bg-emerald-950/30 p-4">
								<div class="text-xs uppercase tracking-wider text-emerald-300">
									What we charge
								</div>
								<div class="mt-2 text-xl sm:text-3xl font-semibold tab-num text-emerald-300">
									$0
								</div>
								<div class="text-xs text-zinc-400 mt-2 leading-relaxed">
									Free forever. CC0 public-domain data. AGPLv3 code. No signup,
									no API key, no rate-limited tier. The full dataset and the
									full source — including the search, the API, and the
									cross-hospital price index — are <em>and will stay</em> free.
								</div>
							</div>
						</div>
						<p class="mt-4 text-xs text-zinc-500 max-w-3xl">
							The hospitals were already legally required to publish this data{" "}
							<a
								class="underline hover:text-zinc-300"
								href="https://www.ecfr.gov/current/title-45/subtitle-A/subchapter-E/part-180"
							>
								under 45 CFR § 180
							</a>
							. Aggregating it into one queryable place doesn't make it ours to
							sell — it just makes it actually usable.
						</p>
					</div>

					<div class="mt-6 grid grid-cols-1 sm:grid-cols-2 md:grid-cols-4 gap-3 text-sm">
						<div class="rounded-lg bg-zinc-950/50 border border-zinc-800 p-4">
							<div class="text-xs uppercase tracking-wider text-zinc-500">
								Raw data processed
							</div>
							<div class="mt-1 text-2xl font-semibold tab-num text-emerald-300">
								99 GB
							</div>
							<div class="text-xs text-zinc-500 mt-1">
								MRF data processed for the September 2026 rebuild
							</div>
						</div>
						<div class="rounded-lg bg-zinc-950/50 border border-zinc-800 p-4">
							<div class="text-xs uppercase tracking-wider text-zinc-500">
								MRFs parsed
							</div>
							<div class="mt-1 text-2xl font-semibold tab-num text-emerald-300">
								{fmt(parsedMrfOutputs)}
							</div>
							<div class="text-xs text-zinc-500 mt-1">
								{fmt(standardizedPriceHospitals)} of them have prices live here
							</div>
						</div>
						<div class="rounded-lg bg-zinc-950/50 border border-zinc-800 p-4">
							<div class="text-xs uppercase tracking-wider text-zinc-500">
								URLs probed
							</div>
							<div class="mt-1 text-2xl font-semibold tab-num text-emerald-300">
								7,191
							</div>
							<div class="text-xs text-zinc-500 mt-1">
								TPAFS seed + email-domain + Wayback
							</div>
						</div>
						<div class="rounded-lg bg-zinc-950/50 border border-zinc-800 p-4">
							<div class="text-xs uppercase tracking-wider text-zinc-500">
								Enforcement records
							</div>
							<div class="mt-1 text-2xl font-semibold tab-num text-emerald-300">
								8,642
							</div>
							<div class="text-xs text-zinc-500 mt-1">
								CMS warning · CAP · CMP · closure
							</div>
						</div>
					</div>

					<div class="mt-6 grid grid-cols-1 md:grid-cols-2 gap-4">
						<div class="rounded-lg border border-zinc-800 bg-zinc-950/50 p-4">
							<div class="text-xs uppercase tracking-wider text-emerald-400 mb-3">
								The 11-stage pipeline
							</div>
							<ol class="space-y-1.5 text-sm text-zinc-300 list-decimal pl-4">
								<li>
									Seed the CMS hospital universe ({fmt(totalFacilities)}{" "}
									facilities)
								</li>
								<li>Load TPAFS MRF URL seeds, probe each for liveness</li>
								<li>
									Rediscover dead URLs from each hospital's transparency page
								</li>
								<li>Exa web search fallback for the still-missing</li>
								<li>Claude / Codex agent loop on the hardest holdouts</li>
								<li>CMS-HPT marker files + email-domain expansion</li>
								<li>Wayback Machine fallback for vanished URLs</li>
								<li>
									Fetch + parse CSV / JSON / XLSX / ZIP into one unified schema
								</li>
								<li>Ingest CMS enforcement (warning / CAP / CMP / closure)</li>
								<li>Build cross-hospital CPT / HCPCS price index</li>
								<li>SSR site on a Cloudflare Worker + R2 data + JSON API</li>
							</ol>
						</div>
						<div class="rounded-lg border border-zinc-800 bg-zinc-950/50 p-4">
							<div class="text-xs uppercase tracking-wider text-emerald-400 mb-3">
								Why this didn't exist before
							</div>
							<ul class="space-y-2 text-sm text-zinc-300">
								<li class="flex gap-2">
									<span class="text-emerald-400 mt-0.5">▸</span>
									<span>
										Commercial aggregators (Turquoise, PayerPrice, Serif) lock
										the data behind NDAs.
									</span>
								</li>
								<li class="flex gap-2">
									<span class="text-emerald-400 mt-0.5">▸</span>
									<span>
										CMS publishes the rule but doesn't aggregate or verify
										anything.
									</span>
								</li>
								<li class="flex gap-2">
									<span class="text-emerald-400 mt-0.5">▸</span>
									<span>
										Every hospital uses a different format, vendor, and URL
										convention.
									</span>
								</li>
								<li class="flex gap-2">
									<span class="text-emerald-400 mt-0.5">▸</span>
									<span>
										At the September 2026 rebuild, 13.8% of files sat behind
										bot defenses; "compliance" ≠
										"reachable".
									</span>
								</li>
								<li class="flex gap-2">
									<span class="text-emerald-400 mt-0.5">▸</span>
									<span>
										Until LLM agents got good at parsing arbitrary CSV / JSON
										shapes, this scale of normalization wasn't cost-effective
										for one person.
									</span>
								</li>
							</ul>
						</div>
					</div>

					<p class="mt-6 text-sm text-zinc-400 max-w-3xl">
						Built in the open at{" "}
						<a
							class="text-emerald-300 underline"
							href="https://github.com/barkleesanders/hospital-ledger"
							style="overflow-wrap:anywhere"
						>
							github.com/barkleesanders/hospital-ledger
						</a>{" "}
						— ~80 pipeline scripts, ~27,800 lines of Python, ~12,900 lines
						of TypeScript. AGPLv3 code, CC0 data.{" "}
						<span class="text-zinc-500">
							No cookies. No signup. Free forever.
						</span>
					</p>
				</section>

				<section
					id="for-hospitals"
					class="rounded-xl border border-emerald-700/30 bg-gradient-to-br from-emerald-950/30 to-zinc-900/40 p-4 sm:p-6 fade-in"
				>
					<div class="section-rule">
						<span class="num">06</span>
						<span class="label">For hospitals</span>
						<span class="line" />
					</div>
					<h2 class="serif text-2xl sm:text-3xl md:text-4xl mb-2">
						Run a hospital? Send us your file directly.
					</h2>
					<p class="text-zinc-400 mb-4 max-w-2xl">
						Most files reach this database when our harvester finds them on a
						hospital's own website. If yours is hard to find, in a format
						patients can't use, or not posted yet, submit it here instead: free
						processing, a plain-language validation report against the CMS
						template requirements, and a clean CMS-template file built from your
						own data, ready to post.
					</p>
					<p class="text-zinc-400 mb-5 max-w-2xl">
						One thing we won't claim: submitting here does not by itself meet
						the CMS requirement — the file has to live on your hospital's own
						website. The file we hand back is built for exactly that. And if you
						want to be listed from your submission, you can verify your website
						and opt in; the same identity and completeness gates every harvested
						file passes still apply.
					</p>
					<a
						href="/submit"
						class="inline-block rounded-md bg-emerald-500 px-5 py-2.5 font-medium text-zinc-950 hover:bg-emerald-400 transition"
					>
						Submit your price file →
					</a>
				</section>

				<section id="search">
					<h2 class="text-2xl font-semibold tracking-tight">
						Search every hospital
					</h2>
					<p class="text-sm text-zinc-400 mt-1">
						Real-time filter across all{" "}
						<span id="hosp-count">{fmt(totalFacilities)}</span> facilities.{" "}
						<span class="text-zinc-500">
							{fmt(cmsRequiredTotal)} are CMS-required;{" "}
							{fmt(standardizedPriceHospitals)} currently have standardized
							price rows.
						</span>
					</p>
					<div class="mt-4 grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_240px_280px] gap-3">
						<input
							id="q"
							type="search"
							placeholder="Hospital name, city, or CCN…"
							class="min-w-0 w-full rounded-md bg-zinc-900 border border-zinc-700 text-zinc-100 placeholder-zinc-500 px-4 py-3 text-base focus:border-emerald-500 focus:outline-none"
						/>
						<select
							id="state"
							class="min-w-0 w-full rounded-md bg-zinc-900 border border-zinc-700 text-zinc-100 px-3 py-3"
						/>
						<select
							id="status"
							class="min-w-0 w-full rounded-md bg-zinc-900 border border-zinc-700 text-zinc-100 px-3 py-3"
						>
							<option value="">All statuses</option>
							<option value="compliant">✓ Compliant (live MRF)</option>
							<option value="missing">⚠ Missing MRF</option>
							<option value="enforcement">⛔ Under CMS enforcement</option>
							<option value="missing-enforcement">🚨 Missing + Cited</option>
						</select>
					</div>
					<div id="results-count" class="mt-3 text-sm text-zinc-500" />
					<div id="results" class="mt-4 space-y-2" />
				</section>

				<section id="worst">
					<h2 class="text-2xl font-semibold tracking-tight">
						Top 25 worst offenders
					</h2>
					<p class="text-sm text-zinc-400 mt-1">
						CMS-required hospitals with the most enforcement actions{" "}
						<em>and</em> no findable MRF.
					</p>
					<div class="mt-4 rounded-lg border border-zinc-800 overflow-x-auto">
						<table class="min-w-full text-sm">
							<thead class="bg-zinc-900 text-zinc-400">
								<tr>
									<th class="px-4 py-2 text-left font-medium">CCN</th>
									<th class="px-4 py-2 text-left font-medium">Hospital</th>
									<th class="px-4 py-2 text-left font-medium">City, State</th>
									<th class="px-4 py-2 text-right font-medium">CMS actions</th>
								</tr>
							</thead>
							<tbody id="worst-tbody" class="divide-y divide-zinc-800" />
						</table>
					</div>
				</section>

				<section id="states" class="grid grid-cols-1 md:grid-cols-2 gap-8">
					<div>
						<h2 class="text-2xl font-semibold tracking-tight">Worst states</h2>
						<p class="text-sm text-zinc-400 mt-1">
							By share of CMS-required hospitals with a live MRF.
						</p>
						<div class="mt-4 rounded-lg border border-zinc-800 overflow-x-auto">
							<table class="min-w-full text-sm">
								<thead class="bg-zinc-900 text-zinc-400">
									<tr>
										<th class="px-4 py-2 text-left font-medium">State</th>
										<th class="px-4 py-2 text-right font-medium">Total</th>
										<th class="px-4 py-2 text-right font-medium">Live</th>
										<th class="px-4 py-2 text-right font-medium">% live</th>
									</tr>
								</thead>
								<tbody
									id="state-bottom-tbody"
									class="divide-y divide-zinc-800"
								/>
							</table>
						</div>
					</div>
					<div>
						<h2 class="text-2xl font-semibold tracking-tight">
							By facility type
						</h2>
						<p class="text-sm text-zinc-400 mt-1">
							Rural Emergency Hospitals (the newest category) lag furthest.
						</p>
						<div class="mt-4 space-y-3" id="type-bars" />
					</div>
				</section>

				<section
					id="methodology"
					class="rounded-lg border border-zinc-800 bg-zinc-900/60 p-4 sm:p-6"
				>
					<div class="flex flex-col gap-2 md:flex-row md:items-end md:justify-between">
						<div>
							<h2 class="text-2xl font-semibold tracking-tight">
								Sources / methodology
							</h2>
							<p class="text-sm text-zinc-400 mt-1">
								The inputs, checks, and limits are listed here on the site, not
								just in the repo.
							</p>
						</div>
						<a
							href="/data/summary.json"
							class="text-sm text-emerald-400 underline underline-offset-4 hover:text-emerald-300"
						>
							Open the current summary JSON
						</a>
					</div>
					<div class="mt-6 grid grid-cols-1 gap-4 md:grid-cols-3">
						<div class="rounded-lg border border-zinc-800 bg-zinc-950/50 p-4">
							<div class="text-xs uppercase tracking-wider text-emerald-400">
								Primary sources
							</div>
							<ul class="mt-3 space-y-2 text-sm text-zinc-300">
								<li>
									<a
										href="https://data.cms.gov/provider-data/dataset/xubh-q36u"
										class="underline hover:text-zinc-100"
									>
										CMS Hospital General Information
									</a>{" "}
									supplies the hospital universe and CCNs.
								</li>
								<li>
									<a
										href="https://github.com/TPAFS/transparency-data"
										class="underline hover:text-zinc-100"
									>
										TPAFS/transparency-data
									</a>{" "}
									supplies the initial MRF seed URLs.
								</li>
								<li>
									<a
										href="https://data.cms.gov/provider-characteristics/hospitals-and-other-facilities/hospital-price-transparency-enforcement-activities-and-outcomes"
										class="underline hover:text-zinc-100"
									>
										CMS Enforcement Activities
									</a>{" "}
									supplies warning, CAP, CMP, and closure records.
								</li>
								<li>
									<a
										href="https://www.ecfr.gov/current/title-45/subtitle-A/subchapter-E/part-180"
										class="underline hover:text-zinc-100"
									>
										45 CFR § 180
									</a>{" "}
									defines what hospitals are required to publish.
								</li>
							</ul>
						</div>
						<div class="rounded-lg border border-zinc-800 bg-zinc-950/50 p-4">
							<div class="text-xs uppercase tracking-wider text-emerald-400">
								How this was built
							</div>
							<ol class="mt-3 space-y-2 text-sm text-zinc-300 list-decimal pl-4">
								<li>Start with all CMS-required hospitals.</li>
								<li>Join known MRF links from the seed datasets.</li>
								<li>
									Probe URLs live and follow redirects to verify which files
									actually respond.
								</li>
								<li>
									Rediscover missing files from hospital transparency pages when
									the seed is dead.
								</li>
								<li>
									Parse live CSV, JSON, XLSX, ZIP, and wrapper-page formats into
									one schema.
								</li>
								<li>
									Generate the on-site standardized price previews from those
									parsed files.
								</li>
							</ol>
							<p class="mt-3 text-xs text-zinc-500">
								Prices are live on this site for{" "}
								<span
									id="methodology-price-count"
									class="tab-num text-zinc-300"
								>
									{fmt(standardizedPriceHospitals)}
								</span>{" "}
								hospitals; we have verified a live price file for{" "}
								<span
									id="methodology-live-mrf-count"
									class="tab-num text-zinc-300"
								>
									{fmt(liveMrfRequired)}
								</span>{" "}
								of the hospitals the law covers.
							</p>
						</div>
						<div class="rounded-lg border border-zinc-800 bg-zinc-950/50 p-4">
							<div class="text-xs uppercase tracking-wider text-emerald-400">
								What the numbers mean
							</div>
							<ul class="mt-3 space-y-2 text-sm text-zinc-300">
								<li>
									<strong>Verified live file</strong> (the API's legacy{" "}
									<code>compliant</code> field) means a file URL was found and
									verified, not that CMS has determined legal compliance.
								</li>
								<li>
									<strong>Missing</strong> means no live public MRF was found
									after automated discovery and probing.
								</li>
								<li>
									<strong>Under CMS enforcement</strong> means the hospital
									appears in CMS's public enforcement record.
								</li>
								<li>
									<strong>Standardized price preview</strong> appears when
									parsed rows were actually generated for that hospital.
									Hospitals with zero generated rows are not counted in the
									headline.
								</li>
							</ul>
							<p class="mt-3 text-xs text-zinc-500">
								Current limits: missing rows can reflect retrieval problems,
								discovery mistakes, unsupported formats, filtering, or
								source-file problems. A missing price alone does not identify
								the cause.
							</p>
						</div>
					</div>
				</section>

				<section
					id="prices"
					class="rounded-lg border border-zinc-800 bg-zinc-900/50 p-4 sm:p-6"
				>
					<h2 class="text-2xl font-semibold tracking-tight">
						🩺 Live prices — standardized, on-site
					</h2>
					<p class="text-sm text-zinc-400 mt-1">
						Parsed directly from each hospital's MRF into a unified schema. No
						external links — search prices by CPT or HCPCS code below.
					</p>
					<div class="mt-4 grid grid-cols-1 gap-3 border-y border-zinc-800 py-4 text-sm md:grid-cols-3">
						<div>
							<div class="text-xs uppercase tracking-wider text-zinc-500">
								Hospital previews
							</div>
							<div
								id="price-hospital-count"
								class="mt-1 text-2xl font-semibold tab-num text-emerald-300"
							>
								{fmt(standardizedPriceHospitals)}
							</div>
						</div>
						<div>
							<div class="text-xs uppercase tracking-wider text-zinc-500">
								Standardized rows
							</div>
							<div
								id="price-row-count"
								class="mt-1 text-2xl font-semibold tab-num text-zinc-100"
							>
								{fmt(standardizedPriceRows)}
							</div>
						</div>
						<div>
							<div class="text-xs uppercase tracking-wider text-zinc-500">
								CPT / HCPCS codes
							</div>
							<div
								id="price-code-count"
								class="mt-1 text-2xl font-semibold tab-num text-zinc-100"
							>
								Load on search
							</div>
						</div>
					</div>
					<div class="mt-4 grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_240px] gap-3">
						<input
							id="cpt-q"
							type="search"
							placeholder="CPT/HCPCS code or procedure (e.g. 99213, MRI, colonoscopy)…"
							class="min-w-0 w-full rounded-md bg-zinc-900 border border-zinc-700 text-zinc-100 placeholder-zinc-500 px-4 py-3 text-base focus:border-emerald-500 focus:outline-none"
						/>
						<select
							id="cpt-sort"
							class="min-w-0 w-full rounded-md bg-zinc-900 border border-zinc-700 text-zinc-100 px-3 py-3"
						>
							<option value="coverage">Most hospitals</option>
							<option value="code">By code</option>
						</select>
					</div>
					<div id="cpt-status" class="mt-2 text-xs text-zinc-500" />
					<div id="cpt-results" class="mt-3" />
				</section>

				<section
					id="api"
					class="rounded-lg border border-zinc-800 bg-zinc-900 p-4 sm:p-6"
					style="overflow-wrap:anywhere"
				>
					<h2 class="text-2xl font-semibold tracking-tight">Use it</h2>
					<p class="text-zinc-300 mt-2">
						Everything here is <strong>CC0 / public domain</strong>. No
						attribution required. Build whatever you want on top.
					</p>
					<div class="mt-4 grid grid-cols-1 md:grid-cols-2 gap-3 text-sm">
						<a
							href="/data/hospitals.json"
							class="rounded-md border border-zinc-700 hover:bg-zinc-800 p-3"
						>
							<div class="mono text-emerald-400">/data/hospitals.json</div>
							<div class="text-zinc-400 mt-1">
								Full dataset · 3.1 MB · {fmt(totalFacilities)} facilities
							</div>
						</a>
						<a
							href="/data/summary.json"
							class="rounded-md border border-zinc-700 hover:bg-zinc-800 p-3"
						>
							<div class="mono text-emerald-400">/data/summary.json</div>
							<div class="text-zinc-400 mt-1">
								Aggregate stats and count definitions
							</div>
						</a>
						<a
							href="/api/cpt-index"
							class="rounded-md border border-zinc-700 hover:bg-zinc-800 p-3"
						>
							<div class="mono text-emerald-400">/api/cpt-index</div>
							<div class="text-zinc-400 mt-1">
								Cross-hospital CPT price index when generated
							</div>
						</a>
						<a
							href="/api/prices/100072"
							class="rounded-md border border-zinc-700 hover:bg-zinc-800 p-3"
						>
							<div class="mono text-emerald-400">/api/prices/&lt;ccn&gt;</div>
							<div class="text-zinc-400 mt-1">
								Per-hospital standardized prices via asset or R2 fallback
							</div>
						</a>
					</div>
				</section>

				<footer class="border-t border-zinc-800 pt-8 text-sm text-zinc-500 space-y-2">
					<p>
						<strong>License:</strong> Data CC0 1.0 Universal · Code AGPLv3 ·
						Built from CMS Hospital General Information (public domain) +
						TPAFS/transparency-data (CC BY-SA 4.0, seed only) + live
						verification + CMS Hospital Price Transparency Enforcement
						Activities.
					</p>
					<p>
						<strong>Method:</strong> we find each hospital's price file in 11
						steps — public hospital lists first, then each hospital's own
						posted pointer file, with search and archive fallbacks. Automated
						checks found {SITE_COUNTS.compliance_pct}% of the live files;
						prices are live here for {fmt(standardizedPriceHospitals)}{" "}
						hospitals. Updated {updatedDate}.
					</p>
					<p>
						<strong>Limits:</strong> Some hospitals' files sit behind bot
						walls we can't always get past, and some of our collection and
						parsing paths still need repair. If a hospital's prices are
						missing here, that is not proof the hospital never posted a file.
					</p>
					<p class="text-zinc-600">
						© 2026 Hospital Ledger. Not affiliated with CMS, HHS, Cost Plus
						Drugs, or any commercial transparency vendor. No warranty.
					</p>
				</footer>
			</main>

			<div
				id="modal"
				class="fixed inset-0 bg-zinc-950/90 backdrop-blur-sm hidden z-50 p-4 overflow-y-auto"
			>
				<div class="mx-auto max-w-3xl rounded-xl bg-zinc-900 border border-zinc-800 p-4 sm:p-6 mt-8 sm:mt-12">
					<div class="flex items-start justify-between gap-4">
						<div id="modal-content" class="flex-1" />
						<button
							type="button"
							class="text-zinc-500 hover:text-zinc-200 text-2xl leading-none"
							data-close-modal
						>
							✕
						</button>
					</div>
				</div>
			</div>
		</Layout>
	);
}

export async function homePageHandler(c: Context<Env>): Promise<Response> {
	const { summary, source } = await loadSummary(c.env);
	return c.html(homePage("https://hospitalledger.com/", summary), 200, {
		"cache-control": "public, max-age=300",
		"x-hl-template": "home-ssr",
		"x-hl-source": source,
	});
}
