/**
 * "Fairness & finances" on the hospital page. Renders only the parts of the
 * record that exist; renders nothing at all when there is no record, so the
 * price page underneath is unchanged. Every figure links to /fairness-methodology,
 * which names the federal source and vintage.
 */

import type { FairnessMeta, FairnessRecord } from "../lib/fairness";

function money(n: number | null | undefined): string {
	if (n === null || n === undefined) return "—";
	const a = Math.abs(n);
	const s =
		a >= 1e9
			? `$${(a / 1e9).toFixed(2)}B`
			: a >= 1e6
				? `$${(a / 1e6).toFixed(1)}M`
				: a >= 1e3
					? `$${Math.round(a / 1e3).toLocaleString("en-US")}K`
					: `$${Math.round(a).toLocaleString("en-US")}`;
	return n < 0 ? `−${s}` : s;
}

function pct(x: number | null | undefined, digits = 1): string {
	if (x === null || x === undefined) return "—";
	const v = (x * 100).toFixed(digits);
	return `${x < 0 ? "−" : ""}${v.replace("-", "")}%`;
}

function Stat(props: { label: string; value: string; note?: string; tone?: string }) {
	return (
		<div class="rounded-lg border border-zinc-800 bg-zinc-900/60 p-4">
			<div class="text-xs uppercase tracking-wider text-zinc-400">{props.label}</div>
			<div class={`mt-1 text-xl font-semibold tab-num ${props.tone ?? "text-zinc-100"}`}>
				{props.value}
			</div>
			{props.note ? <div class="mt-1 text-xs text-zinc-400">{props.note}</div> : null}
		</div>
	);
}

function stateNote(
	meta: FairnessMeta | null,
	state: string | undefined,
	key: "op_margin" | "markup" | "charity_pct" | "charge_to_payment",
	fmt: (n: number) => string,
): string | undefined {
	const m = state ? meta?.state_medians?.[state]?.[key] : null;
	return m === null || m === undefined ? undefined : `${state} median: ${fmt(m)}`;
}

