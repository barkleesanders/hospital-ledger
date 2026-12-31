import { describe, expect, it } from "vitest";
import { slimParsedRecord } from "./prices";
import app from "../../index";

// Two price files over 100 MiB were stored as application/x-www-form-urlencoded
// by the multipart uploader, so the edge sent 121 MB uncompressed.
const BODY = JSON.stringify({ ccn: "000001", items: [] });
const bucket = (contentType: string | undefined) => ({
	get: async (key: string) =>
		key === "prices/000001.json"
			? {
					body: new Blob([BODY]).stream(),
					httpMetadata: contentType ? { contentType } : undefined,
					httpEtag: '"abc-8"',
					text: async () => BODY,
					json: async () => JSON.parse(BODY),
				}
			: null,
});

describe("GET /api/prices/:ccn content type", () => {
	for (const stored of ["application/x-www-form-urlencoded", "application/json", undefined]) {
		it(`is compressible JSON when R2 stores ${stored ?? "no type"}`, async () => {
			const res = await app.request(
				"https://hospitalledger.com/api/prices/000001",
				{},
				{ HL_MRF_PARSED: bucket(stored) },
			);

			expect(res.status).toBe(200);
			expect(res.headers.get("content-type")).toBe("application/json; charset=utf-8");
			expect(await res.text()).toBe(BODY);
		});
	}
});

const row = (extra: Record<string, unknown>) => ({
	code: "C1713",
	code_type: "HCPCS",
	description: "Plate",
	gross_charge: 900,
	setting: "outpatient",
	payer_rates: [{ payer: "Aetna", rate_dollar: 5 }],
	...extra,
});

describe("raw parsed files slimmed on the fly", () => {
	it("keeps every service that shares a code and drops only whole repeats", () => {
		const out = slimParsedRecord(
			{
				items: [
					row({}),
					row({}),
					row({ description: "Screw", gross_charge: 100 }),
					row({ gross_charge: 950 }),
					row({ local_code: "PX-1" }),
				],
			},
			"000001",
		);
		expect(out?.items.map((i) => [i.desc, i.gross, i.lc])).toEqual([
			["Plate", 950, undefined],
			["Plate", 900, undefined],
			["Plate", 900, "PX-1"],
			["Screw", 100, undefined],
		]);
		expect(out?.counts.skipped.repeated_row).toBe(1);
	});
});
