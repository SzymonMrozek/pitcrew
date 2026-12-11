import test from 'node:test';
import assert from 'node:assert/strict';
import {extensionCounts, extensionLabel, fileExtension, isAssetFile} from '../files.mjs';

test('file extensions are lowercase and ignore dotfiles and directories', () => {
  assert.equal(fileExtension('Sources/Home.Swift'), 'swift');
  assert.equal(fileExtension('Sources.v2/Makefile'), '');
  assert.equal(fileExtension('.gitignore'), '');
  assert.equal(fileExtension('Tests/__Snapshots__/home.dark.png'), 'png');
  assert.equal(extensionLabel('swift'), '.swift');
  assert.equal(extensionLabel(''), 'No extension');
});

test('assets cover catalogs, static media and other binaries but not code or submodules', () => {
  const asset = (path, extra = {}) => isAssetFile({path, kind: 'code', ...extra});
  assert.ok(asset('Resources/Assets.xcassets/Brand.colorset/Contents.json'));
  assert.ok(asset('Resources/Assets.xcassets/Contents.json'));
  assert.ok(asset('Resources/Logo.pdf'));
  assert.ok(asset('Resources/Inter.ttf'));
  assert.ok(asset('Resources/intro.MOV'));
  assert.ok(asset('Resources/hero.png', {kind: 'image'}));
  assert.ok(asset('Resources/Data.bin', {binary: true}));
  assert.ok(!asset('Sources/Home.swift'));
  assert.ok(!asset('Fixtures/portfolio.json'));
  assert.ok(!asset('Resources/en.lproj/Localizable.strings', {kind: 'localization'}));
  assert.ok(!asset('Tools/pitcrew', {binary: true, submodule: true}));
});

test('extension counts list the most common types first', () => {
  const files = ['a.swift', 'b.swift', 'c.json', 'Makefile', 'd.JSON', 'e.md'].map(path => ({path}));
  assert.deepEqual(extensionCounts(files), [{extension: 'json', count: 2}, {extension: 'swift', count: 2}, {extension: '', count: 1}, {extension: 'md', count: 1}]);
});
