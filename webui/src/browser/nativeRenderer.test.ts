import { describe, expect, it } from "vitest";
import type { VectorTileFeature } from "@mapbox/vector-tile";
import { transportation } from "./nativeRenderer";

function strokes(properties: Record<string, string>, enabled: string[]) {
  const recorded: { width: number; dash: number[] }[] = [];
  let dash: number[] = [];
  const context = {
    lineWidth: 0,
    beginPath() {},
    moveTo() {},
    lineTo() {},
    setLineDash(value: number[]) {
      dash = value;
    },
    stroke(this: { lineWidth: number }) {
      recorded.push({ width: this.lineWidth, dash });
    },
  } as unknown as CanvasRenderingContext2D;
  const feature = {
    properties,
    type: 2,
    extent: 4096,
    loadGeometry: () => [
      [
        { x: 0, y: 0 },
        { x: 4096, y: 4096 },
      ],
    ],
  } as unknown as VectorTileFeature;
  transportation(context, [feature], 16, new Set(enabled), true, {
    scale: 1,
    offsetX: 0,
    offsetY: 0,
  });
  return recorded;
}

describe("walking transportation rendering", () => {
  it("keeps pedestrian streets solid when trail detail is disabled", () => {
    expect(strokes({ class: "path", subclass: "pedestrian" }, ["roads"])).toEqual([
      { width: 2, dash: [] },
    ]);
  });

  it("does not paint pedestrian streets again as dashed trails", () => {
    expect(strokes({ class: "path", subclass: "pedestrian" }, ["roads", "paths"])).toHaveLength(1);
  });

  it("retains footways and steps when walking path detail is enabled", () => {
    for (const roadClass of ["footway", "steps", "path"]) {
      expect(strokes({ class: roadClass }, ["paths"])).toEqual([{ width: 1, dash: [1, 5] }]);
      expect(strokes({ class: roadClass }, ["roads"])).toEqual([]);
    }
  });

  it("retains pedestrian streets when only walking paths are selected", () => {
    expect(strokes({ class: "path", subclass: "pedestrian" }, ["paths"])).toEqual([
      { width: 2, dash: [] },
    ]);
  });

  it("uses one stroke with distinct highway and local-road weights", () => {
    expect(strokes({ class: "motorway" }, ["highways"])).toEqual([{ width: 3, dash: [] }]);
    expect(strokes({ class: "minor" }, ["roads"])).toEqual([{ width: 1, dash: [] }]);
    expect(strokes({ class: "rail" }, ["transit"])).toEqual([{ width: 1, dash: [4, 2] }]);
  });
});
