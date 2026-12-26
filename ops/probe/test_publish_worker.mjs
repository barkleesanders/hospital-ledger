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
console.log("publish worker: ok");
