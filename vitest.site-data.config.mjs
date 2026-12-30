import { defineConfig } from "vitest/config";

// R2-first site data (src/lib/site-data.ts + the /data/*.json routes). Its own
// config for the same reason as vitest.faq.config.mjs: vite.config.ts is the
// Worker build, not a test setup.
export default defineConfig({
	test: {
		include: ["src/lib/format.test.ts", "src/lib/seo.test.ts", "src/lib/site-data.test.ts", "src/lib/price-coverage.test.ts", "src/lib/r2.test.ts", "src/lib/published.test.ts", "src/lib/wide-event.test.ts", "src/lib/traks.test.ts", "src/lib/sitemap.test.ts", "src/lib/ccn-state.test.ts", "src/lib/fap-apply.test.ts", "src/lib/price-stream.test.ts", "src/routes/api/prices.test.ts", "tests/procedure-client.test.js", "tests/hospital-id-clients.test.js"],
		testTimeout: 15000,
	},
});
