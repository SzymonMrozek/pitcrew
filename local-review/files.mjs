const ASSET_KINDS = new Set(['image', 'asset-metadata']);
const ASSET_EXTENSIONS = new Set([
  'png', 'jpg', 'jpeg', 'gif', 'webp', 'heic', 'heif', 'tif', 'tiff', 'bmp', 'ico', 'icns', 'svg', 'pdf',
  'ttf', 'otf', 'woff', 'woff2', 'mp3', 'm4a', 'aac', 'wav', 'caf', 'aif', 'aiff', 'mp4', 'mov', 'm4v',
  'lottie', 'riv', 'car', 'zip',
]);
const CATALOG = /(^|\/)[^/]+\.xcassets\//i;

export function fileExtension(path) {
  const name = path.split('/').pop(), dot = name.lastIndexOf('.');
  return dot > 0 ? name.slice(dot + 1).toLowerCase() : '';
}

export function extensionLabel(extension) {return extension ? '.' + extension : 'No extension';}

export function isAssetFile(file) {
  return ASSET_KINDS.has(file.kind) || CATALOG.test(file.path) || ASSET_EXTENSIONS.has(fileExtension(file.path)) || Boolean(file.binary && !file.submodule);
}

export function extensionCounts(files) {
  const counts = new Map();
  for (const file of files) {
    const extension = fileExtension(file.path);
    counts.set(extension, (counts.get(extension) || 0) + 1);
  }
  return [...counts].map(([extension, count]) => ({extension, count}))
    .sort((a, b) => b.count - a.count || a.extension.localeCompare(b.extension));
}
