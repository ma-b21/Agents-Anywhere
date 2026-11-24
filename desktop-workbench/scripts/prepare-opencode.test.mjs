import assert from "node:assert/strict";
import { cp, mkdtemp, mkdir, readFile, rm, symlink, writeFile } from "node:fs/promises";
import { readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { MANIFEST_FORMAT, prepareBundle, sha256, signMacApp, verifyBundle, verifyPackagedBundles, VERSION, TARGETS } from "./prepare-opencode.mjs";

async function temporary(t) {
  const root = await mkdtemp(path.join(os.tmpdir(), "aa-opencode-bundle-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  return root;
}

async function prepared(t, target = "win32-x64", extra = {}) {
  const root = await temporary(t);
  await prepareBundle({ root, targets: [target],
    downloadArtifact: (_url, file) => writeFile(file, "synthetic asset"),
    hashArchive: async () => TARGETS[target][1],
    extract: async (_archive, directory) => {
      await writeFile(path.join(directory, target.startsWith("win32-") ? "opencode.exe" : "opencode"),
        target.startsWith("darwin-") ? Buffer.concat([Buffer.from("cffaedfe", "hex"), Buffer.from("unsigned native code")]) : "executable");
      await mkdir(path.join(directory, "support"));
      await writeFile(path.join(directory, "support", "native.dll"), "dependency");
      if (target.startsWith("darwin-")) await writeFile(path.join(directory, "support", "native.dylib"), Buffer.concat([Buffer.from("cffaedfe", "hex"), Buffer.from("unsigned native library")]));
    }, ...extra,
  });
  return { root, directory: path.join(root, target), target };
}

async function editManifest(directory, mutate) {
  const file = path.join(directory, "bundle.json");
  const manifest = JSON.parse(await readFile(file, "utf8"));
  mutate(manifest);
  await writeFile(file, JSON.stringify(manifest));
}

test("validates all targets before disk/network/extraction", async (t) => {
  const root = path.join(await temporary(t), "missing");
  await assert.rejects(prepareBundle({ root, targets: ["win32-x64", "../outside"], downloadArtifact: () => assert.fail("network") }), /Unsupported/);
  await assert.rejects(readFile(path.join(root, "bundle.json")), /ENOENT/);
});

test("checksum mismatch stops before extraction or output replacement", async (t) => {
  const root = await temporary(t);
  await mkdir(path.join(root, "win32-x64"));
  await writeFile(path.join(root, "win32-x64", "sentinel"), "existing");
  await assert.rejects(prepareBundle({ root, targets: ["win32-x64"],
    downloadArtifact: (_url, file) => writeFile(file, "synthetic invalid archive"),
    extract: () => assert.fail("extract before checksum"),
  }), /checksum mismatch/);
  assert.equal(await readFile(path.join(root, "win32-x64", "sentinel"), "utf8"), "existing");
});

test("complete offline preparation copies all assets and license, verifies reuse/tampering", async (t) => {
  const root = await temporary(t);
  let downloads = 0;
  const options = { root, targets: ["win32-x64"],
    downloadArtifact: async (url, file) => { downloads++; await writeFile(file, url.endsWith("LICENSE") ? "synthetic MIT license" : "synthetic archive"); },
    hashArchive: async () => TARGETS["win32-x64"][1],
    extract: async (_archive, directory) => {
      await writeFile(path.join(directory, "opencode.exe"), "synthetic executable, never run");
      await mkdir(path.join(directory, "support"));
      await writeFile(path.join(directory, "support", "native.dll"), "preserve dependencies");
    },
  };
  await prepareBundle(options);
  const manifest = await verifyBundle(root, "win32-x64");
  assert.equal(manifest.version, VERSION);
  assert.equal(manifest.formatVersion, MANIFEST_FORMAT);
  assert.deepEqual(Object.keys(manifest.files).sort(), ["LICENSE.upstream", "opencode.exe", "support/native.dll"]);
  assert.equal(await readFile(path.join(root, "win32-x64", "support", "native.dll"), "utf8"), "preserve dependencies");
  await prepareBundle(options);
  assert.equal(downloads, 2, "valid output reused without download");
  await writeFile(path.join(root, "win32-x64", "opencode.exe"), "tampered");
  await assert.rejects(verifyBundle(root, "win32-x64"), /Invalid/);
});

for (const mutation of ["missing", "changed", "extra"]) {
  test(`verification rejects ${mutation} dependencies, not only the executable`, async (t) => {
    const { root, target, directory } = await prepared(t);
    if (mutation === "missing") await rm(path.join(directory, "support", "native.dll"));
    else await writeFile(path.join(directory, "support", mutation === "extra" ? "injected.dll" : "native.dll"), "modified");
    await assert.rejects(verifyBundle(root, target), /Invalid/);
  });
}

for (const unsafe of ["../escape.dll", "/absolute.dll", "support\\native.dll", "C:/outside.dll", "support/./native.dll", "support/../native.dll", "NUL", "support/file.", "support/file "]) {
  test(`verification rejects unsafe manifest path ${JSON.stringify(unsafe)}`, async (t) => {
    const { root, target, directory } = await prepared(t);
    await editManifest(directory, (manifest) => { manifest.files[unsafe] = "a".repeat(64); });
    await assert.rejects(verifyBundle(root, target), /Invalid/);
  });
}

for (const mutation of ["legacy", "bad hash", "non-string hash", "case alias", "missing license", "wrong executable hash", "wrong source"]) {
  test(`verification rejects ${mutation} manifest`, async (t) => {
    const { root, target, directory } = await prepared(t);
    await editManifest(directory, (manifest) => {
      if (mutation === "legacy") delete manifest.formatVersion;
      if (mutation === "bad hash") manifest.files["support/native.dll"] = "z".repeat(64);
      if (mutation === "non-string hash") manifest.files["support/native.dll"] = [manifest.files["support/native.dll"]];
      if (mutation === "case alias") manifest.files["SUPPORT/native.dll"] = manifest.files["support/native.dll"];
      if (mutation === "missing license") delete manifest.files["LICENSE.upstream"];
      if (mutation === "wrong executable hash") manifest.sha256 = "b".repeat(64);
      if (mutation === "wrong source") manifest.source = "https://untrusted.invalid/opencode.zip";
    });
    await assert.rejects(verifyBundle(root, target), /Invalid/);
  });
}

test("verification rejects oversized manifests and deeply nested directories", async (t) => {
  const { root, target, directory } = await prepared(t);
  const original = await readFile(path.join(directory, "bundle.json"));
  await writeFile(path.join(directory, "bundle.json"), Buffer.alloc(1024 * 1024 + 1, 32));
  await assert.rejects(verifyBundle(root, target), /Invalid/);
  await writeFile(path.join(directory, "bundle.json"), original);
  await mkdir(path.join(directory, ...Array(34).fill("nested")), { recursive: true });
  await assert.rejects(verifyBundle(root, target), /Invalid/);
});

test("verification rejects junction/symlink resources and target roots", async (t) => {
  const { root, target, directory } = await prepared(t);
  const outside = await temporary(t);
  await writeFile(path.join(outside, "outside.dll"), "outside");
  await symlink(outside, path.join(directory, "linked"), process.platform === "win32" ? "junction" : "dir");
  await assert.rejects(verifyBundle(root, target), /Invalid/);
  await rm(path.join(directory, "linked"));
  await rm(directory, { recursive: true });
  await symlink(outside, directory, process.platform === "win32" ? "junction" : "dir");
  await assert.rejects(verifyBundle(root, target), /Invalid/);
});

test("archive output cannot supply our reserved manifest", async (t) => {
  await assert.rejects(prepared(t, "win32-x64", { extract: async (_archive, directory) => {
    await writeFile(path.join(directory, "opencode.exe"), "executable");
    await writeFile(path.join(directory, "bundle.json"), "untrusted archive manifest");
  } }), /reserved/);
});

test("archive output cannot alias reserved resource names", async (t) => {
  await assert.rejects(prepared(t, "win32-x64", { extract: async (_archive, directory) => {
    await writeFile(path.join(directory, "opencode.exe"), "executable");
    await writeFile(path.join(directory, "Bundle.JSON"), "archive manifest alias");
  } }), /reserved/);
});

test("archive links are refused before license copying or replacement", async (t) => {
  const outside = await temporary(t);
  await assert.rejects(prepared(t, "win32-x64", { extract: async (_archive, directory) => {
    await writeFile(path.join(directory, "opencode.exe"), "executable");
    await symlink(outside, path.join(directory, "support"), process.platform === "win32" ? "junction" : "dir");
  } }), /links/);
});

test("all supported platform families share the full-resource contract", async (t) => {
  for (const target of ["win32-arm64", "linux-x64", "linux-arm64", "darwin-x64"]) {
    const { root } = await prepared(t, target);
    assert.equal((await verifyBundle(root, target)).target, target);
  }
});

async function macApplication(t) {
  const { root: cache, target } = await prepared(t, "darwin-arm64");
  const output = await temporary(t);
  const app = path.join(output, "mac-arm64", "Agents Anywhere.app");
  const root = path.join(app, "Contents", "Resources", "opencode-cli");
  await mkdir(root, { recursive: true });
  await cp(path.join(cache, target), path.join(root, target), { recursive: true });
  return { cache, output, app, root, target, binary: path.join(root, target, "opencode") };
}

test("mac signing seals post-codesign bytes before the outer app, leaving preparation cache untouched", async (t) => {
  const fixture = await macApplication(t);
  const original = await verifyBundle(fixture.cache, fixture.target);
  let sealedBytes;
  let previousCalled = 0;
  await signMacApp({ app: fixture.app, identity: "synthetic identity", keychain: "synthetic keychain", optionsForFile: () => { previousCalled++; return { hardenedRuntime: true }; } }, {
    signApp: async (options) => {
      assert.equal(options.identity, "synthetic identity");
      assert.equal(options.keychain, "synthetic keychain");
      assert.deepEqual(options.optionsForFile(fixture.binary), { hardenedRuntime: true });
      writeFileSync(fixture.binary, Buffer.concat([readFileSync(fixture.binary), Buffer.from(" synthetic embedded signature")]));
      const library = path.join(fixture.root, fixture.target, "support", "native.dylib");
      writeFileSync(library, Buffer.concat([readFileSync(library), Buffer.from(" synthetic library signature")]));
      assert.deepEqual(options.optionsForFile(fixture.app), { hardenedRuntime: true });
      sealedBytes = readFileSync(path.join(fixture.root, fixture.target, "bundle.json"));
      const sealed = JSON.parse(sealedBytes);
      assert.notEqual(sealed.sha256, original.sha256, "outer signature must seal post-child-signature hash");
      assert.equal(sealed.files.opencode, await sha256(fixture.binary));
      assert.equal(sealed.files["support/native.dylib"], await sha256(library));
    },
  });
  assert.equal(previousCalled, 2);
  assert.deepEqual(await readFile(path.join(fixture.root, fixture.target, "bundle.json")), sealedBytes, "nothing rewrites sealed resources after outer signing");
  assert.equal((await verifyBundle(fixture.cache, fixture.target)).sha256, original.sha256);
  assert.equal(await verifyPackagedBundles(fixture.output, "mac"), 1);
});

test("mac signing cannot rebaseline modified non-code resources", async (t) => {
  const fixture = await macApplication(t);
  await assert.rejects(signMacApp({ app: fixture.app }, { signApp: async (options) => {
    await writeFile(path.join(fixture.root, fixture.target, "LICENSE.upstream"), "unexpected mutation");
    options.optionsForFile(fixture.app);
  } }), /Invalid/);
});

test("mac signing refuses unverified inputs and a missing outer callback", async (t) => {
  const fixture = await macApplication(t);
  await assert.rejects(signMacApp({ app: fixture.app }, { signApp: async () => {} }), /not sealed/);
  await writeFile(fixture.binary, "tampered before signing");
  await assert.rejects(signMacApp({ app: fixture.app }, { signApp: async () => assert.fail("sign unverified input") }), /Invalid/);
});

test("mac signing detects code changed after the outer seal", async (t) => {
  const fixture = await macApplication(t);
  await assert.rejects(signMacApp({ app: fixture.app }, { signApp: async (options) => {
    options.optionsForFile(fixture.app);
    await writeFile(fixture.binary, "late modification");
  } }), /Invalid/);
});

test("packaged-resource verification checks the copied dependencies", async (t) => {
  const fixture = await macApplication(t);
  await assert.rejects(verifyPackagedBundles(fixture.output, "mac", ["darwin-x64"]), /target is missing/);
  await rm(path.join(fixture.root, fixture.target, "support", "native.dll"));
  await assert.rejects(verifyPackagedBundles(fixture.output, "mac"), /Invalid/);
  await assert.rejects(verifyPackagedBundles(await temporary(t), "win"), /not found/);
});

test("Windows retains upstream CLI bytes while still signing AA and installers", async () => {
  const require = createRequire(import.meta.url);
  const { WinPackager } = require("app-builder-lib");
  const project = path.resolve(import.meta.dirname, "..");
  const pkg = JSON.parse(await readFile(path.join(project, "package.json"), "utf8"));
  const packager = { platformSpecificBuildOptions: pkg.build.win };
  const shouldSign = (file) => WinPackager.prototype.shouldSignFile.call(packager, file);
  assert.equal(shouldSign("C:\\release\\resources\\opencode-cli\\win32-x64\\opencode.exe"), false);
  assert.equal(shouldSign("C:\\release\\Agents Anywhere.exe"), true);
  assert.equal(shouldSign("C:\\release\\Agents Anywhere Setup.exe"), true);
  assert.equal(shouldSign("C:\\release\\resources\\opencode-cli\\win32-x64\\support\\future-helper.exe"), true);
});

test("Windows final-resource gate rejects future helpers modified by Authenticode", async (t) => {
  const { root, target, directory } = await prepared(t, "win32-x64", { extract: async (_archive, destination) => {
    await writeFile(path.join(destination, "opencode.exe"), "executable");
    await writeFile(path.join(destination, "future-helper.exe"), "upstream helper");
  } });
  const output = await temporary(t);
  const packagedRoot = path.join(output, "win-unpacked", "resources", "opencode-cli");
  await mkdir(packagedRoot, { recursive: true });
  await cp(directory, path.join(packagedRoot, target), { recursive: true });
  assert.equal(await verifyPackagedBundles(output, "win", [target]), 1);
  await writeFile(path.join(packagedRoot, target, "future-helper.exe"), "post-copy signature changed helper bytes");
  await assert.rejects(verifyPackagedBundles(output, "win", [target]), /Invalid/);
  await verifyBundle(root, target);
});

test("distribution and Electron use same bundled resource and all requested architectures", async () => {
  const project = path.resolve(import.meta.dirname, "..");
  const pkg = JSON.parse(await readFile(path.join(project, "package.json"), "utf8"));
  assert.ok(pkg.build.extraResources.some((entry) => entry.from === ".cache/opencode-bundle" && entry.to === "opencode-cli"));
  const dist = await readFile(path.join(project, "scripts", "dist-desktop.mjs"), "utf8");
  assert.match(dist, /OPENCODE_BUNDLE_TARGETS: uvTargets\.join/);
  assert.match(dist, /\["bundle:opencode", "--verify"\]/);
  assert.match(dist, /await verifyPackagedBundles\(OUTPUT_DIR, platform, uvTargets\)/);
  assert.equal(pkg.build.mac.sign, "scripts/prepare-opencode.mjs");
  for (const key of ["win32-x64", "win32-arm64", "darwin-x64", "darwin-arm64"]) {
    assert.equal(TARGETS[key][1].length, 64);
  }
});
