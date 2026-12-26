/**
 * Read a large prices/{ccn}.json without ever holding it in memory.
 *
 * Measured 2026-12-26: prices/420033.json is 121 MB (248,136 items).
 * `JSON.parse(await obj.text())` exceeds the isolate's 128 MB, which was every
 * exceededMemory error on the site Worker. Here items are parsed one at a time
 * and only what the pages read is kept.
 *
 * A file that is not complete, well-formed JSON throws: a partial summary is
 * never returned, so never rendered or cached.
 */

import type { HospitalData, HospitalItem } from "./data";
import { grossChargeDate } from "./price-provenance";

/** The hospital page shows this many rows, in file order. */
export const HEAD_ITEMS = 50;

const OUTSIDE = /["{}[\]]/g;
const INSIDE = /["\\]/g;
const SEPARATORS = /^[\s,]*$/;

/**
 * Split a `{..., "items": [{...}, ...], ...}` document: each item goes to
 * `onItem`; the return value is the document with `items` emptied.
 */
export async function splitItems(
	chunks: AsyncIterable<string>,
	onItem: (item: HospitalItem) => void,
): Promise<Record<string, unknown>> {
	let depth = 0;
	let inString = false;
	let escaped = false;
	let inItems = false;
	let sawItems = false;
	let skeleton = ""; // the document outside the items array
	let item = ""; // the current item's text from earlier chunks
	let inItem = false;
	let gap = ""; // text between items from earlier chunks

	for await (const s of chunks) {
		let from = 0; // start of the unconsumed part of this chunk
		let i = 0;
		if (escaped && s.length) {
			escaped = false;
			i = 1;
		}
		while (i < s.length) {
			const re = inString ? INSIDE : OUTSIDE;
			re.lastIndex = i;
			if (!re.test(s)) break;
			const at = re.lastIndex - 1;
			const c = s[at];
			i = at + 1;
			if (inString) {
				if (c === '"') inString = false;
				else if (i < s.length) i++;
				else escaped = true;
				continue;
			}
			if (c === '"') {
				if (inItems && !inItem) throw new Error("price file: non-object item");
				inString = true;
			} else if (c === "{" || c === "[") {
				if (inItems && !inItem) {
					if (c !== "{" || !SEPARATORS.test(gap + s.slice(from, at))) {
						throw new Error("price file: non-object item");
					}
					gap = "";
					inItem = true;
					from = at;
				}
				depth++;
				if (c === "[" && depth === 2 && !sawItems) {
					const before = skeleton + s.slice(from, at);
					if (/"items"\s*:\s*$/.test(before.slice(-64))) {
						skeleton = `${before}[`;
						from = i;
						inItems = sawItems = true;
					}
				}
			} else {
				depth--;
				if (depth < 0) throw new Error("price file: unbalanced");
				if (inItem && depth === 2) {
					onItem(JSON.parse(item + s.slice(from, i)) as HospitalItem);
					item = "";
					inItem = false;
					from = i;
				} else if (inItems && !inItem && depth === 1) {
					if (c !== "]" || !SEPARATORS.test(gap + s.slice(from, at))) {
						throw new Error("price file: non-object item");
					}
					gap = "";
					inItems = false;
					from = at; // the "]" belongs to the skeleton
				}
			}
		}
		const rest = s.slice(from);
		if (inItem) item += rest;
		else if (inItems) gap += rest;
		else skeleton += rest;
	}
	if (depth !== 0 || inString || inItems || !sawItems) {
		throw new Error("price file: incomplete or without items");
	}
	return JSON.parse(skeleton) as Record<string, unknown>;
}

/**
 * The same record with `items` cut to the first HEAD_ITEMS plus every later row
 * whose code is in `codes`, and `totals` counted over the whole file.
 */
export async function reduceHospital(
	chunks: AsyncIterable<string>,
	codes: ReadonlySet<string>,
): Promise<HospitalData> {
	const items: HospitalItem[] = [];
	const payers = new Set<string>();
	let count = 0;
	let cpt = 0;
	let newest: string | null = null;
	const header = await splitItems(chunks, (it) => {
		if (count < HEAD_ITEMS || codes.has(String(it.code))) items.push(it);
		count++;
		if (it.type === "CPT" || it.type === "HCPCS") cpt++;
		for (const p of it.payers ?? []) if (p.p) payers.add(p.p);
		const date = grossChargeDate(it.gross_charge_source);
		if (date && (!newest || date > newest)) newest = date;
	});
	return {
		...(header as unknown as HospitalData),
		items,
		totals: {
			items: count,
			cpt,
			payers: payers.size,
			newestChargeDate: newest,
		},
	};
}
