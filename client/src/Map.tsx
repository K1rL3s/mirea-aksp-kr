import { validateStyleMin } from '@maplibre/maplibre-gl-style-spec'
import {
  AttributionControl,
  GPUInitializationError,
  Map,
  setWorkerUrl,
  type GeoJSONSource,
  type MapSourceDataEvent,
  type StyleSpecification,
} from 'maplibre-gl'
import workerUrl from 'maplibre-gl/dist/maplibre-gl-worker.mjs?worker&url'
import { useEffect, useEffectEvent, useRef, useState, type RefObject } from 'react'
import type { Car, Point, Zone } from './api'
import {
  basemaps,
  greyPaint,
  loadMapSettings,
  resolveBasemap,
  type MapSettings,
} from './map-settings'
import 'maplibre-gl/dist/maplibre-gl.css'

setWorkerUrl(workerUrl)

const settingsKey = 'carsharing.map.settings'
const choices = [
  { id: 'auto', label: 'Как тема', swatch: ['#f4f3ef', '#16191d'] },
  ...basemaps,
] as const
const blank: StyleSpecification = {
  version: 8,
  sources: {},
  layers: [
    { id: 'neutral-background', type: 'background', paint: { 'background-color': '#e7ecef' } },
  ],
}
const overlays: StyleSpecification['layers'] = [
  {
    id: 'finish-area',
    type: 'fill',
    source: 'rental-zones',
    paint: { 'fill-color': '#247988', 'fill-opacity': 0.16 },
  },
  {
    id: 'finish-boundary',
    type: 'line',
    source: 'rental-zones',
    paint: { 'line-color': '#217284', 'line-width': 2, 'line-dasharray': [3, 2] },
  },
  {
    id: 'vehicle-pins',
    type: 'circle',
    source: 'rental-cars',
    layout: { 'circle-sort-key': ['case', ['get', 'selected'], 1, 0] },
    paint: {
      'circle-radius': ['case', ['get', 'selected'], 15, 12],
      'circle-color': ['case', ['get', 'selected'], '#b93720', '#25394f'],
      'circle-stroke-color': '#ffffff',
      'circle-stroke-width': 3,
    },
  },
]

interface Props {
  cars: Car[]
  zones: Zone[]
  around: Point
  selected: string | undefined
  select?: (id: string) => void
  search: ((origin: Point) => void) | undefined
  busy?: boolean
  rentalPanel: RefObject<HTMLElement | null>
}

