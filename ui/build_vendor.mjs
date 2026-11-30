import {copyFile, mkdir} from "node:fs/promises";

const source = new URL("node_modules/hls.js/", import.meta.url);
const output = new URL("../static/vendor/", import.meta.url);
await mkdir(output, {recursive: true});
await copyFile(new URL("dist/hls.min.js", source), new URL("hls.min.js", output));
await copyFile(new URL("LICENSE", source), new URL("hls-LICENSE.txt", output));

const segmentation = new URL("node_modules/@mediapipe/selfie_segmentation/", import.meta.url);
const cameraVendor = new URL("selfie-segmentation/", output);
await mkdir(cameraVendor, {recursive: true});
const cameraFiles = [
  "selfie_segmentation.js",
  "selfie_segmentation.binarypb",
  "selfie_segmentation_solution_simd_wasm_bin.data",
  "selfie_segmentation_solution_simd_wasm_bin.js",
  "selfie_segmentation_solution_simd_wasm_bin.wasm",
  "selfie_segmentation_solution_wasm_bin.js",
  "selfie_segmentation_solution_wasm_bin.wasm",
  "selfie_segmentation.tflite",
  "selfie_segmentation_landscape.tflite",
];
await Promise.all(cameraFiles.map(name =>
  copyFile(new URL(name, segmentation), new URL(name, cameraVendor))));
await copyFile(new URL("mediapipe-selfie-LICENSE.txt", import.meta.url), new URL("LICENSE.txt", cameraVendor));
