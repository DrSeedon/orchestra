# Chart and math assets

The browser uses local files only. The table links to the npm archives used to
produce them. Verify each archive against the registry's `dist.integrity`
(SHA-512, base64) before reading any members. No package installation is needed.

| Package | Archive integrity |
| --- | --- |
| [Apache ECharts 6.1.0](https://registry.npmjs.org/echarts/-/echarts-6.1.0.tgz) | `sha512-q0yaFPggC9FUdsWH4blavRWFmxdrIodbkoKNAjJudAI6CA9gNPxHtV2RcZNEepZVlk4yvBYkOkbk6HIVpIyHZA==` |
| [ZRender 6.1.0](https://registry.npmjs.org/zrender/-/zrender-6.1.0.tgz) | `sha512-oEGMDB6pOP2S6OwRR4PdVv610zrjnA3Bh+JnSG12fYJlBKjtNAoEb5fSUoCOOINlH96I2fU38/A2UpRKs67xYQ==` |
| [KaTeX 0.19.1](https://registry.npmjs.org/katex/-/katex-0.19.1.tgz) | `sha512-jG8uKntjSEcm2EpQOh0XturpPuuC9r3Sq5HLHdsFdWZT27E672SF19QEi+of0/YeOy15lDgRhKvr5614uRrEfA==` |

For updates, copy the following files from each archive's `package/` directory.
Keep license files under `licenses/<package>/` with their original relative paths.

- ECharts supplies `dist/echarts.min.js` (UMD), `LICENSE`, `NOTICE` and
  `licenses/LICENSE-d3`. Preserve the notices embedded in the bundle.
- ZRender is bundled with ECharts. Copy only `LICENSE` from the exact version
  listed in the ECharts dependencies.
- KaTeX supplies `dist/katex.min.js`, `dist/katex.min.css`, all
  `dist/fonts/*.woff2` and `LICENSE`. The only edit is to remove the comma
  and URL/format pair for each WOFF and TTF fallback from the minified CSS.
  Keep the original WOFF2 URLs and verify every font is referenced.

Drop the `dist/` prefix when copying to the vendor directory. From that directory,
run `sha256sum -c licenses/SHA256SUMS` to check the served files and notices.
Refresh the archive pins and file checksums together on each update.
