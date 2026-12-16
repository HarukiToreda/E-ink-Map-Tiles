import type { MapSource, MapStyle } from "../models";
import { sourceMaxZoom } from "./mapConfig";
import type { TileCoordinate } from "./tiles";

export const UPSTREAM_DOWNLOAD_LIMIT_BYTES = 250 * 1024 * 1024;
export const UPSTREAM_DOWNLOAD_WARNING_BYTES = 200 * 1024 * 1024;

export class UpstreamDownloadLimitError extends Error {
  constructor() {
    super("OpenFreeMap tile download stopped at the 250 MB safety limit");
    this.name = "UpstreamDownloadLimitError";
  }
}

// Initial size assumptions for OpenFreeMap tiles, pending export measurements.
const OPENFREEMAP_AVERAGE_BYTES = [
  45_000, 55_000, 65_000, 75_000, 85_000, 95_000, 105_000, 115_000, 125_000, 135_000, 145_000,
  155_000, 165_000, 175_000, 185_000,
] as const;

export interface UpstreamEstimateSession {
  render: { source: MapSource; style?: MapStyle };
}

function sourceRequest(tile: TileCoordinate, source: MapSource): TileCoordinate {
  const zoom = Math.min(tile.z, sourceMaxZoom(source));
  const factor = 2 ** (tile.z - zoom);
  return { z: zoom, x: Math.floor(tile.x / factor), y: Math.floor(tile.y / factor) };
}

export function estimateUpstreamDownloadBytes(
  tiles: readonly TileCoordinate[],
  session: UpstreamEstimateSession,
): number {
  if (session.render.source !== "openfreemap-vector") return 0;
  const sourceTiles = new Map<string, number>();
  for (const tile of tiles) {
    const sourceTile = sourceRequest(tile, session.render.source);
    sourceTiles.set(`${sourceTile.z}/${sourceTile.x}/${sourceTile.y}`, sourceTile.z);
  }
  let bytes = 0;
  for (const zoom of sourceTiles.values()) bytes += OPENFREEMAP_AVERAGE_BYTES[zoom];
  return bytes;
}

export function estimateUpstreamDownloadBytesByZoom(
  zooms: readonly { zoom: number; tile_count: number }[],
  session: UpstreamEstimateSession,
): number {
  if (session.render.source !== "openfreemap-vector") return 0;
  const maximum = sourceMaxZoom(session.render.source);
  let bytes = 0,
    approximateParents = 0;
  for (const { zoom, tile_count } of zooms) {
    const sourceZoom = Math.min(zoom, maximum);
    const overzoomFactor = 2 ** Math.max(0, zoom - sourceZoom);
    const approximateSourceTiles = Math.ceil(tile_count / overzoomFactor ** 2);
    if (sourceZoom === maximum)
      approximateParents = Math.max(approximateParents, approximateSourceTiles);
    else bytes += approximateSourceTiles * OPENFREEMAP_AVERAGE_BYTES[sourceZoom];
  }
  return bytes + approximateParents * OPENFREEMAP_AVERAGE_BYTES[maximum];
}

export class UpstreamDownloadBudget {
  private downloaded = 0;

  constructor(readonly limit = UPSTREAM_DOWNLOAD_LIMIT_BYTES) {}

  get downloadedBytes(): number {
    return this.downloaded;
  }

  async read(response: Response, signal?: AbortSignal): Promise<Uint8Array> {
    const declaredLength = Number(response.headers.get("content-length"));
    if (
      Number.isFinite(declaredLength) &&
      declaredLength > 0 &&
      this.downloaded + declaredLength > this.limit
    ) {
      await response.body?.cancel();
      throw this.limitError();
    }
    if (!response.body) return this.consume(new Uint8Array(await response.arrayBuffer()));

    const reader = response.body.getReader();
    const chunks: Uint8Array[] = [];
    let length = 0;
    try {
      while (true) {
        signal?.throwIfAborted();
        const { done, value } = await reader.read();
        if (done) break;
        this.consume(value);
        chunks.push(value);
        length += value.byteLength;
      }
    } catch (error) {
      await reader.cancel().catch(() => undefined);
      throw error;
    }
    const bytes = new Uint8Array(length);
    let offset = 0;
    for (const chunk of chunks) {
      bytes.set(chunk, offset);
      offset += chunk.byteLength;
    }
    return bytes;
  }

  private consume(bytes: Uint8Array): Uint8Array {
    this.downloaded += bytes.byteLength;
    if (this.downloaded > this.limit) throw this.limitError();
    return bytes;
  }

  private limitError(): UpstreamDownloadLimitError {
    return new UpstreamDownloadLimitError();
  }
}
