import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { closeSync, createReadStream, lstatSync, openSync, readFileSync, readdirSync, readSync, writeFileSync } from "node:fs";
import { chmod, copyFile, mkdir, mkdtemp, rename, rm } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { download } from "./prepare-uv.mjs";

// Reproducible installer input, NOT an exact runtime version gate.
export const VERSION = "2.2.6";
export const TARGETS = {
  "win32-x64": ["opencode-windows-x64-baseline.zip", "2f7e5e799b6c4937e4f725b69005a051e818a20132e3481ce69b412ed16183b0"],
  "win32-arm64": ["opencode-windows-arm64.zip", "d2cf2b4de31203e6984263d40fc70206d6a62e800b4b4492a809f28cae862139"],
  "darwin-x64": ["opencode-darwin-x64-baseline.zip", "6db2362690c2cf1fcebd165cc6ab303adcc2023e6d78e179563d94339c81bcaf"],
  "darwin-arm64": ["opencode-darwin-arm64.zip", "15491608f6b0bc4debe5eac35eab629a2b07ea9a1fbac68ad53bcea59fcc4b45"],
  "linux-x64": ["opencode-linux-x64.tar.gz", "08bb21d6326ce740d91cce7ebe88a6536933f6e1e30353b91a06b01f25da306c"],
  "linux-arm64": ["opencode-linux-arm64.tar.gz", "f2d27600c367e45057d6a16f6a5c2aa8d77b41a9b10d4bc3d849c2f88870e944"],
};
const PROJECT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const DEFAULT_ROOT = join(PROJECT, ".cache", "opencode-bundle");
const RELEASE = `https://github.com/anomalyco/opencode/releases/download/v${VERSION}`;
export const MANIFEST_FORMAT = 2;
const MAX_FILES = 2048;
const MAX_ENTRIES = 4096;
const MAX_MANIFEST_BYTES = 1024 * 1024;
const HASH = /^[a-f0-9]{64}$/;

export async function sha256(file) {
  const digest = createHash("sha256");
  for await (const chunk of createReadStream(file)) digest.update(chunk);
  return digest.digest("hex");
}

function executable(target) {
  return target.startsWith("win32-") ? "opencode.exe" : "opencode";
}

function invalid(target) {
  return new Error(`Invalid OpenCode bundle for ${target}`);
}

// Use one portable namespace on every host, including when cross-preparing assets.
function safePath(value) {
  return typeof value === "string" && value.length > 0 && value.length <= 512 &&
    value.split("/").every((part) => part.length > 0 && part !== "." && part !== ".." &&
      !/[\\<>:"|?*\x00-\x1f\x7f]/.test(part) && !/[. ]$/.test(part) &&
      !/^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)/i.test(part));
}

function regularFile(file) {
  const metadata = lstatSync(file);
  if (!metadata.isFile() || metadata.isSymbolicLink()) throw new Error("Non-regular bundle file");
  return metadata;
}

function hashFileSync(file) {
  regularFile(file);
  const digest = createHash("sha256");
  const descriptor = openSync(file, "r");
  try {
    const buffer = Buffer.alloc(64 * 1024);
    let count;
    while ((count = readSync(descriptor, buffer, 0, buffer.length, null)) > 0) digest.update(buffer.subarray(0, count));
  } finally {
    closeSync(descriptor);
  }
  return digest.digest("hex");
}

function bundleFiles(directory, { allowManifest = true } = {}) {
  if (!lstatSync(directory).isDirectory() || lstatSync(directory).isSymbolicLink()) throw new Error("Invalid bundle directory");
  const files = [];
  const names = new Set();
  let entries = 0;
  function visit(relative = "", depth = 0) {
    if (depth > 32) throw new Error("Bundle directory is too deep");
    for (const entry of readdirSync(join(directory, relative), { withFileTypes: true })) {
      const name = relative ? `${relative}/${entry.name}` : entry.name;
      if (++entries > MAX_ENTRIES || !safePath(name) || names.has(name.toLowerCase())) throw new Error("Unsafe bundle path");
      if (name.toLowerCase() === "bundle.json" && (!allowManifest || name !== "bundle.json")) throw new Error("Archive contains a reserved bundle manifest");
      if (name.toLowerCase() === "license.upstream" && name !== "LICENSE.upstream") throw new Error("Invalid license resource name");
      names.add(name.toLowerCase());
      const metadata = lstatSync(join(directory, name));
      if (metadata.isSymbolicLink()) throw new Error("Bundle links are not allowed");
      if (metadata.isDirectory()) visit(name, depth + 1);
      else if (metadata.isFile()) {
        if (name !== "bundle.json") files.push(name);
        if (files.length > MAX_FILES) throw new Error("Too many bundle files");
      } else throw new Error("Non-regular bundle resource");
    }
  }
  visit();
  return files.sort();
}

