import type maplibregl from 'maplibre-gl';

export type ResultKind = 'raster' | 'vector' | 'asset';

export interface ResultRecord {
  id: string;
  kind: ResultKind;
  title: string;
  year: number;
  created: string;
  visible: boolean;
  bounds: [number, number, number, number] | null;
  filename: string;
  size: number;
  summary: string;
}

const PREFIX = 'tj-result-';
const RESULTS_CHANGED_EVENT = 'tj-results-changed';
const RESULT_FOCUS_EVENT = 'tj-result-focus';

function isValidBounds(b: unknown): b is [number, number, number, number] {
  if (!Array.isArray(b) || b.length !== 4) return false;
  const [w, s, e, n] = b;
  if (
    typeof w !== 'number' ||
    typeof s !== 'number' ||
    typeof e !== 'number' ||
    typeof n !== 'number'
  ) {
    return false;
  }
  if (![w, s, e, n].every(Number.isFinite)) return false;
  return w >= -180 && e <= 180 && s >= -90 && n <= 90 && w <= e && s <= n;
}

function isValidRecord(item: unknown): item is ResultRecord {
  if (!item || typeof item !== 'object') return false;
  const rec = item as Partial<ResultRecord>;
  return (
    typeof rec.id === 'string' &&
    rec.id.trim().length > 0 &&
    (rec.kind === 'raster' || rec.kind === 'vector' || rec.kind === 'asset') &&
    typeof rec.visible === 'boolean'
  );
}

function sourceIdOf(id: string): string {
  return `${PREFIX}src-${id}`;
}

function layerIdsOf(record: Pick<ResultRecord, 'id' | 'kind'>): string[] {
  if (record.kind === 'raster') {
    return [`${PREFIX}lyr-${record.id}`];
  }
  if (record.kind === 'vector') {
    return [
      `${PREFIX}fill-${record.id}`,
      `${PREFIX}line-${record.id}`,
      `${PREFIX}pt-${record.id}`,
    ];
  }
  return [];
}

function safeOrigin(): string {
  return typeof window !== 'undefined' && window.location ? window.location.origin : '';
}

function hasLiveStyle(map: maplibregl.Map): boolean {
  try {
    return Boolean(map.getStyle());
  } catch {
    return false;
  }
}

