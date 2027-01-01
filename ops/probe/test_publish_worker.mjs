// The Worker is the only R2 write path: these are the refusals that protect the live data.
import assert from "node:assert/strict";
import worker from "./publish_worker/worker.js";

const objects = new Map();
let n = 0;
const bucket = {
	async get(k) {
		const o = objects.get(k);
		return o ? { etag: o.etag, size: o.body.length, body: o.body, json: async () => JSON.parse(o.body) } : null;
	},
	async head(k) { return this.get(k); },
	async list({ prefix, delimiter, cursor }) {
		const all = [...new Set([...objects.keys()].filter((k) => k.startsWith(prefix)).map((k) => prefix + k.slice(prefix.length).split(delimiter)[0] + delimiter))].sort();
		const at = Number(cursor || 0);
		return { delimitedPrefixes: all.slice(at, at + 1), truncated: at + 1 < all.length, cursor: String(at + 1) };
	},
	async put(k, body, opts = {}) {
		const cur = objects.get(k), c = opts.onlyIf;
		if (c?.etagMatches && cur?.etag !== c.etagMatches) return null;
		if (c?.etagDoesNotMatch === "*" && cur) return null;
		const text = typeof body === "string" ? body : await new Response(body).text();
		const o = { etag: `e${++n}`, body: text };
		objects.set(k, o);
		return { etag: o.etag, size: text.length };
	},
};
const env = { PARSED: bucket, PUBLISH_TOKEN: "t" };
const call = (method, path, headers = {}, body) =>
	worker.fetch(new Request(`https://w${path}`, { method, body, headers: { authorization: "Bearer t", ...headers } }), env);
const status = async (...a) => (await call(...a)).status;
objects.set("prices/index.json", { etag: "base", body: "{}" });

assert.equal((await worker.fetch(new Request("https://w/o/prices/index.json"), env)).status, 401);
assert.equal((await worker.fetch(new Request("https://w/o/x", { headers: { authorization: "Bearer " } }), { PARSED: bucket })).status, 401);
assert.equal(await status("PUT", "/o/prices/010001.json", { "x-lock-owner": "a" }, "1"), 409, "no lock");
assert.equal(await status("POST", "/lock/acquire?owner=a"), 200);
assert.equal(await status("POST", "/lock/acquire?owner=b"), 409);
assert.equal(await status("POST", "/lock/release?owner=b"), 409);
assert.equal(await status("PUT", "/o/prices/010001.json", { "x-lock-owner": "b" }, "1"), 409, "not the holder");
assert.equal(await status("PUT", "/o/prices/010001.json", { "x-lock-owner": "a" }, "1"), 200);
assert.equal(await status("PUT", "/o/prices/150042.json", { "x-lock-owner": "a" }, "1"), 403);
assert.equal(await status("PUT", "/o/raw/a.json", { "x-lock-owner": "a" }, "1"), 403);
assert.equal(await status("PUT", "/o/prices/index.json", { "x-lock-owner": "a" }, "1"), 428, "index needs compare-and-swap");
assert.equal(await status("PUT", "/o/prices/index.json", { "x-lock-owner": "a", "x-if-match": "stale" }, "1"), 412);
assert.equal(objects.get("prices/index.json").body, "{}");
assert.equal(await status("PUT", "/o/prices/index.json", { "x-lock-owner": "a", "x-if-match": "base" }, "2"), 200);
assert.equal(await status("POST", "/mp/prices/index.json", { "x-lock-owner": "a" }), 403);
assert.equal(await status("DELETE", "/o/prices/010001.json"), 404);
assert.equal(await status("POST", "/lock/release?owner=a"), 200);
assert.equal(await status("POST", "/lock/acquire?owner=b"), 200);
// totals: written only by the holder of the publish lock, and nothing beside the known files
for (const k of ["aggregates/cpt-detail/70551.json", "aggregates/payer/bcbs.json", "aggregates/payers-index.json", "aggregates/compliance-ranking.json", "indexes/cpt-index.json"]) {
	assert.equal(await status("PUT", `/o/${k}`, {}, "{}"), 409, `${k} without the lock`);
	assert.equal(await status("PUT", `/o/${k}`, { "x-lock-owner": "a" }, "{}"), 409, `${k} not the holder`);
	assert.equal(await status("PUT", `/o/${k}`, { "x-lock-owner": "b" }, "{}"), 200, k);
}
for (const k of ["aggregates/x.json", "aggregates/payer/a/b.json", "aggregates/payer/..%2f..%2fprices%2findex.json", "aggregates/cpt-detail/.json", "aggregates/cpt-detail/not_a_code.json", "aggregates/payer/a.bak.json", "aggregates/payer/a.html", "indexes/other.json", "indexes/cpt-index.json.bak"])
	assert.equal(await status("PUT", `/o/${k}`, { "x-lock-owner": "b" }, "1"), 403, k);
// submissions: the processor's own files only, never a raw upload, and listing never leaves the prefix
const id = "3e73ae11-ce86-4bd1-8539-f799d0d8ec7e";
for (const f of ["submission.json", "report.json", "report.md", "normalized/050075_x_standardcharges.json"])
	assert.equal(await status("PUT", `/o/submissions/${id}/${f}`, {}, "{}"), 200, f);
for (const k of [`submissions/${id}/raw/a.csv`, "submissions/x/submission.json", `submissions/${id}/normalized/a/b.json`, `submissions/${id}/normalized/150042_x.json`])
	assert.equal(await status("PUT", `/o/${k}`, {}, "1"), 403, k);
objects.set("submissions/9759073c-c530-4bd1-8539-f799d0d8ec7e/submission.json", { etag: "z", body: "{}" });
const first = await (await call("GET", "/list/submissions")).json();
assert.deepEqual(first, { ids: [id], cursor: "1" });
assert.deepEqual(await (await call("GET", "/list/submissions?cursor=1")).json(), { ids: ["9759073c-c530-4bd1-8539-f799d0d8ec7e"], cursor: null });
assert.equal(await status("GET", "/list/prices"), 404);
assert.equal((await worker.fetch(new Request("https://w/list/submissions"), env)).status, 401);
console.log("publish worker: ok");