function readManifest(directory) {
  const file = join(directory, "bundle.json");
  if (regularFile(file).size > MAX_MANIFEST_BYTES) throw new Error("Bundle manifest is too large");
  return JSON.parse(readFileSync(file, "utf8"));
}

function writeManifest(directory, manifest, files = bundleFiles(directory)) {
  const hashes = Object.fromEntries(files.map((file) => [file, hashFileSync(join(directory, file))]));
  const document = { ...manifest, formatVersion: MANIFEST_FORMAT, files: hashes,
    sha256: hashes[executable(manifest.target)], licenseSha256: hashes["LICENSE.upstream"] };
  const encoded = JSON.stringify(document, null, 2) + "\n";
  if (Buffer.byteLength(encoded) > MAX_MANIFEST_BYTES) throw new Error("Bundle manifest is too large");
  writeFileSync(join(directory, "bundle.json"), encoded);
}

function verifyBundleDirectory(directory, target) {
  if (!Object.hasOwn(TARGETS, target)) throw new Error("Unsupported OpenCode bundle target");
  try {
    const actualFiles = bundleFiles(directory);
    const manifest = readManifest(directory);
    if (manifest === null || Array.isArray(manifest) || manifest.formatVersion !== MANIFEST_FORMAT ||
        manifest.version !== VERSION || manifest.target !== target || manifest.source !== `${RELEASE}/${TARGETS[target][0]}` ||
        manifest.archiveSha256 !== TARGETS[target][1] || manifest.files === null || typeof manifest.files !== "object" || Array.isArray(manifest.files)) throw invalid(target);
    const files = Object.keys(manifest.files);
    if (files.length === 0 || files.length > MAX_FILES || files.some((file) => !safePath(file) || file === "bundle.json" || typeof manifest.files[file] !== "string" || !HASH.test(manifest.files[file])) ||
        new Set(files.map((file) => file.toLowerCase())).size !== files.length ||
        !Object.hasOwn(manifest.files, executable(target)) || !Object.hasOwn(manifest.files, "LICENSE.upstream") ||
        manifest.sha256 !== manifest.files[executable(target)] || manifest.licenseSha256 !== manifest.files["LICENSE.upstream"] ||
        JSON.stringify(files.sort()) !== JSON.stringify(actualFiles)) throw invalid(target);
    for (const file of files) if (manifest.files[file] !== hashFileSync(join(directory, file))) throw invalid(target);
    return manifest;
  } catch {
    throw invalid(target);
  }
}

function verifyBundleSync(root, target) {
  return verifyBundleDirectory(join(root, target), target);
}

export async function verifyBundle(root, target) {
  return verifyBundleSync(root, target);
}

function extractArchive(archive, destination) {
  const result = process.platform === "win32" || archive.endsWith(".tar.gz")
    ? spawnSync("tar", ["-xf", archive, "-C", destination], { stdio: "inherit", windowsHide: true })
    : spawnSync("unzip", ["-q", archive, "-d", destination], { stdio: "inherit" });
  if (result.error || result.status !== 0) throw new Error("OpenCode archive extraction failed");
}

export async function prepareBundle({ targets, root = DEFAULT_ROOT, downloadArtifact = download, extract = extractArchive, hashArchive = sha256 } = {}) {
  // Validate ALL targets before any disk/network work; no arbitrary path segment.
  if (!Array.isArray(targets) || !targets.length || targets.some((target) => !Object.hasOwn(TARGETS, target))) {
    throw new Error("Unsupported OpenCode bundle target");
  }
  await mkdir(root, { recursive: true });
  if (!lstatSync(root).isDirectory() || lstatSync(root).isSymbolicLink()) throw new Error("Invalid OpenCode preparation root");
  for (const target of [...new Set(targets)]) {
    try { await verifyBundle(root, target); continue; } catch { /* Rebuild invalid/missing output. */ }
    const [asset, expected] = TARGETS[target];
    const cache = join(root, "downloads", VERSION);
    await mkdir(cache, { recursive: true });
    const archive = join(cache, asset);
    await downloadArtifact(`${RELEASE}/${asset}`, archive);
    if (await hashArchive(archive) !== expected) throw new Error(`OpenCode archive checksum mismatch for ${target}`);
    const staging = await mkdtemp(join(root, ".prepare-"));
    try {
      await extract(archive, staging);
      // The checksum pins the trusted archive; refuse links/unsafe output before
      // touching any extracted resource or creating our reserved manifest.
      bundleFiles(staging, { allowManifest: false });
      const binary = join(staging, executable(target));
      if (!target.startsWith("win32-")) await chmod(binary, 0o755);
      const license = join(cache, "LICENSE.upstream");
      await downloadArtifact(`https://raw.githubusercontent.com/anomalyco/opencode/v${VERSION}/LICENSE`, license);
      await copyFile(license, join(staging, "LICENSE.upstream"));
      writeManifest(staging, {
        version: VERSION, target, source: `${RELEASE}/${asset}`,
        archiveSha256: expected,
      });
      verifyBundleDirectory(staging, target);
      // The only recursive replacement is the validated target child of root.
      await rm(join(root, target), { recursive: true, force: true });
      await rename(staging, join(root, target));
      await verifyBundle(root, target);
    } finally {
      await rm(staging, { recursive: true, force: true });
    }
  }
}

