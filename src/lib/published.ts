/**
 * prices/index.json is the published set. A takedown removes a CCN from it and
 * keeps the R2 objects (nothing is ever deleted), so every read of a price file
 * or of an aggregate that copies from one asks here first.
 *
 * An index that cannot be used (missing, unreadable, unparseable, no hospitals)
 * withholds nothing unless this isolate still holds an earlier good one: a
 * storage fault must not take every hospital offline.
 */

import { getR2 } from "./r2";

const INDEX_KEY = "prices/index.json";
const TTL_MS = 60_000;

type Published = { etag: string; ids: ReadonlySet<string>; at: number };

const memo = new WeakMap<R2Bucket, Published>();

async function readIndex(bucket: R2Bucket): Promise<ReadonlySet<string> | null> {
	const last = memo.get(bucket);
	try {
		const obj = await getR2(bucket, INDEX_KEY);
		if (!obj) throw new Error("missing");
		if (last && last.etag === obj.etag) {
			await obj.body?.cancel();
			last.at = Date.now();
			return last.ids;
		}
		const parsed = JSON.parse(await obj.text()) as {
			hospitals?: { ccn?: unknown }[];
		};
		const ids = new Set(
			(Array.isArray(parsed.hospitals) ? parsed.hospitals : []).map((h) =>
				String(h.ccn).toUpperCase(),
			),
		);
		if (!ids.size) throw new Error("no hospitals listed");
		memo.set(bucket, { etag: obj.etag, ids, at: Date.now() });
		return ids;
	} catch (error) {
		console.warn({
			event: "published_index_unavailable",
			fallback: last ? "last_good" : "serve_all",
			error: String(error),
		});
		return last?.ids ?? null;
	}
}

/**
 * The CCNs among `ccns` that are not published. A CCN the cached copy does not
 * list is checked against R2 again, so a new hospital appears at once; a
 * takedown takes up to TTL_MS to be seen.
 */
export async function withheld(
	bucket: R2Bucket | undefined,
	ccns: readonly string[],
): Promise<ReadonlySet<string>> {
	if (!bucket || typeof bucket.get !== "function") return new Set();
	const last = memo.get(bucket);
	const cached = last && Date.now() - last.at < TTL_MS ? last.ids : null;
	const unlisted = (ids: ReadonlySet<string> | null) =>
		ids ? ccns.filter((ccn) => !ids.has(ccn.toUpperCase())) : [];
	let out = unlisted(cached);
	if (!cached || out.length) out = unlisted(await readIndex(bucket));
	return new Set(out);
}

type Row = { ccn?: string; compliance?: { grade?: string } };
type Aggregate = Record<string, unknown> & {
	hospitals?: Row[];
	total?: number;
	grade_distribution?: Record<string, number>;
};

/** The row lists of an aggregate, and every CCN they name. */
function rowsOf(file: Aggregate): [[string, Row[]][], string[]] {
	const lists = Array.isArray(file.hospitals)
		? ([["hospitals", file.hospitals]] as [string, Row[]][])
		: (Object.entries(file).filter(([, v]) => Array.isArray(v)) as [
				string,
				Row[],
			][]);
	const ccns = new Set<string>();
	for (const [, rows] of lists)
		for (const row of rows) if (row.ccn) ccns.add(row.ccn);
	return [lists, [...ccns]];
}

/**
 * Removes unpublished hospitals' rows, in place, from a procedure, payer or
 * ranking file (`hospitals`) or the CPT index (code -> rows). Returns whether
 * anything was removed. Procedure and payer statistics are not recomputed: the
 * stored rows are a capped sample of what they were computed from.
 */
export async function dropWithheld(
	bucket: R2Bucket | undefined,
	data: object,
): Promise<boolean> {
	return dropRows(bucket, data as Aggregate, rowsOf(data as Aggregate));
}

async function dropRows(
	bucket: R2Bucket | undefined,
	file: Aggregate,
	[lists, ccns]: ReturnType<typeof rowsOf>,
): Promise<boolean> {
	const hidden = await withheld(bucket, ccns);
	if (!hidden.size) return false;
	for (const [key, rows] of lists) {
		file[key] = rows.filter((row) => {
			if (!row.ccn || !hidden.has(row.ccn)) return true;
			// The ranking carries its own counts of the rows.
			const grade = row.compliance?.grade;
			if (grade && file.grade_distribution?.[grade])
				file.grade_distribution[grade] -= 1;
			if (typeof file.total === "number") file.total -= 1;
			return false;
		});
	}
	return true;
}

/**
 * The CCNs a large aggregate names, per stored version (ETag), so a repeat read
 * can ask `withheld` about them and stream the stored bytes without parsing:
 * the CPT index is 10 MB (measured 2026-12-30). Only the ids are kept, for a
 * few objects; a new ETag, or any withheld row, takes the parsing path.
 */
const NAMES_MIN_BYTES = 256 * 1024;
const NAMES_MAX = 8;
type Names = { etag: string; ccns: string[] };
const names = new WeakMap<R2Bucket, Map<string, Names>>();

/**
 * An aggregate object served from R2: the stored bytes, unless rows had to be
 * removed. `last-modified` is the upload time, which ops/probe/monitor.py reads
 * to alert when the aggregates fall behind the price files.
 */
export async function aggregateResponse(
	bucket: R2Bucket | undefined,
	key: string,
	source?: string,
): Promise<Response | null> {
	const obj = await getR2(bucket, key);
	if (!obj) return null;
	const headers: Record<string, string> = {
		"content-type":
			obj.httpMetadata?.contentType ?? "application/json; charset=utf-8",
		"cache-control": "public, max-age=300",
	};
	if (obj.uploaded) headers["last-modified"] = obj.uploaded.toUTCString();
	if (source) headers["x-hl-source"] = source;
	const seen = bucket && names.get(bucket)?.get(key);
	if (
		seen &&
		seen.etag === obj.etag &&
		!(await withheld(bucket, seen.ccns)).size
	) {
		if (obj.httpEtag) headers.etag = obj.httpEtag;
		return new Response(obj.body, { headers });
	}
	let body = await obj.text();
	let changed = false;
	let data: unknown;
	try {
		data = JSON.parse(body);
	} catch {
		/* served as stored, as before */
	}
	if (data && typeof data === "object") {
		// Read the ids before the drop, which edits `data`: they are the stored file's.
		const rows = rowsOf(data as Aggregate);
		if (bucket && obj.size >= NAMES_MIN_BYTES) {
			const kept = names.get(bucket) ?? new Map<string, Names>();
			names.set(bucket, kept);
			kept.delete(key);
			kept.set(key, { etag: obj.etag, ccns: rows[1] });
			if (kept.size > NAMES_MAX) kept.delete(kept.keys().next().value as string);
		}
		changed = await dropRows(bucket, data as Aggregate, rows);
		if (changed) body = JSON.stringify(data);
	}
	// The stored ETag names the stored bytes, not a filtered copy.
	if (obj.httpEtag && !changed) headers.etag = obj.httpEtag;
	return new Response(body, { headers });
}