export default function RentalMap({
  cars,
  zones,
  around,
  selected,
  select,
  search,
  busy,
  rentalPanel,
}: Props) {
  const container = useRef<HTMLDivElement>(null)
  const instance = useRef<Map | null>(null)
  const initialCenter = useRef(around)
  const [unavailable, setUnavailable] = useState(false)
  const [missingBase, setMissingBase] = useState(false)
  const [retry, setRetry] = useState(0)
  const [settings, setSettings] = useState<MapSettings>(() => {
    try {
      return loadMapSettings(localStorage.getItem(settingsKey))
    } catch {
      return loadMapSettings(null)
    }
  })
  const [dark, setDark] = useState(() => window.matchMedia('(prefers-color-scheme: dark)').matches)
  const basemap = resolveBasemap(settings.basemap, dark)
  const darkBasemap = basemap.id === 'dark' || basemap.id === 'grey' || basemap.id === 'fiord'
  const choose = useEffectEvent((id: string) => select?.(id))
  const restoreView = useEffectEvent(() => {
    instance.current?.getSource<GeoJSONSource>('rental-cars')?.setData(carData(cars, selected))
    instance.current?.getSource<GeoJSONSource>('rental-zones')?.setData(zoneData(zones))
    setUnavailable(false)
    updateBuildings(instance.current, basemap.vector, settings.threeD, darkBasemap)
  })

  useEffect(() => {
    const element = container.current!
    const { lat, lon } = initialCenter.current
    const zoom = element.clientWidth < 400 ? 9.75 : 10.5
    let view: Map
    try {
      view = new Map({
        container: element,
        style: withOverlays(blank),
        center: [lon, lat],
        zoom,
        minZoom: 3,
        maxZoom: 19,
        dragRotate: false,
        pitchWithRotate: false,
        touchPitch: false,
        scrollZoom: false,
        attributionControl: false,
      })
    } catch (error) {
      if (!(error instanceof GPUInitializationError)) throw error
      element.replaceChildren()
      const frame = requestAnimationFrame(() => setUnavailable(true))
      return () => cancelAnimationFrame(frame)
    }

    view.addControl(new AttributionControl({ compact: true }), 'bottom-left')
    instance.current = view
    const updatePadding = () => {
      const bounds = rentalPanel.current?.getBoundingClientRect()
      const height = element.clientHeight
      const bottomSheet = bounds && bounds.width > element.clientWidth * 0.7
      const sheetHeight = bottomSheet ? element.getBoundingClientRect().bottom - bounds.top : 0
      element.style.setProperty('--sheet-height', `${sheetHeight}px`)
      view.setPadding({
        top: bottomSheet ? Math.min(112, height * 0.22) : 0,
        bottom: Math.min(height * 0.6, sheetHeight),
        left: 0,
        right: 0,
      })
    }
    const panelObserver = new ResizeObserver(updatePadding)
    if (rentalPanel.current) panelObserver.observe(rentalPanel.current)
    view.on('resize', updatePadding)
    updatePadding()
    view
      .getCanvas()
      .setAttribute('aria-label', 'Карта. Для перемещения используйте клавиши со стрелками.')
    view.on('style.load', restoreView)
    view.on('webglcontextlost', () => setUnavailable(true))
    view.on('error', (event) => {
      if (event.error instanceof GPUInitializationError) setUnavailable(true)
      else if (!('sourceId' in event)) console.error(event.error)
    })
    view.on('click', 'vehicle-pins', (event) => {
      const id = event.features?.[0]?.properties.id
      if (typeof id === 'string') choose(id)
    })
    view.on('mouseenter', 'vehicle-pins', () => {
      view.getCanvas().style.cursor = 'pointer'
    })
    view.on('mouseleave', 'vehicle-pins', () => {
      view.getCanvas().style.cursor = ''
    })

    return () => {
      panelObserver.disconnect()
      view.remove()
      instance.current = null
    }
  }, [rentalPanel])

  useEffect(() => {
    const theme = window.matchMedia('(prefers-color-scheme: dark)')
    const changed = (event: MediaQueryListEvent) => setDark(event.matches)
    theme.addEventListener('change', changed)
    return () => theme.removeEventListener('change', changed)
  }, [])

  useEffect(() => {
    try {
      localStorage.setItem(settingsKey, JSON.stringify(settings))
    } catch {
      return
    }
  }, [settings])

  useEffect(() => {
    const view = instance.current
    if (!view) return
    const abort = new AbortController()
    const fallback = () => {
      view.setStyle(withOverlays(blank), { diff: false, validate: false })
      setMissingBase(true)
    }
    let applied = false
    const deadline = window.setTimeout(() => {
      if (applied) setMissingBase(true)
      else fallback()
    }, 5000)
    const loaded = (event: MapSourceDataEvent) => {
      if (
        applied &&
        event.coord &&
        event.tile &&
        (event.source.type === 'vector' || event.source.type === 'raster')
      ) {
        window.clearTimeout(deadline)
        setMissingBase(false)
      }
    }
    view.on('sourcedata', loaded)
    const style = basemap.vector
      ? fetch(`https://tiles.openfreemap.org/styles/${basemap.style}`, {
          signal: abort.signal,
        }).then((response) => {
          if (!response.ok) throw new Error(response.statusText)
          return response.json() as Promise<StyleSpecification>
        })
      : Promise.resolve(rasterStyle())
    void style
      .then((base) => {
        if (abort.signal.aborted) return
        const next = withOverlays(basemap.id === 'grey' ? recolor(base) : base, darkBasemap)
        if (validateStyleMin(next).some(({ severity }) => severity !== 'warning'))
          throw new Error('Invalid basemap style')
        view.setStyle(next, { diff: false, validate: false })
        applied = true
      })
      .catch(() => {
        if (!abort.signal.aborted) {
          window.clearTimeout(deadline)
          fallback()
        }
      })
    return () => {
      window.clearTimeout(deadline)
      abort.abort()
      view.off('sourcedata', loaded)
    }
  }, [basemap, darkBasemap, retry])

  useEffect(() => {
    updateBuildings(instance.current, basemap.vector, settings.threeD, darkBasemap)
  }, [basemap.vector, settings.threeD, darkBasemap])

  useEffect(() => {
    instance.current?.getSource<GeoJSONSource>('rental-cars')?.setData(carData(cars, selected))
  }, [cars, selected])

  useEffect(() => {
    instance.current?.getSource<GeoJSONSource>('rental-zones')?.setData(zoneData(zones))
  }, [zones])

  return (
    <section className="map-panel" aria-label="Карта автомобилей и зон завершения">
      <div className="map-frame">
        <div className="map" ref={container} hidden={unavailable} />
        {unavailable ? (
          <div className="map-fallback" role="status">
            <strong>Карта недоступна в этом браузере</strong>
            <p>
              {search
                ? 'Выберите машину в списке.'
                : 'Управление арендой доступно в панели поездки.'}
            </p>
          </div>
        ) : (
          <>
            {search && (
              <button
                className="map-search secondary"
                type="button"
                disabled={busy}
                onClick={() => {
                  const point = instance.current?.getCenter().wrap()
                  if (point) search({ lat: point.lat, lon: point.lng })
                }}
              >
                Искать в этой области
              </button>
            )}
            <div className="map-tools">
              <button
                type="button"
                className="map-layers"
                popoverTarget="map-settings"
                aria-label="Слои"
                title="Слои"
              >
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <path d="m2 7 10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5" />
                </svg>
              </button>
              <div id="map-settings" className="map-settings-menu" popover="auto">
                <div className="map-settings-heading">
                  <strong>Подложка</strong>
                  <button
                    type="button"
                    popoverTarget="map-settings"
                    popoverTargetAction="hide"
                    aria-label="Закрыть"
                  >
                    <svg viewBox="0 0 24 24" aria-hidden="true">
                      <path d="m6 6 12 12M6 18 18 6" />
                    </svg>
                  </button>
                </div>
                <div className="basemaps" role="group" aria-label="Подложка">
                  {choices.map(({ id, label, swatch }) => (
                    <button
                      key={id}
                      title={label}
                      type="button"
                      aria-pressed={settings.basemap === id}
                      onClick={() => setSettings({ ...settings, basemap: id })}
                    >
                      <span
                        style={{
                          background: `linear-gradient(135deg, ${swatch[0]} 50%, ${swatch[1]} 50%)`,
                        }}
                      />
                      {id === 'osm' ? 'OSM' : label}
                    </button>
                  ))}
                </div>
                <label className="map-settings-check">
                  <input
                    type="checkbox"
                    checked={settings.threeD && basemap.vector}
                    disabled={!basemap.vector}
                    onChange={(event) => setSettings({ ...settings, threeD: event.target.checked })}
                  />
                  Объёмные здания
                </label>
                {!basemap.vector && <p>Только на векторных подложках</p>}
              </div>
              <div className="map-zoom" role="group" aria-label="Масштаб карты">
                <button
                  type="button"
                  aria-label="Приблизить"
                  onClick={() => instance.current?.zoomIn({ duration: 0 })}
                >
                  <svg viewBox="0 0 24 24" aria-hidden="true">
                    <path d="M5 12h14M12 5v14" />
                  </svg>
                </button>
                <button
                  type="button"
                  aria-label="Отдалить"
                  onClick={() => instance.current?.zoomOut({ duration: 0 })}
                >
                  <svg viewBox="0 0 24 24" aria-hidden="true">
                    <path d="M5 12h14" />
                  </svg>
                </button>
              </div>
            </div>
          </>
        )}
      </div>
      {!unavailable && missingBase && (
        <div className="map-message">
          <span role="status">Подложка карты недоступна</span>
          <button type="button" onClick={() => setRetry((value) => value + 1)}>
            Повторить
          </button>
        </div>
      )}
    </section>
  )
}

