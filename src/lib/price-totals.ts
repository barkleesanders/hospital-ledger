import type { HospitalData, PriceTotals } from "./data";
import { grossChargeDate } from "./price-provenance";

/** Whole-file counts: carried on a reduced record, else counted from its items. */
export function priceTotals(data: HospitalData): PriceTotals {
	if (data.totals) return data.totals;
	const items = data.items ?? [];
	const payers = new Set<string>();
	let cpt = 0;
	let newest: string | null = null;
	for (const it of items) {
		if (it.type === "CPT" || it.type === "HCPCS") cpt++;
		for (const p of it.payers ?? []) if (p.p) payers.add(p.p);
		const date = grossChargeDate(it.gross_charge_source);
		if (date && (!newest || date > newest)) newest = date;
	}
	return {
		items: items.length,
		cpt,
		payers: payers.size,
		newestChargeDate: newest,
	};
}