export function attachResultMap(map: maplibregl.Map): () => void {
  let disposed = false;
  let refreshSeq = 0;
  let activeController: AbortController | null = null;
  let styleReady = hasLiveStyle(map);

  const managedSources = new Set<string>();
  const managedLayers = new Set<string>();
  const managedById = new Map<string, { kind: ResultKind; signature: string }>();

  const removeOne = (id: string) => {
    const prev = managedById.get(id);
    const srcId = sourceIdOf(id);
    const lyrIds = prev ? layerIdsOf({ id, kind: prev.kind }) : [];

    if (hasLiveStyle(map)) {
      for (const lid of lyrIds) {
        try {
          if (map.getLayer(lid)) map.removeLayer(lid);
        } catch {
          // Ignore if map was already torn down
        }
        managedLayers.delete(lid);
      }
      try {
        if (map.getSource(srcId)) map.removeSource(srcId);
      } catch {
        // Ignore if map was already torn down
      }
    } else {
      for (const lid of lyrIds) managedLayers.delete(lid);
    }

    managedSources.delete(srcId);
    managedById.delete(id);
  };

  const clearManaged = () => {
    if (hasLiveStyle(map)) {
      for (const lid of Array.from(managedLayers)) {
        try {
          if (map.getLayer(lid)) map.removeLayer(lid);
        } catch {
          // Ignore map teardown errors
        }
      }
      for (const sid of Array.from(managedSources)) {
        try {
          if (map.getSource(sid)) map.removeSource(sid);
        } catch {
          // Ignore map teardown errors
        }
      }
    }
    managedLayers.clear();
    managedSources.clear();
    managedById.clear();
  };

  const addRecord = (rec: ResultRecord) => {
    if (!hasLiveStyle(map)) return;
    if (rec.kind === 'asset' || !rec.visible) return;

    const encodedId = encodeURIComponent(rec.id);
    const srcId = sourceIdOf(rec.id);
    const origin = safeOrigin();
    const boundsKey = isValidBounds(rec.bounds) ? rec.bounds.join(',') : '';
    const signature = `${rec.kind}|${rec.created ?? ''}|${boundsKey}`;

    const existing = managedById.get(rec.id);
    if (existing && existing.signature === signature && map.getSource(srcId)) {
      return;
    }
    if (existing) {
      removeOne(rec.id);
    }

    if (rec.kind === 'raster') {
      const tileUrl = `${origin}/studio/layers/${encodedId}/{z}/{x}/{y}.png`;
      const sourceSpec: maplibregl.RasterSourceSpecification = {
        type: 'raster',
        tiles: [tileUrl],
        tileSize: 256,
        ...(isValidBounds(rec.bounds) ? { bounds: rec.bounds } : {}),
      };
      const lyrId = `${PREFIX}lyr-${rec.id}`;
      try {
        map.addSource(srcId, sourceSpec);
        managedSources.add(srcId);
        map.addLayer({
          id: lyrId,
          type: 'raster',
          source: srcId,
          paint: {
            'raster-opacity': 0.85,
          },
        });
        managedLayers.add(lyrId);
        managedById.set(rec.id, { kind: 'raster', signature });
      } catch {
        removeOne(rec.id);
      }
      return;
    }

    if (rec.kind === 'vector') {
      const dataUrl = `${origin}/studio/layers/${encodedId}/layer.geojson`;
      const fillId = `${PREFIX}fill-${rec.id}`;
      const lineId = `${PREFIX}line-${rec.id}`;
      const ptId = `${PREFIX}pt-${rec.id}`;
      try {
        map.addSource(srcId, {
          type: 'geojson',
          data: dataUrl,
        });
        managedSources.add(srcId);

        map.addLayer({
          id: fillId,
          type: 'fill',
          source: srcId,
          filter: ['in', ['geometry-type'], ['literal', ['Polygon', 'MultiPolygon']]],
          paint: {
            'fill-color': '#0f766e',
            'fill-opacity': 0.28,
          },
        });
        managedLayers.add(fillId);

        map.addLayer({
          id: lineId,
          type: 'line',
          source: srcId,
          filter: [
            'in',
            ['geometry-type'],
            ['literal', ['Polygon', 'MultiPolygon', 'LineString', 'MultiLineString']],
          ],
          paint: {
            'line-color': '#0f4c45',
            'line-width': 2,
          },
        });
        managedLayers.add(lineId);

        map.addLayer({
          id: ptId,
          type: 'circle',
          source: srcId,
          filter: ['in', ['geometry-type'], ['literal', ['Point', 'MultiPoint']]],
          paint: {
            'circle-color': '#d97706',
            'circle-radius': 5,
            'circle-stroke-color': '#ffffff',
            'circle-stroke-width': 1.5,
          },
        });
        managedLayers.add(ptId);

        managedById.set(rec.id, { kind: 'vector', signature });
      } catch {
        removeOne(rec.id);
      }
    }
  };

  const applyItems = (items: ResultRecord[]) => {
    if (disposed || !hasLiveStyle(map)) return;
    const nextVisible = items.filter((r) => r.visible && (r.kind === 'raster' || r.kind === 'vector'));
    const nextIds = new Set(nextVisible.map((r) => r.id));

    for (const prevId of Array.from(managedById.keys())) {
      if (!nextIds.has(prevId)) {
        removeOne(prevId);
      }
    }
    for (const rec of nextVisible) {
      addRecord(rec);
    }
    // The server returns newest first. Keep vector outlines above image tiles.
    for (const kind of ['raster','vector']) {
      for (const rec of [...nextVisible].reverse()) {
        if(rec.kind!==kind)continue;
        for(const layer of layerIdsOf(rec))if(map.getLayer(layer))map.moveLayer(layer);
      }
    }
  };

  const refresh = async () => {
    if (disposed || !styleReady) return;
    if (activeController) {
      activeController.abort();
      activeController = null;
    }
    const seq = ++refreshSeq;
    const controller = new AbortController();
    activeController = controller;

    try {
      const resp = await fetch('/studio/results', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Studio': '1',
        },
        body: JSON.stringify({ action: 'list' }),
        credentials: 'same-origin',
        signal: controller.signal,
      });
      if (disposed || seq !== refreshSeq) return;
      if (!resp.ok) return;
      const data = (await resp.json()) as { items?: unknown };
      if (disposed || seq !== refreshSeq) return;
      if (!Array.isArray(data?.items)) return;
      const valid = data.items.filter(isValidRecord);
      applyItems(valid);
    } catch {
      // Ignore abort errors and transient offline failures without disturbing base map
    } finally {
      if (activeController === controller) {
        activeController = null;
      }
    }
  };

  const onResultsChanged = () => {
    void refresh();
  };

  const onStyleLoad = () => {
    if (disposed) return;
    // MapLibre drops custom sources/layers when style reloads; reset tracking and re-apply
    managedLayers.clear();
    managedSources.clear();
    managedById.clear();
    styleReady = true;
    void refresh();
  };

  const onResultFocus = (e: Event) => {
    if (disposed) return;
    const detail = (e as CustomEvent<ResultRecord> | undefined)?.detail;
    if (detail && isValidBounds(detail.bounds) && hasLiveStyle(map)) {
      const [w, s, east, n] = detail.bounds;
      try {
        map.fitBounds(
          [
            [w, s],
            [east, n],
          ],
          { padding: 48, duration: 500, maxZoom: 18 },
        );
      } catch {
        // Ignore fitBounds errors during style transitions
      }
    }
    void refresh();
  };

  map.on('style.load', onStyleLoad);
  if (typeof window !== 'undefined') {
    window.addEventListener(RESULTS_CHANGED_EVENT, onResultsChanged);
    window.addEventListener(RESULT_FOCUS_EVENT, onResultFocus);
  }

  if (styleReady) {
    void refresh();
  }

  return () => {
    disposed = true;
    refreshSeq += 1;
    if (activeController) {
      activeController.abort();
      activeController = null;
    }
    if (typeof window !== 'undefined') {
      window.removeEventListener(RESULTS_CHANGED_EVENT, onResultsChanged);
      window.removeEventListener(RESULT_FOCUS_EVENT, onResultFocus);
    }
    try {
      map.off('style.load', onStyleLoad);
    } catch {
      // Ignore if map was already destroyed
    }
    clearManaged();
  };
}
