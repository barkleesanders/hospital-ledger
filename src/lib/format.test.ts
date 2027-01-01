import { afterEach, describe, expect, it, vi } from "vitest";
import { countHospitals, fmtMoney } from "./format";

/** The formatting before the formatters were shared. */
const before = (num: number) =>
	`$${num.toLocaleString("en-US", { maximumFractionDigits: num < 100 ? 2 : 0 })}`;

describe("fmtMoney", () => {
	afterEach(() => {
		vi.restoreAllMocks();
	});

	it("prints exactly what per-call toLocaleString printed", () => {
		const edges = [
			0,
			-0,
			0.004,
			0.005,
			0.68,
			1.5,
			99.99,
			99.994,
			99.995,
			99.999,
			100,
			100.49,
			100.5,
			101.5,
			999.5,
			1000,
			1234567.891,
			-1,
			-99.995,
			-1234.5,
			1e15,
			1e21,
			Number.MIN_VALUE,
			Number.MAX_VALUE,
		];
		for (const n of edges) expect(fmtMoney(n)).toBe(before(n));
		for (let i = 0; i < 5000; i++) {
			const n = ((i * 7919) % 300007) / 97;
			expect(fmtMoney(n)).toBe(before(n));
		}
	});

	it("keeps the dash for anything that is not a finite number", () => {
		for (const n of [null, undefined, "abc", Number.NaN, Infinity, {}]) {
			expect(fmtMoney(n)).toBe("—");
		}
		expect(fmtMoney("1234.5")).toBe(before(1234.5));
	});

	it("does not build a formatter per call", () => {
		const locale = vi.spyOn(Number.prototype, "toLocaleString");
		const intl = vi.spyOn(Intl, "NumberFormat");
		for (let i = 0; i < 50; i++) fmtMoney(i * 37.5);
		expect(locale).not.toHaveBeenCalled();
		expect(intl).not.toHaveBeenCalled();
	});
});

it("counts a hospital with two price rows once", () => {
	expect(countHospitals([{ ccn: "010001" }, { ccn: "010001" }, { ccn: "010005" }])).toBe(2);
});
