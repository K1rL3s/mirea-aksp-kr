export const basemaps = [
  {
    id: 'light',
    label: 'Светлая',
    vector: true,
    style: 'positron',
    swatch: ['#f4f3ef', '#cfd6dd'],
  },
  { id: 'bright', label: 'Яркая', vector: true, style: 'bright', swatch: ['#f8f4e8', '#8fc1e8'] },
  {
    id: 'liberty',
    label: 'Объёмная',
    vector: true,
    style: 'liberty',
    swatch: ['#efe9e1', '#e0cfb8'],
  },
  { id: 'grey', label: 'Тёмно-серая', vector: true, style: 'dark', swatch: ['#16191d', '#2f353e'] },
  { id: 'dark', label: 'Чёрная', vector: true, style: 'dark', swatch: ['#1c1f24', '#3a3f47'] },
  {
    id: 'fiord',
    label: 'Ночная синяя',
    vector: true,
    style: 'fiord',
    swatch: ['#2b3a4f', '#4d6a8a'],
  },
  {
    id: 'osm',
    label: 'OSM классическая',
    vector: false,
    style: '',
    swatch: ['#f2efe9', '#aad3df'],
  },
] as const

export type BasemapId = (typeof basemaps)[number]['id']
export type MapSettings = { basemap: BasemapId | 'auto'; threeD: boolean }

export function loadMapSettings(raw: string | null): MapSettings {
  try {
    const value: unknown = JSON.parse(raw ?? '')
    if (typeof value !== 'object' || value === null) throw new Error()
    const { basemap, threeD } = value as Record<string, unknown>
    return {
      basemap:
        basemap === 'auto' || basemaps.some((item) => item.id === basemap)
          ? (basemap as MapSettings['basemap'])
          : 'auto',
      threeD: typeof threeD === 'boolean' ? threeD : false,
    }
  } catch {
    return { basemap: 'auto', threeD: false }
  }
}

export function resolveBasemap(choice: MapSettings['basemap'], dark: boolean) {
  const id = choice === 'auto' ? (dark ? 'grey' : 'light') : choice
  return basemaps.find((item) => item.id === id) ?? basemaps[0]
}

export const greyPaint: Record<string, object> = {
  background: { 'background-color': '#16191d' },
  water: { 'fill-color': '#14263a' },
  waterway: { 'line-color': '#14263a' },
  landcover_ice_shelf: { 'fill-color': '#16191d' },
  landcover_glacier: { 'fill-color': '#16191d' },
  landuse_residential: { 'fill-color': '#181b20' },
  landcover_wood: { 'fill-color': '#19241d' },
  landuse_park: { 'fill-color': '#19241d' },
  building: { 'fill-color': '#1b1f24', 'fill-outline-color': '#20252b' },
  road_area_pier: { 'fill-color': '#16191d' },
  road_pier: { 'line-color': '#16191d' },
  'aeroway-area': { 'fill-color': '#1b1f24' },
  'aeroway-runway-casing': { 'line-color': '#16191d' },
  'aeroway-runway': { 'line-color': '#21262c' },
  'aeroway-taxiway': { 'line-color': '#1e2228' },
  highway_path: { 'line-color': '#1e2228' },
  highway_minor: { 'line-color': '#21262c' },
  highway_major_casing: { 'line-color': '#16191d' },
  highway_major_inner: { 'line-color': '#2a3038' },
  highway_major_subtle: { 'line-color': '#21262c' },
  highway_motorway_casing: { 'line-color': '#16191d' },
  highway_motorway_inner: { 'line-color': '#2f353e' },
  highway_motorway_subtle: { 'line-color': '#21262c' },
  railway_transit: { 'line-color': '#20252b' },
  railway_minor: { 'line-color': '#20252b' },
  railway: { 'line-color': '#20252b' },
  railway_transit_dashline: { 'line-color': '#16191d' },
  railway_minor_dashline: { 'line-color': '#16191d' },
  railway_dashline: { 'line-color': '#16191d' },
  boundary_state: { 'line-color': '#2a3037' },
  'boundary_country_z0-4': { 'line-color': '#2a3037' },
  'boundary_country_z5-': { 'line-color': '#2a3037' },
  water_name: { 'text-color': '#3d5570', 'text-halo-color': '#14263a' },
  highway_name_other: { 'text-color': '#5a636d', 'text-halo-color': '#16191d' },
  highway_name_motorway: { 'text-color': '#5a636d' },
  place_other: { 'text-color': '#66707b', 'text-halo-color': '#16191d' },
  place_suburb: { 'text-color': '#66707b', 'text-halo-color': '#16191d' },
  place_village: { 'text-color': '#66707b', 'text-halo-color': '#16191d' },
  place_town: { 'text-color': '#66707b', 'text-halo-color': '#16191d' },
  place_city: { 'text-color': '#78828d', 'text-halo-color': '#16191d' },
  place_city_large: { 'text-color': '#78828d', 'text-halo-color': '#16191d' },
  place_state: { 'text-color': '#66707b', 'text-halo-color': '#16191d' },
  place_country_other: {
    'text-color': '#66707b',
    'text-halo-color': '#16191d',
  },
  place_country_minor: {
    'text-color': '#66707b',
    'text-halo-color': '#16191d',
  },
  place_country_major: {
    'text-color': '#78828d',
    'text-halo-color': '#16191d',
  },
}
