import { describe, expect, it } from "vitest";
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
