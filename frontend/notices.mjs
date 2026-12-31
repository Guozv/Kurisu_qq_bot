// Package the notices from the locked, local runtime dependencies alongside the assets.
import { createHash } from 'node:crypto'
import { readFile, readdir, writeFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
import { join } from 'node:path'

const base = fileURLToPath(new URL('.', import.meta.url))
const { packages } = JSON.parse(await readFile(join(base, 'package-lock.json'), 'utf8'))
const notices = []
for (const path of Object.keys(packages).sort()) {
  if (!path || packages[path].dev) continue
  const folder = join(base, path)
  const files = (await readdir(folder))
    .filter((name) => /^(licen[cs]e|notice)(\.(md|txt))?$/i.test(name))
    .sort()
  if (!files.length) throw new Error('No license found for ' + path)
  notices.push(path.split('node_modules/').pop() + ' ' + packages[path].version)
  for (const file of files) notices.push((await readFile(join(folder, file), 'utf8')).trim())
}
const dist = join(base, '../services/admin_web/console_dist')
await writeFile(join(dist, 'assets/THIRD_PARTY.txt'), notices.join('\n\n') + '\n')

// Include lazy chunks and notices, not just the files referenced in index.html.
const files = [
  'index.html',
  'kurisu.svg',
  ...(await readdir(join(dist, 'assets'))).map((name) => 'assets/' + name),
]
const hashes = {}
for (const file of files.sort()) {
  hashes[file] = createHash('sha256')
    .update(await readFile(join(dist, file)))
    .digest('hex')
}
await writeFile(join(dist, 'checksums.json'), JSON.stringify(hashes, null, 2) + '\n')
