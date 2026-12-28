/**
 * CCN prefix (first two characters) -> state. Every pair was observed in the CMS
 * Provider Data general-information files (hospital, IRF, LTCH, nursing home;
 * read 2026-12-28), and no prefix mapped to two states. An unlisted prefix stays
 * unknown rather than guessed.
 */
const PREFIXES: Record<string, string> = {
	AK: "02",
	AL: "01",
	AR: "04",
	AS: "64",
	AZ: "03",
	CA: "05 55",
	CO: "06",
	CT: "07",
	DC: "09",
	DE: "08",
	FL: "10 68",
	GA: "11",
	GU: "65",
	HI: "12",
	IA: "16",
	ID: "13",
	IL: "14",
	IN: "15",
	KS: "17",
	KY: "18",
	LA: "19 71",
	MA: "22",
	MD: "21",
	ME: "20",
	MI: "23",
	MN: "24",
	MO: "26",
	MP: "66",
	MS: "25",
	MT: "27",
	NC: "34",
	ND: "35",
	NE: "28",
	NH: "30",
	NJ: "31",
	NM: "32",
	NV: "29",
	NY: "33",
	OH: "36 72",
	OK: "37",
	OR: "38",
	PA: "39",
	PR: "40",
	RI: "41",
	SC: "42",
	SD: "43",
	TN: "44",
	TX: "45 67 74",
	UT: "46",
	VA: "49",
	VI: "48",
	VT: "47",
	WA: "50",
	WI: "52",
	WV: "51",
	WY: "53",
};

const BY_PREFIX = new Map(
	Object.entries(PREFIXES).flatMap(([state, list]) =>
		list.split(" ").map((p) => [p, state] as const),
	),
);

export function stateFromCcn(ccn: string): string {
	return /^\d{2}[0-9A-Z]{4}$/.test(ccn) ? (BY_PREFIX.get(ccn.slice(0, 2)) ?? "") : "";
}
