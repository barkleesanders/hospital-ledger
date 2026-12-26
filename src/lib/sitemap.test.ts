import { describe, expect, it } from "vitest";
import HOSPITAL_GEO from "../../public/data/hospital-geo.json";
import app from "../index";

// Guard: every /hospitals URL the sitemap advertises must render. The sitemap
// once listed GU and MP from the geography file while neither had priced data.
const GEO: Record<string, string[]> = HOSPITAL_GEO;
const origin = "https://hospitalledger.com";
const ccnIn = (state: string) => {
	const found = Object.keys(GEO).find((ccn) => GEO[ccn]?.[1] === state);
	if (!found) throw new Error(`no ${state} hospital in hospital-geo.json`);
	return found;
};

function environment(ccns: string[]) {
	const objects: Record<string, string> = {
		"prices/index.json": JSON.stringify({
			hospitals: ccns.map((ccn) => ({ ccn, name: `Hospital ${ccn}` })),
		}),
	};
	const get = async (key: string) => {
		const text = objects[key];
		return text === undefined
			? null
			: { text: async () => text, httpEtag: '"fixture"' };
	};
	// SAFETY: the subjects only call the R2 get/text/etag surface above.
	return { HL_MRF_PARSED: { get } as unknown as R2Bucket };
}

const statePaths = async (env: ReturnType<typeof environment>) => {
	const res = await app.request(`${origin}/sitemap.xml`, {}, env);
	expect(res.status).toBe(200);
	return [
		...(await res.text()).matchAll(/<loc>[^<]*(\/hospitals\/[^<]+)<\/loc>/g),
	].map((m) => m[1]);
};

describe("sitemap state pages match the directory", () => {
	// 999999 has no geography, like some priced hospitals in production.
	const env = environment([ccnIn("CA"), ccnIn("AK"), "999999"]);

	it("lists only states with priced hospitals, and each one renders", async () => {
		const paths = await statePaths(env);
		expect(paths).toEqual(["/hospitals/AK", "/hospitals/CA"]);
		for (const path of paths) {
			const res = await app.request(origin + path, {}, env);
			expect(res.status, path).toBe(200);
		}
	});

	it("lists a territory as soon as it has priced data", async () => {
		const priced = environment([ccnIn("GU")]);
		expect(await statePaths(priced)).toEqual(["/hospitals/GU"]);
		const res = await app.request(`${origin}/hospitals/GU`, {}, priced);
		expect(res.status).toBe(200);
	});

	it.each(["GU", "MP"])("redirects unpriced %s to the directory", async (st) => {
		const res = await app.request(`${origin}/hospitals/${st}`, {}, env);
		expect(res.status).toBe(302);
		expect(res.headers.get("location")).toBe("/hospitals");
	});

	it("still 404s a code that is not a state", async () => {
		const res = await app.request(`${origin}/hospitals/ZZ`, {}, env);
		expect(res.status).toBe(404);
	});
});