function withOverlays(style: StyleSpecification, dark = false): StyleSpecification {
  return {
    ...style,
    sources: {
      ...style.sources,
      'rental-cars': { type: 'geojson', data: carData([]) },
      'rental-zones': { type: 'geojson', data: zoneData([]) },
    },
    layers: [
      ...style.layers,
      ...overlays.map((layer) =>
        dark && layer.type === 'line'
          ? { ...layer, paint: { ...layer.paint, 'line-color': '#94d7df' } }
          : layer,
      ),
    ],
  }
}

function carData(cars: Car[], selected?: string) {
  return {
    type: 'FeatureCollection' as const,
    features: cars.map((car) => ({
      type: 'Feature' as const,
      properties: { id: car.car_id, selected: car.car_id === selected },
      geometry: { type: 'Point' as const, coordinates: [car.position.lon, car.position.lat] },
    })),
  }
}

function zoneData(zones: Zone[]) {
  return {
    type: 'FeatureCollection' as const,
    features: zones.map((zone) => {
      const coordinates = zone.polygon.map(({ lon, lat }) => [lon, lat])
      const [first] = coordinates
      const last = coordinates.at(-1)
      if (first && last && (last[0] !== first[0] || last[1] !== first[1])) coordinates.push(first)
      return {
        type: 'Feature' as const,
        properties: {},
        geometry: { type: 'Polygon' as const, coordinates: [coordinates] },
      }
    }),
  }
}

