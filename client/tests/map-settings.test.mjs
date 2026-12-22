import assert from 'node:assert/strict'
import { test } from 'node:test'
import { loadMapSettings, resolveBasemap } from '../src/map-settings.ts'

test('invalid saved settings fall back to automatic map without 3D', () => {
  assert.deepEqual(loadMapSettings('{broken'), { basemap: 'auto', threeD: false })
  assert.deepEqual(loadMapSettings('{"basemap":"unknown","threeD":"yes"}'), {
    basemap: 'auto',
    threeD: false,
  })
})

test('valid map choice and volume setting survive reload', () => {
  assert.deepEqual(loadMapSettings('{"basemap":"fiord","threeD":true}'), {
    basemap: 'fiord',
    threeD: true,
  })
})

test('automatic map follows system theme and raster maps do not support volume', () => {
  assert.equal(resolveBasemap('auto', false).id, 'light')
  assert.equal(resolveBasemap('auto', true).id, 'grey')
  assert.equal(resolveBasemap('osm', false).vector, false)
})
