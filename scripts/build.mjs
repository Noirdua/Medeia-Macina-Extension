// Zips extension/ into dist/medeia-macina-extension.zip (for sharing; Edge "Load unpacked" uses extension/ directly).
import { execFileSync } from 'node:child_process'
import { mkdirSync } from 'node:fs'
mkdirSync('dist', { recursive: true })
execFileSync('python3', ['-c', "import shutil; shutil.make_archive('dist/medeia-macina-extension', 'zip', 'extension')"], { stdio: 'inherit' })
console.log('dist/medeia-macina-extension.zip')
