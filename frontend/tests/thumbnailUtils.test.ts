import assert from "node:assert/strict";
import { test } from "node:test";
import { inferTaskAspectRatio } from "../src/lightbox";
import type { VideoTaskDetail } from "../src/types";
import { extractImageThumbnailUrl, toAssetThumbnailUrl } from "../src/utils";

const baseTask: VideoTaskDetail = {
  task_id: "t1",
  status: "succeeded",
  asset_type: "image",
  provider: "test",
  model: "model",
  scene_id: null,
  scene_title: null,
  generation_id: null,
  parent_version_id: null,
  version_number: null,
  queue_position: null,
  created_at: "",
  updated_at: "",
  operation: "generate",
  prompt: "test",
  negative_prompt: null,
  duration_sec: null,
  resolution: "16:9",
  fps: null,
  seed: null,
  provider_options: {},
  subject_bindings: [],
  estimated_cost: null,
  actual_cost: null,
  currency: null,
  cost_source: "unknown",
  result: null,
  error: null,
};

test("toAssetThumbnailUrl only rewrites eligible gateway asset URLs", () => {
  assert.equal(toAssetThumbnailUrl("/v1/assets/t1/image_1.png", 512), "/v1/assets/t1/image_1.png?w=512");
  assert.equal(toAssetThumbnailUrl("/v1/assets/t1/image_1.png?v=1", 256), "/v1/assets/t1/image_1.png?v=1&w=256");
  assert.equal(toAssetThumbnailUrl("/v1/assets/t1/image_1.png?w=1024", 512), "/v1/assets/t1/image_1.png?w=1024");
  assert.equal(toAssetThumbnailUrl("/v1/assets/t1/thumb_1.webp", 512), "/v1/assets/t1/thumb_1.webp");
  assert.equal(toAssetThumbnailUrl("/v1/assets/t1/image_1.svg", 512), "/v1/assets/t1/image_1.svg");
  assert.equal(toAssetThumbnailUrl("https://cdn.example/image.png", 512), "https://cdn.example/image.png");
  assert.equal(toAssetThumbnailUrl("/fixture.png?a=1", 512), "/fixture.png?a=1");
  assert.equal(toAssetThumbnailUrl("/result.png", 1024), "/result.png");
});

test("extractImageThumbnailUrl prefers precomputed thumbnail and falls back cleanly", () => {
  const precomputed: VideoTaskDetail = {
    ...baseTask,
    result: {
      image_outputs: [{ index: 0, url: "https://cdn.example/a.png", local_url: "/v1/assets/t1/image_1.png" }],
      image_thumbnails: { "0": "/v1/assets/t1/thumb_1.webp" },
    },
  };
  assert.equal(extractImageThumbnailUrl(precomputed, 0, 512), "/v1/assets/t1/thumb_1.webp");

  const legacyLocal: VideoTaskDetail = {
    ...baseTask,
    result: {
      image_outputs: [{ index: 0, url: null, local_url: "/v1/assets/t1/image_1.png" }],
    },
  };
  assert.equal(extractImageThumbnailUrl(legacyLocal, 0, 512), "/v1/assets/t1/image_1.png?w=512");
});

test("inferTaskAspectRatio prioritizes stored image_dimensions over requested ratio", () => {
  const withDims: VideoTaskDetail = {
    ...baseTask,
    resolution: "16:9",
    provider_options: { width: 100, height: 100 },
    result: {
      image_dimensions: { "0": { width: 900, height: 1200 } },
    },
  };
  assert.equal(inferTaskAspectRatio(withDims), 0.75);
});