export function FairnessSection(props: {
	record: FairnessRecord | null;
	meta: FairnessMeta | null;
}) {
	const r = props.record;
	if (!r) return null;
	const { quality, cmp, finance, drg, owner, nearby, charity } = r;
	const meta = props.meta;
	const st = r.state;
	const anything = quality || cmp?.length || finance || drg || owner || nearby?.sites?.length || charity;
	if (!anything) return null;

	return (
		<section id="fairness" class="mb-8">
			<div class="flex items-baseline justify-between gap-2 mb-3">
				<h2 class="text-lg font-semibold">Fairness &amp; finances</h2>
				<a href="/fairness-methodology" class="text-xs text-emerald-300 hover:underline">
					Sources &amp; method
				</a>
			</div>

			{quality || cmp?.length ? (
				<div class="grid grid-cols-1 sm:grid-cols-3 gap-3 mb-3">
					{quality && "star" in quality ? (
						<Stat
							label="CMS overall star rating"
							value={quality.star ? `${"★".repeat(quality.star)}${"☆".repeat(5 - quality.star)} ${quality.star}/5` : "Not rated by CMS"}
						/>
					) : null}
					{quality && quality.hac_penalty !== undefined ? (
						<Stat
							label={`Hospital-acquired condition penalty · FY ${quality.hac_fy ?? 2026}`}
							value={quality.hac_penalty === null ? "Not assessed" : quality.hac_penalty ? "Penalized" : "Not penalized"}
							tone={quality.hac_penalty ? "text-amber-300" : "text-zinc-100"}
						/>
					) : null}
					{cmp?.length ? (
						<div class="rounded-lg border border-rose-900/60 bg-rose-950/20 p-4">
							<div class="text-xs uppercase tracking-wider text-rose-300">
								Price-transparency fines (CMS)
							</div>
							<ul class="mt-1 space-y-1 text-sm">
								{cmp.map((a) => (
									<li>
										<a href={a.notice} target="_blank" rel="noopener" class="text-zinc-100 hover:underline">
											{a.status === "resolved"
												? `${a.date}: penalty dispute resolved`
												: `${a.date}: ${money(a.amount)} civil monetary penalty`}
										</a>
										{a.under_review ? <span class="text-xs text-zinc-400"> (under review)</span> : null}
									</li>
								))}
							</ul>
						</div>
					) : null}
				</div>
			) : null}

			{finance ? (
				<div class="mb-3">
					<div class="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-4 gap-3">
						{finance.op_margin !== undefined ? (
							<Stat
								label="Operating margin"
								value={pct(finance.op_margin)}
								note={stateNote(meta, st, "op_margin", (n) => pct(n))}
								tone={finance.op_margin < 0 ? "text-amber-300" : "text-zinc-100"}
							/>
						) : null}
						{finance.markup !== undefined ? (
							<Stat
								label="List price vs. cost"
								value={`${finance.markup.toFixed(1)}×`}
								note={stateNote(meta, st, "markup", (n) => `${n.toFixed(1)}×`)}
							/>
						) : null}
						{finance.charity_cost !== undefined && finance.charity_cost !== null ? (
							<Stat
								label="Charity care (at cost)"
								value={money(finance.charity_cost)}
								note={
									finance.charity_pct !== undefined
										? `${pct(finance.charity_pct, 2)} of total costs${stateNote(meta, st, "charity_pct", (n) => pct(n, 2)) ? ` · ${stateNote(meta, st, "charity_pct", (n) => pct(n, 2))}` : ""}`
										: undefined
								}
							/>
						) : null}
						{finance.npr !== undefined && finance.npr !== null ? (
							<Stat label="Net patient revenue" value={money(finance.npr)} />
						) : null}
						{finance.bad_debt !== undefined && finance.bad_debt !== null ? (
							<Stat label="Bad debt" value={money(finance.bad_debt)} />
						) : null}
						{finance.uncomp_cost !== undefined && finance.uncomp_cost !== null ? (
							<Stat label="Uncompensated care (at cost)" value={money(finance.uncomp_cost)} />
						) : null}
					</div>
					<div class="mt-1 text-xs text-zinc-400">
						Medicare cost report, fiscal year ending {finance.fy_end}
						{finance.partial ? ` (partial year, ${finance.days} days)` : ""}
						{finance.control ? ` · ${finance.control_detail ?? finance.control}` : ""}
						{finance.quarantine?.length ? ` · excluded from state medians: ${finance.quarantine.join(", ")}` : ""}
					</div>
				</div>
			) : null}

			{drg ? (
				<div class="mb-3 rounded-lg border border-zinc-800 bg-zinc-900/40 p-4">
					<div class="text-xs uppercase tracking-wider text-zinc-400">
						Billed vs. paid · Medicare inpatient stays, {drg.year}
					</div>
					<div class="mt-1 text-xl font-semibold tab-num text-zinc-100">
						Billed {drg.charge_to_payment.toFixed(1)}× what was paid
					</div>
					<div class="text-xs text-zinc-400">
						{drg.discharges.toLocaleString("en-US")} Medicare discharges across {drg.drg_count} diagnosis groups
						{stateNote(meta, st, "charge_to_payment", (n) => `${n.toFixed(1)}×`) ? ` · ${stateNote(meta, st, "charge_to_payment", (n) => `${n.toFixed(1)}×`)}` : ""}
					</div>
					<ul class="mt-2 space-y-1 text-sm text-zinc-300">
						{drg.top.map((t) => (
							<li>
								DRG {t.drg} {t.desc}: billed {money(t.charge)}, paid {money(t.paid)} ({t.n} stays)
							</li>
						))}
					</ul>
				</div>
			) : null}

			{owner ? (
				<div class="mb-3 rounded-lg border border-zinc-800 bg-zinc-900/40 p-4 text-sm">
					<div class="text-xs uppercase tracking-wider text-zinc-400">Ownership</div>
					{owner.system ? <div class="mt-1 text-zinc-100">Home office: {owner.system}</div> : null}
					{owner.top_orgs.length ? (
						<div class="mt-1 text-zinc-300">
							Owners on Medicare enrollment:{" "}
							{owner.top_orgs
								.map((o) => (o.pct ? `${o.name} (${o.pct}%)` : o.name))
								.join("; ")}
						</div>
					) : null}
					{owner.private_equity || owner.reit ? (
						<div class="mt-1 text-amber-300">
							{[owner.private_equity ? "a private-equity owner" : "", owner.reit ? "a real-estate investment trust" : ""]
								.filter(Boolean)
								.join(" and ")
								.replace(/^/, "Enrollment lists ")}
						</div>
					) : null}
				</div>
			) : null}

			{charity ? (
				<div class="mb-3 rounded-lg border border-zinc-800 bg-zinc-900/40 p-4 text-sm">
					<div class="text-xs uppercase tracking-wider text-zinc-400">Nonprofit filings</div>
					<div class="mt-1 text-zinc-300">
						Files IRS Form 990 Schedule H{charity.filer ? ` as ${charity.filer}` : ""} (EIN {charity.ein}).{" "}
						<a href={charity.propublica} target="_blank" rel="noopener" class="text-emerald-300 hover:underline">
							Filings and financial assistance policy details ↗
						</a>
					</div>
				</div>
			) : null}

			{nearby?.sites?.length ? (
				<div class="mb-3 rounded-lg border border-emerald-900/60 bg-emerald-950/10 p-4">
					<div class="text-xs uppercase tracking-wider text-emerald-300">
						Community health centers nearby
					</div>
					<ul class="mt-2 space-y-2 text-sm">
						{nearby.sites.map((s) => (
							<li>
								<div class="text-zinc-100">
									{s.web ? (
										<a href={s.web} target="_blank" rel="noopener nofollow" class="hover:underline">
											{s.name}
										</a>
									) : (
										s.name
									)}{" "}
									<span class="text-zinc-400">· {s.mi} mi</span>
								</div>
								<div class="text-xs text-zinc-400">
									{s.org} · {s.addr}
									{s.phone ? ` · ${s.phone}` : ""}
								</div>
							</li>
						))}
					</ul>
					<div class="mt-2 text-xs text-zinc-400">
						HRSA-funded and look-alike health centers within {nearby.radius_mi} miles
						{nearby.precision === "zip" ? " of this hospital's ZIP code" : ""}. They charge on a sliding
						scale by income.
					</div>
				</div>
			) : null}
		</section>
	);
}
