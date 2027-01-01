// Bundles src/faq/faq-island.tsx → public/faq-island.js (the "Ask anything" island).
//
// Run: npm run build:faq-island   (also part of `npm run predeploy`, LAST, so the
// committed bundle is the one the gates saw).
// The output is COMMITTED: a deploy serves whatever public/ holds, so the build
// must have run before the commit. src/faq/faq-section.test.ts fails when the
// committed bundle differs from a fresh build of the source.
import { readFileSync, renameSync, writeFileSync } from "node:fs";
import { build } from "esbuild";

const outfile = "public/faq-island.js";
const result = await build({
	entryPoints: ["src/faq/faq-island.tsx"],
	bundle: true,
	format: "esm",
	minify: true,
	target: "es2022",
	jsx: "automatic",
	jsxImportSource: "hono/jsx/dom",
	outfile,
	logLevel: "info",
	write: false,
});
// Replace the file only when it changed, in one move: other gate checks read it meanwhile.
const built = Buffer.from(result.outputFiles[0].contents);
let current;
try {
	current = readFileSync(outfile);
} catch {
	current = null;
}
if (!current?.equals(built)) {
	writeFileSync(`${outfile}.tmp`, built);
	renameSync(`${outfile}.tmp`, outfile);
}