function rasterStyle(): StyleSpecification {
  return {
    version: 8,
    sources: {
      base: {
        type: 'raster',
        tiles: ['https://tile.openstreetmap.org/{z}/{x}/{y}.png'],
        tileSize: 256,
        maxzoom: 19,
        attribution: '<a href="https://www.openstreetmap.org/copyright">© OpenStreetMap</a>',
      },
    },
    layers: [{ id: 'base', type: 'raster', source: 'base' }],
  }
}

function recolor(style: StyleSpecification): StyleSpecification {
  return {
    ...style,
    layers: style.layers.map((layer) => {
      const override = greyPaint[layer.id]
      if (!override || !('paint' in layer)) return layer
      const paint: Record<string, unknown> = { ...layer.paint, ...override }
      delete paint['fill-pattern']
      return { ...layer, paint } as typeof layer
    }),
  }
}

function updateBuildings(view: Map | null, vector: boolean, enabled: boolean, dark: boolean) {
  const layers = view?.getStyle()?.layers
  if (!view || !layers) return
  if (
    vector &&
    view.getSource('openmaptiles') &&
    !layers.some((layer) => layer.type === 'fill-extrusion')
  ) {
    view.addLayer(
      {
        id: 'buildings-3d',
        type: 'fill-extrusion',
        source: 'openmaptiles',
        'source-layer': 'building',
        paint: {
          'fill-extrusion-color': dark ? '#2a3038' : '#d3d8de',
          'fill-extrusion-height': ['coalesce', ['get', 'render_height'], 10],
          'fill-extrusion-base': ['coalesce', ['get', 'render_min_height'], 0],
          'fill-extrusion-opacity': 0.7,
        },
      },
      layers.find((layer) => layer.type === 'symbol')?.id,
    )
  }
  for (const layer of view.getStyle().layers) {
    if (layer.type === 'fill-extrusion')
      view.setLayoutProperty(layer.id, 'visibility', vector && enabled ? 'visible' : 'none')
  }
  view.easeTo({
    pitch: vector && enabled && Boolean(view.getSource('openmaptiles')) ? 55 : 0,
    duration: 0,
  })
}
