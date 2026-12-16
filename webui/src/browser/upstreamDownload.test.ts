import { describe, expect, it } from "vitest";
import {
  estimateUpstreamDownloadBytes,
  estimateUpstreamDownloadBytesByZoom,
  UpstreamDownloadBudget,
} from "./upstreamDownload";

describe("upstream download estimates", () => {
  it("deduplicates source parents when display tiles are overzoomed", () => {
    const bytes = estimateUpstreamDownloadBytes(
      [
        { z: 14, x: 10, y: 15 },
        { z: 15, x: 20, y: 30 },
        { z: 15, x: 21, y: 30 },
      ],
      { render: { source: "openfreemap-vector", style: "osm-eink" } },
    );
    expect(bytes).toBe(185_000);
  });

  it("excludes terrain requests from the estimate", () => {
    const plain = estimateUpstreamDownloadBytes([{ z: 14, x: 10, y: 10 }], {
      render: { source: "openfreemap-vector", style: "osm-eink" },
    });
    const topo = estimateUpstreamDownloadBytes([{ z: 14, x: 10, y: 10 }], {
      render: { source: "openfreemap-vector", style: "osm-eink-topo" },
    });
    expect(topo).toBe(plain);
  });

  it("excludes USGS tiles from both estimates", () => {
    const session = { render: { source: "usgs-topo", style: "osm-eink" } } as const;
    expect(estimateUpstreamDownloadBytes([{ z: 14, x: 10, y: 10 }], session)).toBe(0);
    expect(estimateUpstreamDownloadBytesByZoom([{ zoom: 14, tile_count: 1 }], session)).toBe(0);
  });

  it("approximates overzoomed parents from per-zoom tile counts", () => {
    expect(
      estimateUpstreamDownloadBytesByZoom([{ zoom: 16, tile_count: 16 }], {
        render: { source: "openfreemap-vector", style: "osm-eink" },
      }),
    ).toBe(185_000);
  });
});

describe("UpstreamDownloadBudget", () => {
  it("counts response bytes and stops at the configured limit", async () => {
    const budget = new UpstreamDownloadBudget(5);
    await expect(budget.read(new Response(new Uint8Array([1, 2, 3])))).resolves.toEqual(
      new Uint8Array([1, 2, 3]),
    );
    await expect(budget.read(new Response(new Uint8Array([4, 5, 6])))).rejects.toThrow(
      "250 MB safety limit",
    );
  });

  it("rejects a known oversized body before reading it", async () => {
    const budget = new UpstreamDownloadBudget(2);
    const response = new Response(new Uint8Array([1, 2, 3]), {
      headers: { "content-length": "3" },
    });
    await expect(budget.read(response)).rejects.toThrow("250 MB safety limit");
    expect(budget.downloadedBytes).toBe(0);
  });
});