function resourceTargets(root) {
  if (!lstatSync(root).isDirectory() || lstatSync(root).isSymbolicLink()) throw new Error("Invalid OpenCode resource root");
  const targets = readdirSync(root);
  if (!targets.length || targets.some((target) => !Object.hasOwn(TARGETS, target))) throw new Error("Unexpected OpenCode resource target");
  return targets.sort();
}

function isMachO(file) {
  const descriptor = openSync(file, "r");
  try {
    const magic = Buffer.alloc(4);
    return readSync(descriptor, magic, 0, 4, 0) === 4 &&
      ["feedface", "cefaedfe", "feedfacf", "cffaedfe", "cafebabe", "bebafeca", "cafebabf", "bfbafeca"].includes(magic.toString("hex"));
  } finally {
    closeSync(descriptor);
  }
}

/** electron-builder mac.sign hook; it supplies the resolved identity/keychain. */
export async function signMacApp(options, { signApp } = {}) {
  const root = join(options.app, "Contents", "Resources", "opencode-cli");
  const targets = resourceTargets(root);
  const originals = targets.map((target) => {
    const manifest = verifyBundleSync(root, target);
    const mutable = new Set(Object.keys(manifest.files).filter((file) => target.startsWith("darwin-") && isMachO(join(root, target, file))));
    return { target, manifest, mutable };
  });
  let sealed = false;
  const previousOptions = options.optionsForFile;
  const signing = signApp ?? (await import("@electron/osx-sign")).signAsync;
  // osx-sign signs nested code first and calls this synchronous callback for
  // the outer .app last. Hash the final child bytes BEFORE its resource seal.
  await signing({ ...options, optionsForFile(file) {
    const perFile = previousOptions?.(file);
    if (resolve(file) === resolve(options.app)) {
      if (sealed) throw new Error("Unexpected repeated outer application signing");
      for (const { target, manifest, mutable } of originals) {
        const directory = join(root, target);
        const files = bundleFiles(directory);
        if (JSON.stringify(files) !== JSON.stringify(Object.keys(manifest.files).sort())) throw invalid(target);
        for (const file of files) {
          if (!mutable.has(file) && hashFileSync(join(directory, file)) !== manifest.files[file]) throw invalid(target);
        }
        writeManifest(directory, manifest, files);
      }
      sealed = true;
    }
    return perFile;
  } });
  if (!sealed) throw new Error("OpenCode manifests were not sealed before application signing");
  for (const target of targets) verifyBundleSync(root, target);
}

export async function sign(options) {
  return signMacApp(options);
}

/** Verify the actual copied/signed resources, not merely the preparation cache. */
export async function verifyPackagedBundles(output, platform, expectedTargets = []) {
  if (expectedTargets.some((target) => !Object.hasOwn(TARGETS, target))) throw new Error("Unsupported OpenCode bundle target");
  let count = 0;
  for (const entry of readdirSync(output, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue;
    const resourceDirectory = platform === "mac"
      ? join(output, entry.name, "Agents Anywhere.app", "Contents", "Resources")
      : join(output, entry.name, "resources");
    try { lstatSync(resourceDirectory); } catch (error) { if (error.code === "ENOENT") continue; throw error; }
    const root = join(resourceDirectory, "opencode-cli");
    const targets = resourceTargets(root);
    if (expectedTargets.some((target) => !targets.includes(target))) throw new Error("Packaged OpenCode target is missing");
    for (const target of targets) verifyBundleSync(root, target);
    count++;
  }
  if (!count) throw new Error("Packaged OpenCode resources were not found");
  return count;
}

async function main() {
  const targets = (process.env.OPENCODE_BUNDLE_TARGETS || `${process.platform}-${process.arch}`).split(",");
  if (process.argv.includes("--verify")) {
    for (const target of targets) await verifyBundle(DEFAULT_ROOT, target);
  } else {
    await prepareBundle({ targets });
  }
  console.log(`OpenCode CLI bundle ${VERSION}: ${targets.join(", ")}`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  main().catch((error) => { console.error(error.message); process.exitCode = 1; });
}
