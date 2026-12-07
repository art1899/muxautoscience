// npm run build: bundle the official Anthropic TypeScript SDK into ONE browser ES module.
//
//   dist/anthropic-sdk.js            the module (esbuild, ES2022, not minified: names and code readable)
//   dist/THIRD-PARTY-LICENSES.txt    the licence text of every package whose code is in the module
//   dist/bundle.json                 what is in it: versions, licences, SHA-256 (build.py reads this)
//
// Nothing else is written, and nothing is fetched: the packages come from node_modules, which
// `npm ci` fills from package-lock.json (exact versions, checked against their integrity hashes).

import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";
import * as esbuild from "esbuild";

const here = dirname(fileURLToPath(import.meta.url));
const dist = join(here, "dist");
const outfile = join(dist, "anthropic-sdk.js");
const pinned = JSON.parse(readFileSync(join(here, "package.json"), "utf8"));

rmSync(dist, { recursive: true, force: true });
mkdirSync(dist, { recursive: true });

const result = await esbuild.build({
  entryPoints: [join(here, "entry.js")],
  bundle: true,
  format: "esm",
  platform: "browser",
  target: "es2022",
  minify: false,
  sourcemap: false,
  legalComments: "inline",
  charset: "utf8",
  metafile: true,
  outfile,
  logLevel: "warning",
});

// Which packages ended up in the module: the input files under node_modules, by package folder.
const packages = new Map();
for (const input of Object.keys(result.metafile.inputs)) {
  const parts = relative(here, join(here, input)).split(sep);
  const at = parts.indexOf("node_modules");
  if (at < 0) continue;
  const name = parts[at + 1].startsWith("@") ? parts[at + 1] + "/" + parts[at + 2] : parts[at + 1];
  const folder = join(here, ...parts.slice(0, at + 1), ...name.split("/"));
  packages.set(name, folder);
}

const licenceFiles = (folder) =>
  readdirSync(folder)
    .filter((file) => /^(licen[cs]e|copying|notice)(\b|[-._])/i.test(file))
    .sort();

const described = [];
const texts = [];
for (const [name, folder] of [...packages].sort(([a], [b]) => a.localeCompare(b))) {
  const meta = JSON.parse(readFileSync(join(folder, "package.json"), "utf8"));
  const files = licenceFiles(folder);
  described.push({ name, version: meta.version, license: meta.license || "UNKNOWN", files });
  texts.push("=".repeat(78), `${name} ${meta.version} - ${meta.license || "no licence named"}`, "=".repeat(78));
  if (!files.length) {
    texts.push(
      `(The package ships no licence file; its package.json names the ${meta.license} licence.`,
      ` Source: ${typeof meta.repository === "string" ? meta.repository : (meta.repository && meta.repository.url) || meta.homepage || "see npm"})`,
    );
  }
  for (const file of files) texts.push(`--- ${file} ---`, readFileSync(join(folder, file), "utf8").trimEnd());
  texts.push("");
}

const sdk = described.find((p) => p.name === "@anthropic-ai/sdk");
if (!sdk || sdk.version !== pinned.dependencies["@anthropic-ai/sdk"]) {
  throw new Error(`the bundle does not hold @anthropic-ai/sdk ${pinned.dependencies["@anthropic-ai/sdk"]} (found ${sdk && sdk.version})`);
}
const esbuildVersion = JSON.parse(readFileSync(join(here, "node_modules", "esbuild", "package.json"), "utf8")).version;

const heading = [
  "Software in anthropic-sdk.js, the Claude API library of the labmux browser demonstration, and its licences.",
  `The module is @anthropic-ai/sdk ${sdk.version} (the official Anthropic TypeScript SDK) and the packages it`,
  `depends on, bundled unchanged into one file with esbuild ${esbuildVersion} (MIT License; not part of the file).`,
  "",
];
writeFileSync(join(dist, "THIRD-PARTY-LICENSES.txt"), heading.concat(texts).join("\n") + "\n");

const code = readFileSync(outfile);
const info = {
  module: "anthropic-sdk.js",
  bytes: code.length,
  sha256: createHash("sha256").update(code).digest("hex"),
  sdk: sdk.version,
  esbuild: esbuildVersion,
  packages: described.map(({ name, version, license }) => ({ name, version, license })),
};
writeFileSync(join(dist, "bundle.json"), JSON.stringify(info, null, 1) + "\n");
if (!existsSync(outfile)) throw new Error("esbuild wrote no module");
console.log(`${relative(here, outfile)}: ${code.length} bytes, @anthropic-ai/sdk ${sdk.version}, ${described.length} packages`);
