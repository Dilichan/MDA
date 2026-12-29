import commonjs from "@rollup/plugin-commonjs";
import json from "@rollup/plugin-json";
import { nodeResolve } from "@rollup/plugin-node-resolve";
import replace from "@rollup/plugin-replace";
import typescript from "@rollup/plugin-typescript";
import { readFileSync, rmSync } from "node:fs";
import { fileURLToPath } from "node:url";
import externalGlobals from "rollup-plugin-external-globals";
import importAssets from "rollup-plugin-import-assets";

const manifest = JSON.parse(
  readFileSync(new URL("./plugin.json", import.meta.url), "utf-8"),
);
const outputDirectory = fileURLToPath(new URL("./dist/", import.meta.url));

// The Decky preset used a glob-based deletion plugin whose abandoned
// dependency chain included the vulnerable `braces` package. This local plugin has one
// fixed target derived from this config file and accepts no glob or user input.
const cleanOutput = {
  name: "mda-clean-output",
  buildStart() {
    rmSync(outputDirectory, { recursive: true, force: true });
  },
};

export default {
  input: "./src/index.tsx",
  plugins: [
    cleanOutput,
    typescript(),
    json(),
    commonjs(),
    nodeResolve({ browser: true }),
    externalGlobals({
      react: "SP_REACT",
      "react/jsx-runtime": "SP_JSX",
      "react-dom": "SP_REACTDOM",
      "@decky/ui": "DFL",
      "@decky/manifest": JSON.stringify(manifest),
    }),
    replace({
      preventAssignment: false,
      "process.env.NODE_ENV": JSON.stringify(process.env.NODE_ENV || "production"),
    }),
    importAssets({
      publicPath: `http://127.0.0.1:1337/plugins/${manifest.name}/`,
    }),
  ],
  context: "window",
  external: ["react", "react-dom", "@decky/ui"],
  treeshake: {
    pureExternalImports: {
      pure: ["@decky/ui", "@decky/api"],
    },
    preset: "smallest",
  },
  output: {
    dir: "dist",
    format: "esm",
    sourcemap: true,
    sourcemapPathTransform: (relativeSourcePath) =>
      relativeSourcePath.replace(
        /^\.\.\//,
        `decky://decky/plugin/${encodeURIComponent(manifest.name)}/`,
      ),
    exports: "default",
  },
};
