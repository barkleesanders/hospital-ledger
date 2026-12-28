import { describe, expect, it } from "vitest";
import HOSPITAL_GEO from "../../public/data/hospital-geo.json";
import { loadEntries } from "../routes/hospitals";
import { stateFromCcn } from "./ccn-state";

const GEO: Record<string, string[]> = HOSPITAL_GEO;

describe("stateFromCcn", () => {
	it("agrees with every CMS geography entry that has a mapped prefix", () => {
		const wrong = Object.entries(GEO).filter(
			([ccn, g]) => stateFromCcn(ccn) !== "" && stateFromCcn(ccn) !== g[1],
		);
		expect(wrong).toEqual([]);
	});

	it("leaves an unmapped or malformed CCN unknown", () => {
		expect(stateFromCcn("990001")).toBe("");
		expect(stateFromCcn("45")).toBe("");
	});

	it("gives a priced CCN with no geography entry its state", async () => {
		const ccn = "459999";
		expect(GEO[ccn]).toBeUndefined();
		const get = async () => ({
			text: async () => JSON.stringify({ hospitals: [{ ccn, name: "X" }] }),
			httpEtag: '"f"',
		});
		const env = { HL_MRF_PARSED: { get } } as unknown as Parameters<typeof loadEntries>[0];
		const entries = await loadEntries(env, new Request("https://hospitalledger.com/hospitals"));
		expect(entries).toEqual([{ ccn, name: "X", city: "", state: "TX" }]);
	});
});
