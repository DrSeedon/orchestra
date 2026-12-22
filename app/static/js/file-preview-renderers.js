/* Universal File Preview Modal Renderers (V-1434)
 *
 * Lazily loaded on first openFilePreview() call — zero bytes on initial page load,
 * zero external CDNs, zero backend restarts.
 * Exposes window.FilePreviewRenderers.
 */
(function () {
    'use strict';

    const MAX_ARCHIVE_BYTES = 64 * 1024 * 1024;
    const MAX_ENTRY_EXTRACT_BYTES = 16 * 1024 * 1024;
    const MAX_INLINE_TEXT_BYTES = 2 * 1024 * 1024;
    const MAX_ZIP_ENTRIES = 20000;
    const TABLE_BATCH_SIZE = 500;
    const JSONL_BATCH_SIZE = 200;

    const EXT_GROUPS = {
        xlsx: new Set(['xlsx', 'xlsm']),
        docx: new Set(['docx']),
        pptx: new Set(['pptx']),
        archive: new Set(['zip', 'aab', 'apk', 'whl', 'jar', 'epub']),
        pdf: new Set(['pdf']),
        video: new Set(['mp4', 'webm', 'mov', 'm4v']),
        audio: new Set(['ogg', 'oga', 'mp3', 'wav', 'm4a', 'opus', 'flac']),
        image: new Set(['png', 'jpg', 'jpeg', 'webp', 'gif', 'bmp', 'ico']),
        svg: new Set(['svg']),
        html: new Set(['html', 'htm']),
        csv: new Set(['csv', 'tsv']),
        ipynb: new Set(['ipynb']),
        jsonl: new Set(['jsonl', 'ndjson']),
    };

    const WIDE_EXTS = new Set([
        'xlsx', 'xlsm', 'csv', 'tsv', 'pptx', 'docx', 'pdf',
        'html', 'htm', 'ipynb', 'zip', 'aab', 'apk', 'whl', 'jar', 'epub',
    ]);

    const ARCHIVE_TEXT_EXTS = new Set([
        'txt', 'md', 'markdown', 'json', 'jsonl', 'ndjson', 'xml', 'rels',
        'html', 'htm', 'css', 'scss', 'less', 'js', 'mjs', 'cjs', 'ts', 'tsx', 'jsx',
        'py', 'sh', 'bash', 'zsh', 'yaml', 'yml', 'toml', 'ini', 'cfg', 'conf',
        'csv', 'tsv', 'sql', 'log', 'env', 'properties', 'gradle', 'kt', 'java',
        'go', 'rs', 'c', 'h', 'cpp', 'hpp', 'rb', 'php', 'swift', 'svg', 'mf',
        'gitignore', 'dockerfile', 'makefile', 'cmake', 'proto', 'graphql', 'diff', 'patch',
    ]);

    const ARCHIVE_IMAGE_EXTS = new Set([
        'png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'ico', 'svg',
    ]);

    const MIME_BY_EXT = {
        png: 'image/png',
        jpg: 'image/jpeg',
        jpeg: 'image/jpeg',
        gif: 'image/gif',
        webp: 'image/webp',
        bmp: 'image/bmp',
        ico: 'image/x-icon',
        svg: 'image/svg+xml',
        tif: 'image/tiff',
        tiff: 'image/tiff',
    };

    const LANG_BY_EXT = {
        py: 'python', js: 'javascript', mjs: 'javascript', cjs: 'javascript',
        ts: 'typescript', jsx: 'javascript', tsx: 'typescript',
        html: 'xml', htm: 'xml', xml: 'xml', rels: 'xml', svg: 'xml',
        css: 'css', scss: 'scss', less: 'less',
        json: 'json', jsonl: 'json', ndjson: 'json',
        yaml: 'yaml', yml: 'yaml', toml: 'ini', ini: 'ini', cfg: 'ini', conf: 'ini',
        sh: 'bash', bash: 'bash', zsh: 'bash',
        sql: 'sql', go: 'go', rs: 'rust', php: 'php', rb: 'ruby',
        java: 'java', kt: 'kotlin', swift: 'swift', c: 'c', h: 'c', cpp: 'cpp', hpp: 'cpp',
        md: 'markdown', markdown: 'markdown', diff: 'diff', patch: 'diff',
        dockerfile: 'dockerfile', makefile: 'makefile', properties: 'properties',
    };

    function _extOf(path) {
        const base = String(path || '').split('/').pop() || '';
        const dot = base.lastIndexOf('.');
        if (dot <= 0) return '';
        return base.slice(dot + 1).toLowerCase();
    }

    function _baseName(path) {
        return String(path || '').split('/').pop() || 'file';
    }

    function _formatBytes(bytes) {
        const n = Number(bytes);
        if (!Number.isFinite(n) || n < 0) return '0 B';
        if (n < 1024) return `${Math.round(n)} B`;
        if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
        if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MB`;
        return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
    }

    function _stripAnsi(s) {
        return String(s || '').replace(/\x1b\[[0-9;]*[a-zA-Z]/g, '');
    }

    function _t(ctx, key, vars) {
        let out = ctx && typeof ctx.T === 'function' ? ctx.T(key) : key;
        if (vars && typeof vars === 'object') {
            for (const [k, v] of Object.entries(vars)) {
                out = out.replaceAll(`{${k}}`, String(v));
            }
        }
        return out;
    }

    function _decodeBytes(bytes, utf8Flag) {
        if (utf8Flag) {
            return new TextDecoder('utf-8', { fatal: false }).decode(bytes);
        }
        try {
            return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
        } catch {
            try {
                return new TextDecoder('ibm866', { fatal: false }).decode(bytes);
            } catch {
                return new TextDecoder('latin1', { fatal: false }).decode(bytes);
            }
        }
    }

    function _normalizeZipPath(p) {
        return String(p || '').replace(/\\/g, '/').replace(/^\/+/, '').replace(/^\.\//, '');
    }

    function _resolveOoxmlTarget(sourcePartPath, target) {
        const raw = String(target || '').replace(/\\/g, '/');
        if (!raw) return '';
        if (raw.startsWith('/')) return raw.replace(/^\/+/, '');
        const dirParts = _normalizeZipPath(sourcePartPath).split('/');
        dirParts.pop(); // drop filename
        const segs = raw.split('/');
        for (const seg of segs) {
            if (!seg || seg === '.') continue;
            if (seg === '..') {
                if (dirParts.length) dirParts.pop();
            } else {
                dirParts.push(seg);
            }
        }
        return dirParts.join('/');
    }

    function _parseXml(text) {
        const doc = new DOMParser().parseFromString(text, 'application/xml');
        const err = doc.getElementsByTagName('parsererror')[0];
        if (err) {
            throw new Error('XML parse error');
        }
        return doc;
    }

    function _parseRels(xmlText) {
        const map = new Map();
        if (!xmlText) return map;
        let doc;
        try {
            doc = _parseXml(xmlText);
        } catch {
            return map;
        }
        const nodes = doc.getElementsByTagName('*');
        for (let i = 0; i < nodes.length; i++) {
            const el = nodes[i];
            if (el.localName !== 'Relationship') continue;
            const id = el.getAttribute('Id') || '';
            if (!id) continue;
            map.set(id, {
                target: el.getAttribute('Target') || '',
                targetMode: el.getAttribute('TargetMode') || '',
                type: el.getAttribute('Type') || '',
            });
        }
        return map;
    }

    const REL_NS = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships';

    function _getRelId(el, attrName = 'id') {
        if (!el) return '';
        const nsVal = el.getAttributeNS ? el.getAttributeNS(REL_NS, attrName) : '';
        if (nsVal) return nsVal;
        const prefixed = el.getAttribute(`r:${attrName}`);
        if (prefixed) return prefixed;
        if (el.attributes) {
            for (let i = 0; i < el.attributes.length; i++) {
                const a = el.attributes[i];
                if (a.localName === attrName && a.namespaceURI) return a.value;
            }
        }
        return '';
    }

    function _getAttrByLocalName(el, localName) {
        if (!el || !el.attributes) return '';
        for (let i = 0; i < el.attributes.length; i++) {
            const attr = el.attributes[i];
            if (attr.localName === localName || attr.name === localName) {
                return attr.value;
            }
        }
        return '';
    }

    function _directChildrenByLocalName(el, localName) {
        const out = [];
        if (!el) return out;
        for (let child = el.firstElementChild; child; child = child.nextElementSibling) {
            if (child.localName === localName) out.push(child);
        }
        return out;
    }

    function _firstChildByLocalName(el, localName) {
        if (!el) return null;
        for (let child = el.firstElementChild; child; child = child.nextElementSibling) {
            if (child.localName === localName) return child;
        }
        return null;
    }

    function _descendantsByLocalName(root, localName) {
        const out = [];
        if (!root) return out;
        const all = root.getElementsByTagName('*');
        for (let i = 0; i < all.length; i++) {
            if (all[i].localName === localName) out.push(all[i]);
        }
        return out;
    }

    // ═════════════════════════════════════════════════════════════════════════
    // 1. Zero-Dependency ZIP Reader (Central Directory + DecompressionStream)
    // ═════════════════════════════════════════════════════════════════════════

    async function _inflateRaw(compressedBytes, maxBytes) {
        if (typeof DecompressionStream === 'undefined') {
            throw new Error('Browser does not support DecompressionStream');
        }
        const ds = new DecompressionStream('deflate-raw');
        const writer = ds.writable.getWriter();
        const reader = ds.readable.getReader();

        const writePromise = (async () => {
            try {
                await writer.write(compressedBytes);
                await writer.close();
            } catch {
                // Reader abort/error will surface below.
            }
        })();

        const chunks = [];
        let total = 0;
        try {
            while (true) {
                const { done, value } = await reader.read();
                if (done) break;
                total += value.byteLength;
                if (total > maxBytes) {
                    try { await reader.cancel(); } catch {}
                    throw new Error(`Archive entry exceeds ${_formatBytes(maxBytes)} preview limit`);
                }
                chunks.push(value);
            }
        } finally {
            await writePromise;
        }

        const out = new Uint8Array(total);
        let offset = 0;
        for (const chunk of chunks) {
            out.set(chunk, offset);
            offset += chunk.byteLength;
        }
        return out;
    }

    class ZipReader {
        constructor(buffer) {
            if (buffer.byteLength > MAX_ARCHIVE_BYTES) {
                throw new Error(`Archive is too large (${_formatBytes(buffer.byteLength)} > ${_formatBytes(MAX_ARCHIVE_BYTES)})`);
            }
            this.bytes = new Uint8Array(buffer);
            this.dv = new DataView(buffer);
            this.entries = [];
            this.byPath = new Map();
            this.byLowerPath = new Map();
            this._parseCentralDirectory();
        }

        _findEocd() {
            const len = this.bytes.byteLength;
            if (len < 22) throw new Error('Not a valid ZIP archive (file too short)');
            const minOffset = Math.max(0, len - 65557);
            for (let pos = len - 22; pos >= minOffset; pos--) {
                if (
                    this.bytes[pos] === 0x50 &&
                    this.bytes[pos + 1] === 0x4b &&
                    this.bytes[pos + 2] === 0x05 &&
                    this.bytes[pos + 3] === 0x06
                ) {
                    const commentLen = this.dv.getUint16(pos + 20, true);
                    if (pos + 22 + commentLen === len) {
                        return pos;
                    }
                }
            }
            throw new Error('Not a valid ZIP archive (EOCD signature not found)');
        }

        _parseCentralDirectory() {
            const eocdPos = this._findEocd();
            let totalEntries = this.dv.getUint16(eocdPos + 10, true);
            let cdSize = this.dv.getUint32(eocdPos + 12, true);
            let cdOffset = this.dv.getUint32(eocdPos + 16, true);

            // ZIP64 EOCD Locator sits 20 bytes before EOCD.
            if (
                (totalEntries === 0xffff || cdSize === 0xffffffff || cdOffset === 0xffffffff) &&
                eocdPos >= 20 &&
                this.dv.getUint32(eocdPos - 20, true) === 0x07064b50
            ) {
                const zip64EocdOffset = Number(this.dv.getBigUint64(eocdPos - 12, true));
                if (
                    zip64EocdOffset >= 0 &&
                    zip64EocdOffset + 56 <= this.bytes.byteLength &&
                    this.dv.getUint32(zip64EocdOffset, true) === 0x06064b50
                ) {
                    totalEntries = Number(this.dv.getBigUint64(zip64EocdOffset + 32, true));
                    cdSize = Number(this.dv.getBigUint64(zip64EocdOffset + 40, true));
                    cdOffset = Number(this.dv.getBigUint64(zip64EocdOffset + 48, true));
                }
            }

            if (cdOffset < 0 || cdSize < 0 || cdOffset + cdSize > this.bytes.byteLength) {
                throw new Error('Corrupted ZIP Central Directory bounds');
            }

            let pos = cdOffset;
            const end = cdOffset + cdSize;
            let count = 0;
            while (pos + 46 <= end && count < MAX_ZIP_ENTRIES) {
                if (this.dv.getUint32(pos, true) !== 0x02014b50) break;
                const flags = this.dv.getUint16(pos + 8, true);
                const method = this.dv.getUint16(pos + 10, true);
                let compressedSize = this.dv.getUint32(pos + 20, true);
                let uncompressedSize = this.dv.getUint32(pos + 24, true);
                const nameLen = this.dv.getUint16(pos + 28, true);
                const extraLen = this.dv.getUint16(pos + 30, true);
                const commentLen = this.dv.getUint16(pos + 32, true);
                let localHeaderOffset = this.dv.getUint32(pos + 42, true);

                const nameStart = pos + 46;
                const extraStart = nameStart + nameLen;
                const nextPos = extraStart + extraLen + commentLen;
                if (nextPos > this.bytes.byteLength) break;

                // Parse ZIP64 extra field (0x0001) when 32-bit fields saturate.
                if (
                    uncompressedSize === 0xffffffff ||
                    compressedSize === 0xffffffff ||
                    localHeaderOffset === 0xffffffff
                ) {
                    let ep = extraStart;
                    const epEnd = extraStart + extraLen;
                    while (ep + 4 <= epEnd) {
                        const hdrId = this.dv.getUint16(ep, true);
                        const dataLen = this.dv.getUint16(ep + 2, true);
                        let dp = ep + 4;
                        if (hdrId === 0x0001 && dp + dataLen <= epEnd) {
                            if (uncompressedSize === 0xffffffff && dp + 8 <= ep + 4 + dataLen) {
                                uncompressedSize = Number(this.dv.getBigUint64(dp, true));
                                dp += 8;
                            }
                            if (compressedSize === 0xffffffff && dp + 8 <= ep + 4 + dataLen) {
                                compressedSize = Number(this.dv.getBigUint64(dp, true));
                                dp += 8;
                            }
                            if (localHeaderOffset === 0xffffffff && dp + 8 <= ep + 4 + dataLen) {
                                localHeaderOffset = Number(this.dv.getBigUint64(dp, true));
                            }
                            break;
                        }
                        ep += 4 + dataLen;
                    }
                }

                const nameBytes = this.bytes.subarray(nameStart, extraStart);
                const rawName = _decodeBytes(nameBytes, Boolean(flags & 0x0800));
                const path = _normalizeZipPath(rawName);
                const isDir = path.endsWith('/') || rawName.endsWith('/');

                const entry = {
                    path,
                    isDir,
                    method,
                    flags,
                    compressedSize,
                    uncompressedSize,
                    localHeaderOffset,
                };
                this.entries.push(entry);
                if (path) {
                    this.byPath.set(path, entry);
                    this.byLowerPath.set(path.toLowerCase(), entry);
                }
                pos = nextPos;
                count += 1;
            }
            this.truncated = count >= MAX_ZIP_ENTRIES && totalEntries > count;
        }

        getEntry(path) {
            const norm = _normalizeZipPath(path);
            return this.byPath.get(norm) || this.byLowerPath.get(norm.toLowerCase()) || null;
        }

        async extractBytes(entryOrPath, maxBytes = MAX_ENTRY_EXTRACT_BYTES) {
            const entry = typeof entryOrPath === 'string' ? this.getEntry(entryOrPath) : entryOrPath;
            if (!entry) return null;
            if (entry.isDir) return new Uint8Array(0);
            if (entry.uncompressedSize > maxBytes) {
                throw new Error(`Entry "${entry.path}" is too large (${_formatBytes(entry.uncompressedSize)})`);
            }
            const lh = entry.localHeaderOffset;
            if (lh < 0 || lh + 30 > this.bytes.byteLength) {
                throw new Error(`Invalid local header offset for "${entry.path}"`);
            }
            if (this.dv.getUint32(lh, true) !== 0x04034b50) {
                throw new Error(`Corrupted local header signature for "${entry.path}"`);
            }
            const lhNameLen = this.dv.getUint16(lh + 26, true);
            const lhExtraLen = this.dv.getUint16(lh + 28, true);
            const dataStart = lh + 30 + lhNameLen + lhExtraLen;
            const dataEnd = dataStart + entry.compressedSize;
            if (dataEnd > this.bytes.byteLength) {
                throw new Error(`Truncated data for "${entry.path}"`);
            }
            const slice = this.bytes.subarray(dataStart, dataEnd);
            if (entry.method === 0) {
                return slice.slice();
            }
            if (entry.method === 8) {
                return await _inflateRaw(slice, maxBytes);
            }
            throw new Error(`Unsupported ZIP compression method (${entry.method}) for "${entry.path}"`);
        }

        async extractText(entryOrPath, maxBytes = MAX_ENTRY_EXTRACT_BYTES) {
            const data = await this.extractBytes(entryOrPath, maxBytes);
            if (data === null) return null;
            return new TextDecoder('utf-8', { fatal: false }).decode(data);
        }

        async extractBlobUrl(entryOrPath, ctx, maxBytes = MAX_ENTRY_EXTRACT_BYTES) {
            const entry = typeof entryOrPath === 'string' ? this.getEntry(entryOrPath) : entryOrPath;
            if (!entry) return null;
            const data = await this.extractBytes(entry, maxBytes);
            if (data === null) return null;
            const ext = _extOf(entry.path);
            const mime = MIME_BY_EXT[ext] || 'application/octet-stream';
            const blob = new Blob([data], { type: mime });
            const url = URL.createObjectURL(blob);
            return ctx.trackBlobUrl ? ctx.trackBlobUrl(url) : url;
        }
    }

    async function _fetchArrayBuffer(rawUrl) {
        const res = await fetch(rawUrl);
        if (!res.ok) {
            throw new Error(`HTTP ${res.status}`);
        }
        const lenHeader = Number(res.headers.get('content-length') || 0);
        if (lenHeader > MAX_ARCHIVE_BYTES) {
            throw new Error(`File is too large for inline preview (${_formatBytes(lenHeader)})`);
        }
        return await res.arrayBuffer();
    }

    // ═════════════════════════════════════════════════════════════════════════
    // 2. Shared Data-Table Widget (used by .xlsx & .csv/.tsv)
    // ═════════════════════════════════════════════════════════════════════════

    function _renderFilterableTable(container, opts) {
        const {
            ctx,
            rows,
            merges = null,
            colWidths = null,
            badgePrefix = '',
            headerRowFirst = true,
            emptyText = _t(ctx, 'Empty sheet'),
        } = opts;

        const wrap = document.createElement('div');
        wrap.className = 'fp-table-panel';

        const bar = document.createElement('div');
        bar.className = 'fp-table-bar';

        const searchInput = document.createElement('input');
        searchInput.type = 'search';
        searchInput.className = 'fp-search-input';
        searchInput.placeholder = _t(ctx, 'Filter rows…');
        searchInput.setAttribute('aria-label', _t(ctx, 'Filter rows…'));

        const statsEl = document.createElement('span');
        statsEl.className = 'fp-stats-badge';

        bar.append(searchInput, statsEl);

        const scrollBox = document.createElement('div');
        scrollBox.className = 'fp-table-scroll';

        const footer = document.createElement('div');
        footer.className = 'fp-table-footer hidden';

        wrap.append(bar, scrollBox, footer);
        container.replaceChildren(wrap);

        if (!rows.length) {
            const empty = document.createElement('div');
            empty.className = 'fp-empty-state';
            empty.textContent = emptyText;
            scrollBox.replaceChildren(empty);
            statsEl.textContent = badgePrefix ? `${badgePrefix} · 0 × 0` : '0 × 0';
            return;
        }

        let maxCols = 0;
        for (let r = 0; r < rows.length; r++) {
            if (rows[r].length > maxCols) maxCols = rows[r].length;
        }

        const hasHeader = headerRowFirst && rows.length >= 1;
        const headerRow = hasHeader ? rows[0] : [];
        const bodyRows = hasHeader ? rows.slice(1) : rows;
        const totalRows = rows.length;

        // Precompute merge lookup maps (0-based full-sheet row/col indices).
        const anchorMap = new Map();
        const coveredSet = new Set();
        if (merges && merges.length) {
            for (const m of merges) {
                const spanCols = m.c2 - m.c1 + 1;
                const effectiveR2 = (hasHeader && m.r1 === 0) ? 0 : m.r2;
                const spanRows = effectiveR2 - m.r1 + 1;
                if (spanCols <= 1 && spanRows <= 1) continue;
                anchorMap.set(`${m.r1}:${m.c1}`, { colSpan: spanCols, rowSpan: spanRows });
                for (let rr = m.r1; rr <= effectiveR2; rr++) {
                    for (let cc = m.c1; cc <= m.c2; cc++) {
                        if (rr === m.r1 && cc === m.c1) continue;
                        coveredSet.add(`${rr}:${cc}`);
                    }
                }
            }
        }

        let query = '';
        let visibleLimit = TABLE_BATCH_SIZE;

        function _rowMatches(row, q) {
            for (let c = 0; c < row.length; c++) {
                const v = row[c];
                if (v && String(v).toLowerCase().includes(q)) return true;
            }
            return false;
        }

        function _updateStats(matchedBodyCount) {
            const dims = _t(ctx, '{rows} × {cols}', { rows: totalRows, cols: maxCols });
            let text = badgePrefix ? `${badgePrefix} · ${dims}` : dims;
            if (query) {
                text += ` · ${_t(ctx, 'found: {n}', { n: matchedBodyCount })}`;
            }
            statsEl.textContent = text;
        }

        function _renderBody() {
            const q = query.trim().toLowerCase();
            const useMerges = !q && anchorMap.size > 0;
            const matchedIndices = [];
            for (let i = 0; i < bodyRows.length; i++) {
                if (!q || _rowMatches(bodyRows[i], q)) {
                    matchedIndices.push(i);
                }
            }
            _updateStats(matchedIndices.length);

            const table = document.createElement('table');
            table.className = 'fp-data-table';

            if (colWidths && colWidths.length) {
                const colgroup = document.createElement('colgroup');
                for (let c = 0; c < maxCols; c++) {
                    const col = document.createElement('col');
                    const w = colWidths[c];
                    if (w && Number.isFinite(w) && w > 0) {
                        const px = Math.max(54, Math.min(440, Math.round(w * 7.2 + 16)));
                        col.style.minWidth = `${Math.min(px, 240)}px`;
                    }
                    colgroup.appendChild(col);
                }
                table.appendChild(colgroup);
            }

            if (hasHeader) {
                const thead = document.createElement('thead');
                const tr = document.createElement('tr');
                for (let c = 0; c < maxCols; c++) {
                    if (useMerges && coveredSet.has(`0:${c}`)) continue;
                    const th = document.createElement('th');
                    if (useMerges) {
                        const m = anchorMap.get(`0:${c}`);
                        if (m && m.colSpan > 1) th.colSpan = m.colSpan;
                    }
                    th.textContent = headerRow[c] != null ? String(headerRow[c]) : '';
                    tr.appendChild(th);
                }
                thead.appendChild(tr);
                table.appendChild(thead);
            }

            const tbody = document.createElement('tbody');
            const sliceCount = Math.min(matchedIndices.length, visibleLimit);

            if (sliceCount === 0) {
                const tr = document.createElement('tr');
                const td = document.createElement('td');
                td.colSpan = Math.max(1, maxCols);
                td.className = 'fp-empty-cell';
                td.textContent = q ? _t(ctx, 'No matching rows') : emptyText;
                tr.appendChild(td);
                tbody.appendChild(tr);
            } else {
                const frag = document.createDocumentFragment();
                const maxRenderedSheetRow = hasHeader ? (matchedIndices[sliceCount - 1] + 1) : matchedIndices[sliceCount - 1];
                for (let idx = 0; idx < sliceCount; idx++) {
                    const bodyIdx = matchedIndices[idx];
                    const sheetRowIdx = hasHeader ? bodyIdx + 1 : bodyIdx;
                    const row = bodyRows[bodyIdx];
                    const tr = document.createElement('tr');
                    for (let c = 0; c < maxCols; c++) {
                        if (useMerges && coveredSet.has(`${sheetRowIdx}:${c}`)) continue;
                        const td = document.createElement('td');
                        if (useMerges) {
                            const m = anchorMap.get(`${sheetRowIdx}:${c}`);
                            if (m) {
                                if (m.colSpan > 1) td.colSpan = m.colSpan;
                                if (m.rowSpan > 1) {
                                    const clamped = Math.min(m.rowSpan, maxRenderedSheetRow - sheetRowIdx + 1);
                                    if (clamped > 1) td.rowSpan = clamped;
                                }
                            }
                        }
                        const val = row[c] != null ? String(row[c]) : '';
                        td.textContent = val;
                        if (/^-?\d[\d\s.,]*%?$/.test(val.trim()) && val.trim().length <= 24) {
                            td.className = 'fp-cell-num';
                        }
                        tr.appendChild(td);
                    }
                    frag.appendChild(tr);
                }
                tbody.appendChild(frag);
            }

            table.appendChild(tbody);
            scrollBox.replaceChildren(table);

            const remaining = matchedIndices.length - sliceCount;
            if (remaining > 0) {
                footer.classList.remove('hidden');
                const nextBatch = Math.min(remaining, TABLE_BATCH_SIZE);
                const btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'fp-more-btn';
                btn.textContent = _t(ctx, 'Show more ({next} of {left})', {
                    next: nextBatch,
                    left: remaining,
                });
                btn.addEventListener('click', () => {
                    visibleLimit += TABLE_BATCH_SIZE;
                    _renderBody();
                });
                footer.replaceChildren(btn);
            } else {
                footer.classList.add('hidden');
                footer.replaceChildren();
            }
        }

        searchInput.addEventListener('input', () => {
            query = searchInput.value;
            visibleLimit = TABLE_BATCH_SIZE;
            _renderBody();
        });

        _renderBody();
    }

    // ═════════════════════════════════════════════════════════════════════════
    // 3. .xlsx Renderer (OOXML Spreadsheet)
    // ═════════════════════════════════════════════════════════════════════════

    const BUILTIN_DATE_FMT_IDS = new Set([
        14, 15, 16, 17, 18, 19, 20, 21, 22,
        27, 28, 29, 30, 31, 32, 33, 34, 35, 36,
        45, 46, 47,
        50, 51, 52, 53, 54, 55, 56, 57, 58,
    ]);

    function _colLettersToIndex(letters) {
        let idx = 0;
        const up = letters.toUpperCase();
        for (let i = 0; i < up.length; i++) {
            const code = up.charCodeAt(i) - 64;
            if (code < 1 || code > 26) return -1;
            idx = idx * 26 + code;
        }
        return idx - 1;
    }

    function _parseCellRef(ref) {
        const m = /^([A-Za-z]+)(\d+)$/.exec(String(ref || '').trim());
        if (!m) return null;
        return {
            col: _colLettersToIndex(m[1]),
            row: Number(m[2]) - 1,
        };
    }

    function _classifyExcelNumFmt(numFmtId, customFmts) {
        if (BUILTIN_DATE_FMT_IDS.has(numFmtId)) {
            if (numFmtId === 18 || numFmtId === 19 || numFmtId === 20 || numFmtId === 21 ||
                numFmtId === 45 || numFmtId === 46 || numFmtId === 47) {
                return 'time';
            }
            if (numFmtId === 22) return 'datetime';
            return 'date';
        }
        if (numFmtId === 9 || numFmtId === 10) return 'percent';
        if (numFmtId === 3 || numFmtId === 4 || numFmtId === 37 || numFmtId === 38 || numFmtId === 39 || numFmtId === 40) {
            return 'grouped';
        }
        const rawCode = customFmts.get(numFmtId);
        if (!rawCode) return 'general';
        // Strip quoted strings, bracketed locale/color tokens, and escaped chars.
        const cleaned = rawCode
            .split(';')[0]
            .replace(/"[^"]*"/g, '')
            .replace(/\[[^\]]*\]/g, '')
            .replace(/\\./g, '');
        if (/[ymd]/i.test(cleaned) && !/[#0]/.test(cleaned)) {
            return /[hs]/i.test(cleaned) ? 'datetime' : 'date';
        }
        if (/[hs]/i.test(cleaned) && !/[#0]/.test(cleaned)) {
            return 'time';
        }
        if (/%/.test(cleaned)) return 'percent';
        return 'general';
    }

    function _formatExcelSerialDate(serial, kind, date1904) {
        const num = Number(serial);
        if (!Number.isFinite(num)) return String(serial);
        const pad2 = (v) => String(v).padStart(2, '0');
        if (kind === 'time' || (num >= 0 && num < 1)) {
            const totalSec = Math.round(((num % 1) + 1) % 1 * 86400);
            const h = Math.floor(totalSec / 3600) % 24;
            const m = Math.floor((totalSec % 3600) / 60);
            const s = totalSec % 60;
            return `${pad2(h)}:${pad2(m)}:${pad2(s)}`;
        }
        // Excel 1900 epoch starts at 1899-12-30 (compensating the fake 1900-02-29 leap day).
        const baseMs = date1904 ? Date.UTC(1904, 0, 1) : Date.UTC(1899, 11, 30);
        const wholeDays = Math.floor(num);
        const frac = num - wholeDays;
        const dt = new Date(baseMs + wholeDays * 86400000 + Math.round(frac * 86400000));
        const y = dt.getUTCFullYear();
        const mo = pad2(dt.getUTCMonth() + 1);
        const d = pad2(dt.getUTCDate());
        if (kind === 'datetime' || frac > 1e-4) {
            return `${y}-${mo}-${d} ${pad2(dt.getUTCHours())}:${pad2(dt.getUTCMinutes())}`;
        }
        return `${y}-${mo}-${d}`;
    }

    function _formatExcelNumber(rawVal, fmtKind) {
        const num = Number(rawVal);
        if (!Number.isFinite(num)) return String(rawVal);
        if (fmtKind === 'percent') {
            const pct = Math.round(num * 10000) / 100;
            return `${pct}%`;
        }
        if (fmtKind === 'grouped') {
            const rounded = Math.abs(num - Math.round(num)) < 1e-9
                ? Math.round(num)
                : Number(num.toFixed(2));
            const getLocale = typeof orchLocale === 'function' ? orchLocale : () => 'ru-RU';
            {
                const orchLocale = getLocale;
                return rounded.toLocaleString(orchLocale());
            }
        }
        return String(rawVal);
    }

    function _parseXlsxStyles(xmlText) {
        const customFmts = new Map();
        const xfKinds = [];
        if (!xmlText) return { xfKinds };
        let doc;
        try {
            doc = _parseXml(xmlText);
        } catch {
            return { xfKinds };
        }
        const numFmts = _descendantsByLocalName(doc, 'numFmt');
        for (const el of numFmts) {
            const id = Number(el.getAttribute('numFmtId'));
            const code = el.getAttribute('formatCode') || '';
            if (Number.isFinite(id)) customFmts.set(id, code);
        }
        const cellXfsEl = _descendantsByLocalName(doc, 'cellXfs')[0];
        if (cellXfsEl) {
            const xfs = _directChildrenByLocalName(cellXfsEl, 'xf');
            for (const xf of xfs) {
                const numFmtId = Number(xf.getAttribute('numFmtId') || 0);
                xfKinds.push(_classifyExcelNumFmt(numFmtId, customFmts));
            }
        }
        return { xfKinds };
    }

    function _parseSharedStrings(xmlText) {
        const strings = [];
        if (!xmlText) return strings;
        let doc;
        try {
            doc = _parseXml(xmlText);
        } catch {
            return strings;
        }
        const sis = _descendantsByLocalName(doc, 'si');
        for (const si of sis) {
            const ts = _descendantsByLocalName(si, 't');
            let joined = '';
            for (const t of ts) joined += t.textContent || '';
            strings.push(joined);
        }
        return strings;
    }

    function _parseWorksheetXml(xmlText, sharedStrings, styles, date1904) {
        const doc = _parseXml(xmlText);

        // Column widths hint
        const colWidths = [];
        const colsEl = _descendantsByLocalName(doc, 'cols')[0];
        if (colsEl) {
            for (const col of _directChildrenByLocalName(colsEl, 'col')) {
                const min = Number(col.getAttribute('min') || 0);
                const max = Number(col.getAttribute('max') || min);
                const w = Number(col.getAttribute('width') || 0);
                if (min >= 1 && w > 0) {
                    const cap = Math.min(max, min + 64);
                    for (let c = min - 1; c < cap; c++) colWidths[c] = w;
                }
            }
        }

        // Merged cells
        const merges = [];
        const mergeEls = _descendantsByLocalName(doc, 'mergeCell');
        for (const mc of mergeEls) {
            const ref = mc.getAttribute('ref') || '';
            const parts = ref.split(':');
            if (parts.length !== 2) continue;
            const a = _parseCellRef(parts[0]);
            const b = _parseCellRef(parts[1]);
            if (a && b && a.col >= 0 && b.col >= a.col && a.row >= 0 && b.row >= a.row) {
                merges.push({ r1: a.row, c1: a.col, r2: b.row, c2: b.col });
            }
        }

        // Rows and cells (respecting sparse r="" indices)
        const sheetData = _descendantsByLocalName(doc, 'sheetData')[0];
        const rawRows = new Map();
        let maxRow = -1;
        let maxCol = -1;

        if (sheetData) {
            const rowEls = _directChildrenByLocalName(sheetData, 'row');
            let autoRowIdx = 0;
            for (const rowEl of rowEls) {
                const rAttr = Number(rowEl.getAttribute('r'));
                const rowIdx = Number.isInteger(rAttr) && rAttr >= 1 ? rAttr - 1 : autoRowIdx;
                autoRowIdx = rowIdx + 1;

                const cellEls = _directChildrenByLocalName(rowEl, 'c');
                let autoColIdx = 0;
                let rowArr = rawRows.get(rowIdx);
                for (const cEl of cellEls) {
                    const refAttr = cEl.getAttribute('r');
                    let colIdx = autoColIdx;
                    if (refAttr) {
                        const parsed = _parseCellRef(refAttr);
                        if (parsed && parsed.col >= 0) colIdx = parsed.col;
                    }
                    autoColIdx = colIdx + 1;

                    const t = cEl.getAttribute('t') || '';
                    const sIdx = Number(cEl.getAttribute('s'));
                    let val = '';

                    if (t === 'inlineStr') {
                        const isEl = _firstChildByLocalName(cEl, 'is');
                        if (isEl) {
                            const ts = _descendantsByLocalName(isEl, 't');
                            for (const tn of ts) val += tn.textContent || '';
                        }
                    } else if (t === 's') {
                        const vEl = _firstChildByLocalName(cEl, 'v');
                        const idx = Number(vEl?.textContent);
                        val = Number.isInteger(idx) && idx >= 0 && idx < sharedStrings.length
                            ? sharedStrings[idx]
                            : '';
                    } else if (t === 'str' || t === 'e') {
                        const vEl = _firstChildByLocalName(cEl, 'v');
                        val = vEl ? (vEl.textContent || '') : '';
                    } else if (t === 'b') {
                        const vEl = _firstChildByLocalName(cEl, 'v');
                        val = vEl?.textContent === '1' ? 'TRUE' : 'FALSE';
                    } else {
                        const vEl = _firstChildByLocalName(cEl, 'v');
                        const rawText = vEl ? (vEl.textContent || '') : '';
                        if (rawText !== '') {
                            const fmtKind = Number.isInteger(sIdx) && sIdx >= 0 && sIdx < styles.xfKinds.length
                                ? styles.xfKinds[sIdx]
                                : 'general';
                            if (fmtKind === 'date' || fmtKind === 'datetime' || fmtKind === 'time') {
                                val = _formatExcelSerialDate(rawText, fmtKind, date1904);
                            } else {
                                val = _formatExcelNumber(rawText, fmtKind);
                            }
                        }
                    }

                    if (val !== '') {
                        if (!rowArr) {
                            rowArr = [];
                            rawRows.set(rowIdx, rowArr);
                        }
                        rowArr[colIdx] = val;
                        if (rowIdx > maxRow) maxRow = rowIdx;
                        if (colIdx > maxCol) maxCol = colIdx;
                    }
                }
            }
        }

        if (maxRow < 0 || maxCol < 0) {
            return { rows: [], merges: [], colWidths };
        }

        // Convert sparse map into compact array while preserving row offsets for merges.
        // Trim leading empty rows only if merges don't reference them.
        const rows = [];
        for (let r = 0; r <= maxRow; r++) {
            const src = rawRows.get(r);
            const dense = new Array(maxCol + 1).fill('');
            if (src) {
                for (let c = 0; c <= maxCol; c++) {
                    if (src[c] !== undefined) dense[c] = src[c];
                }
            }
            rows.push(dense);
        }

        return { rows, merges, colWidths };
    }

    async function _renderXlsx(ctx) {
        const buffer = await _fetchArrayBuffer(ctx.rawUrl);
        if (ctx.isStale()) return;

        const zip = new ZipReader(buffer);
        const wbXml = await zip.extractText('xl/workbook.xml');
        if (!wbXml) throw new Error('Missing xl/workbook.xml');
        const wbDoc = _parseXml(wbXml);

        const wbPr = _descendantsByLocalName(wbDoc, 'workbookPr')[0];
        const date1904 = wbPr && (wbPr.getAttribute('date1904') === '1' || wbPr.getAttribute('date1904') === 'true');

        const relsXml = await zip.extractText('xl/_rels/workbook.xml.rels');
        const rels = _parseRels(relsXml);

        const ssXml = await zip.extractText('xl/sharedStrings.xml');
        const sharedStrings = _parseSharedStrings(ssXml);

        const stylesXml = await zip.extractText('xl/styles.xml');
        const styles = _parseXlsxStyles(stylesXml);

        const sheetEls = _descendantsByLocalName(wbDoc, 'sheet');
        const sheets = [];
        for (let i = 0; i < sheetEls.length; i++) {
            const el = sheetEls[i];
            const name = el.getAttribute('name') || `Sheet ${i + 1}`;
            const rId = _getRelId(el, 'id') || _getAttrByLocalName(el, 'id');
            const rel = rels.get(rId);
            const targetPath = rel
                ? _resolveOoxmlTarget('xl/workbook.xml', rel.target)
                : `xl/worksheets/sheet${i + 1}.xml`;
            sheets.push({ name, path: targetPath, parsed: null });
        }

        if (!sheets.length) {
            // Fallback: discover worksheets directly in zip
            const wsEntries = zip.entries
                .filter((e) => /^xl\/worksheets\/sheet\d+\.xml$/i.test(e.path))
                .sort((a, b) => a.path.localeCompare(b.path, undefined, { numeric: true }));
            wsEntries.forEach((e, i) => sheets.push({ name: `Sheet ${i + 1}`, path: e.path, parsed: null }));
        }

        if (ctx.isStale()) return;

        const shell = document.createElement('div');
        shell.className = 'fp-xlsx-shell';

        const tabBar = document.createElement('div');
        tabBar.className = 'fp-sheet-tabs';
        tabBar.setAttribute('role', 'tablist');

        const bodyHost = document.createElement('div');
        bodyHost.className = 'fp-xlsx-body';

        shell.append(tabBar, bodyHost);

        ctx.contentEl.className = 'flex-1 text-xs fp-container-rich';
        ctx.contentEl.style.cssText = 'overflow:hidden;display:flex;flex-direction:column;max-height:calc(86vh - 54px)';
        ctx.contentEl.replaceChildren(shell);

        const tabButtons = [];

        async function _selectSheet(idx) {
            const sheet = sheets[idx];
            if (!sheet) return;
            tabButtons.forEach((b, i) => {
                const active = i === idx;
                b.classList.toggle('fp-sheet-tab-active', active);
                b.setAttribute('aria-selected', active ? 'true' : 'false');
            });

            if (!sheet.parsed) {
                bodyHost.textContent = _t(ctx, 'Loading…');
                try {
                    const xml = await zip.extractText(sheet.path);
                    if (ctx.isStale()) return;
                    if (!xml) {
                        sheet.parsed = { rows: [], merges: [], colWidths: [] };
                    } else {
                        sheet.parsed = _parseWorksheetXml(xml, sharedStrings, styles, date1904);
                    }
                } catch (err) {
                    if (ctx.isStale()) return;
                    const errEl = document.createElement('div');
                    errEl.className = 'fp-error-state';
                    errEl.textContent = `⚠ ${err.message}`;
                    bodyHost.replaceChildren(errEl);
                    return;
                }
            }

            _renderFilterableTable(bodyHost, {
                ctx,
                rows: sheet.parsed.rows,
                merges: sheet.parsed.merges,
                colWidths: sheet.parsed.colWidths,
                badgePrefix: sheets.length > 1 ? `${idx + 1}/${sheets.length}` : '',
                headerRowFirst: true,
                emptyText: _t(ctx, 'Empty sheet'),
            });
        }

        sheets.forEach((sheet, idx) => {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'fp-sheet-tab';
            btn.setAttribute('role', 'tab');
            btn.setAttribute('aria-selected', 'false');
            btn.dataset.sheetIndex = String(idx);
            btn.textContent = sheet.name;
            btn.addEventListener('click', () => _selectSheet(idx));
            tabBar.appendChild(btn);
            tabButtons.push(btn);
        });

        await _selectSheet(0);
    }

    // ═════════════════════════════════════════════════════════════════════════
    // 4. .docx Renderer (OOXML WordprocessingML)
    // ═════════════════════════════════════════════════════════════════════════

    function _parseDocxNumbering(xmlText) {
        const numFmtByNumId = new Map();
        if (!xmlText) return numFmtByNumId;
        let doc;
        try {
            doc = _parseXml(xmlText);
        } catch {
            return numFmtByNumId;
        }
        const abstractFmts = new Map();
        for (const abs of _descendantsByLocalName(doc, 'abstractNum')) {
            const absId = _getAttrByLocalName(abs, 'abstractNumId');
            const lvls = _directChildrenByLocalName(abs, 'lvl');
            const firstFmt = lvls[0] ? _firstChildByLocalName(lvls[0], 'numFmt') : null;
            const fmtVal = firstFmt ? _getAttrByLocalName(firstFmt, 'val') : '';
            if (absId) abstractFmts.set(absId, fmtVal);
        }
        for (const num of _descendantsByLocalName(doc, 'num')) {
            const numId = _getAttrByLocalName(num, 'numId');
            const absRef = _firstChildByLocalName(num, 'abstractNumId');
            const absId = absRef ? _getAttrByLocalName(absRef, 'val') : '';
            if (numId && abstractFmts.has(absId)) {
                numFmtByNumId.set(numId, abstractFmts.get(absId));
            }
        }
        return numFmtByNumId;
    }

    function _docxBoolProp(rPr, name) {
        const el = _firstChildByLocalName(rPr, name);
        if (!el) return false;
        const val = _getAttrByLocalName(el, 'val').toLowerCase();
        return val !== '0' && val !== 'false' && val !== 'none';
    }

    async function _renderDocx(ctx) {
        const buffer = await _fetchArrayBuffer(ctx.rawUrl);
        if (ctx.isStale()) return;

        const zip = new ZipReader(buffer);
        const docXml = await zip.extractText('word/document.xml');
        if (!docXml) throw new Error('Missing word/document.xml');
        const doc = _parseXml(docXml);

        const relsXml = await zip.extractText('word/_rels/document.xml.rels');
        const rels = _parseRels(relsXml);

        const numXml = await zip.extractText('word/numbering.xml');
        const numFmtMap = _parseDocxNumbering(numXml);

        const blobCache = new Map();
        async function _getMediaBlobUrl(rId) {
            if (!rId) return null;
            if (blobCache.has(rId)) return blobCache.get(rId);
            const rel = rels.get(rId);
            if (!rel || rel.targetMode === 'External') return null;
            const partPath = _resolveOoxmlTarget('word/document.xml', rel.target);
            const url = await zip.extractBlobUrl(partPath, ctx);
            blobCache.set(rId, url);
            return url;
        }

        async function _appendRun(parentEl, rEl) {
            const rPr = _firstChildByLocalName(rEl, 'rPr');
            const isBold = rPr ? _docxBoolProp(rPr, 'b') : false;
            const isItalic = rPr ? _docxBoolProp(rPr, 'i') : false;
            const isUnderline = rPr ? _docxBoolProp(rPr, 'u') : false;
            const isStrike = rPr ? _docxBoolProp(rPr, 'strike') : false;

            const wrapStyled = (text) => {
                let node = document.createTextNode(text);
                if (isStrike) { const s = document.createElement('s'); s.appendChild(node); node = s; }
                if (isUnderline) { const u = document.createElement('u'); u.appendChild(node); node = u; }
                if (isItalic) { const em = document.createElement('em'); em.appendChild(node); node = em; }
                if (isBold) { const b = document.createElement('strong'); b.appendChild(node); node = b; }
                return node;
            };

            for (let child = rEl.firstElementChild; child; child = child.nextElementSibling) {
                const ln = child.localName;
                if (ln === 't') {
                    const txt = child.textContent || '';
                    if (txt) parentEl.appendChild(wrapStyled(txt));
                } else if (ln === 'tab') {
                    parentEl.appendChild(document.createTextNode('\t'));
                } else if (ln === 'br' || ln === 'cr') {
                    parentEl.appendChild(document.createElement('br'));
                } else if (ln === 'drawing' || ln === 'pict') {
                    const blips = _descendantsByLocalName(child, 'blip');
                    const imgDatas = _descendantsByLocalName(child, 'imagedata');
                    for (const blip of blips) {
                        const embedId = _getRelId(blip, 'embed') || _getAttrByLocalName(blip, 'embed');
                        const url = await _getMediaBlobUrl(embedId);
                        if (url) {
                            const img = document.createElement('img');
                            img.className = 'fp-docx-img';
                            img.src = url;
                            img.alt = '';
                            parentEl.appendChild(img);
                        }
                    }
                    for (const imd of imgDatas) {
                        const rId = _getRelId(imd, 'id') || _getAttrByLocalName(imd, 'id');
                        const url = await _getMediaBlobUrl(rId);
                        if (url) {
                            const img = document.createElement('img');
                            img.className = 'fp-docx-img';
                            img.src = url;
                            img.alt = '';
                            parentEl.appendChild(img);
                        }
                    }
                }
            }
        }

        async function _renderParagraph(pEl) {
            const pPr = _firstChildByLocalName(pEl, 'pPr');
            const pStyleEl = pPr ? _firstChildByLocalName(pPr, 'pStyle') : null;
            const styleVal = pStyleEl ? _getAttrByLocalName(pStyleEl, 'val') : '';
            const numPr = pPr ? _firstChildByLocalName(pPr, 'numPr') : null;

            let tag = 'p';
            let headingClass = '';
            const hMatch = /^(?:Heading|Заголовок)\s*([1-6])$/i.exec(styleVal) || /^([1-6])$/.exec(styleVal);
            if (/^Title$/i.test(styleVal)) {
                tag = 'h1';
                headingClass = 'fp-docx-title';
            } else if (/^Subtitle$/i.test(styleVal)) {
                tag = 'h2';
                headingClass = 'fp-docx-subtitle';
            } else if (hMatch) {
                tag = `h${hMatch[1]}`;
            }

            let listInfo = null;
            if (numPr && tag === 'p') {
                const ilvlEl = _firstChildByLocalName(numPr, 'ilvl');
                const numIdEl = _firstChildByLocalName(numPr, 'numId');
                const ilvl = Number(ilvlEl ? _getAttrByLocalName(ilvlEl, 'val') : 0) || 0;
                const numId = numIdEl ? _getAttrByLocalName(numIdEl, 'val') : '';
                const fmt = (numFmtMap.get(numId) || 'bullet').toLowerCase();
                const ordered = fmt !== 'bullet' && fmt !== 'none';
                listInfo = { ilvl, ordered };
                tag = 'li';
            }

            const el = document.createElement(tag);
            if (headingClass) el.className = headingClass;
            if (listInfo && listInfo.ilvl > 0) {
                el.style.marginLeft = `${Math.min(listInfo.ilvl, 6) * 20}px`;
            }

            for (let child = pEl.firstElementChild; child; child = child.nextElementSibling) {
                const ln = child.localName;
                if (ln === 'r') {
                    await _appendRun(el, child);
                } else if (ln === 'hyperlink') {
                    const rId = _getRelId(child, 'id') || _getAttrByLocalName(child, 'id');
                    const rel = rels.get(rId);
                    const href = rel && /^https?:|^mailto:/i.test(rel.target) ? rel.target : '';
                    const container = href ? document.createElement('a') : document.createElement('span');
                    if (href) {
                        container.href = href;
                        container.target = '_blank';
                        container.rel = 'noopener noreferrer';
                    }
                    for (const hr of _directChildrenByLocalName(child, 'r')) {
                        await _appendRun(container, hr);
                    }
                    el.appendChild(container);
                } else if (ln === 'ins') {
                    for (const ir of _directChildrenByLocalName(child, 'r')) {
                        await _appendRun(el, ir);
                    }
                }
            }

            // Skip completely empty non-image paragraphs except keep subtle spacing if needed
            const isEmpty = !el.textContent.trim() && !el.querySelector('img');
            return { el, listInfo, isEmpty };
        }

        async function _renderTable(tblEl) {
            const wrap = document.createElement('div');
            wrap.className = 'fp-docx-table-wrap';
            const table = document.createElement('table');
            table.className = 'fp-docx-table';
            const tbody = document.createElement('tbody');

            const trs = _directChildrenByLocalName(tblEl, 'tr');
            for (let rIdx = 0; rIdx < trs.length; rIdx++) {
                const tr = document.createElement('tr');
                const tcs = _directChildrenByLocalName(trs[rIdx], 'tc');
                for (const tc of tcs) {
                    const cellTag = rIdx === 0 ? 'th' : 'td';
                    const td = document.createElement(cellTag);
                    const tcPr = _firstChildByLocalName(tc, 'tcPr');
                    const gridSpan = tcPr ? _firstChildByLocalName(tcPr, 'gridSpan') : null;
                    const spanVal = gridSpan ? Number(_getAttrByLocalName(gridSpan, 'val')) : 1;
                    if (Number.isInteger(spanVal) && spanVal > 1) td.colSpan = spanVal;

                    for (let c = tc.firstElementChild; c; c = c.nextElementSibling) {
                        if (c.localName === 'p') {
                            const { el, isEmpty } = await _renderParagraph(c);
                            if (!isEmpty) td.appendChild(el);
                        } else if (c.localName === 'tbl') {
                            td.appendChild(await _renderTable(c));
                        }
                    }
                    tr.appendChild(td);
                }
                tbody.appendChild(tr);
            }
            table.appendChild(tbody);
            wrap.appendChild(table);
            return wrap;
        }

        const body = _descendantsByLocalName(doc, 'body')[0];
        if (!body) throw new Error('Empty DOCX body');

        const article = document.createElement('article');
        article.className = 'fp-docx-doc';

        let activeList = null;
        let activeListOrdered = null;

        for (let child = body.firstElementChild; child; child = child.nextElementSibling) {
            if (ctx.isStale()) return;
            if (child.localName === 'p') {
                const { el, listInfo, isEmpty } = await _renderParagraph(child);
                if (isEmpty) {
                    activeList = null;
                    activeListOrdered = null;
                    continue;
                }
                if (listInfo) {
                    if (!activeList || activeListOrdered !== listInfo.ordered) {
                        activeList = document.createElement(listInfo.ordered ? 'ol' : 'ul');
                        activeList.className = 'fp-docx-list';
                        activeListOrdered = listInfo.ordered;
                        article.appendChild(activeList);
                    }
                    activeList.appendChild(el);
                } else {
                    activeList = null;
                    activeListOrdered = null;
                    article.appendChild(el);
                }
            } else if (child.localName === 'tbl') {
                activeList = null;
                activeListOrdered = null;
                article.appendChild(await _renderTable(child));
            }
        }

        if (ctx.isStale()) return;

        if (!article.childNodes.length) {
            const empty = document.createElement('div');
            empty.className = 'fp-empty-state';
            empty.textContent = _t(ctx, 'Empty document');
            article.appendChild(empty);
        }

        ctx.contentEl.className = 'flex-1 text-xs fp-container-scroll';
        ctx.contentEl.style.cssText = 'overflow-y:auto;overflow-x:hidden;max-height:calc(86vh - 54px)';
        ctx.contentEl.replaceChildren(article);
    }

    // ═════════════════════════════════════════════════════════════════════════
    // 5. .pptx Renderer (OOXML PresentationML)
    // ═════════════════════════════════════════════════════════════════════════

    async function _renderPptx(ctx) {
        const buffer = await _fetchArrayBuffer(ctx.rawUrl);
        if (ctx.isStale()) return;

        const zip = new ZipReader(buffer);
        const presXml = await zip.extractText('ppt/presentation.xml');
        const presRelsXml = await zip.extractText('ppt/_rels/presentation.xml.rels');
        const presRels = _parseRels(presRelsXml);

        const slidePaths = [];
        if (presXml) {
            const presDoc = _parseXml(presXml);
            const sldIds = _descendantsByLocalName(presDoc, 'sldId');
            for (const sldId of sldIds) {
                const rId = _getRelId(sldId, 'id');
                const rel = presRels.get(rId);
                if (rel && rel.target) {
                    slidePaths.push(_resolveOoxmlTarget('ppt/presentation.xml', rel.target));
                }
            }
        }
        if (!slidePaths.length) {
            zip.entries
                .filter((e) => /^ppt\/slides\/slide\d+\.xml$/i.test(e.path))
                .sort((a, b) => a.path.localeCompare(b.path, undefined, { numeric: true }))
                .forEach((e) => slidePaths.push(e.path));
        }

        if (!slidePaths.length) {
            throw new Error('No slides found in PPTX');
        }

        const deck = document.createElement('div');
        deck.className = 'fp-pptx-deck';
        const total = slidePaths.length;

        const mediaCache = new Map();
        async function _getSlideMedia(slidePath, slideRels, rId) {
            const rel = slideRels.get(rId);
            if (!rel || rel.targetMode === 'External' || !rel.target) return null;
            const mediaPath = _resolveOoxmlTarget(slidePath, rel.target);
            if (mediaCache.has(mediaPath)) return mediaCache.get(mediaPath);
            const url = await zip.extractBlobUrl(mediaPath, ctx);
            mediaCache.set(mediaPath, url);
            return url;
        }

        function _extractParagraphElement(pEl, isTitle) {
            const pPr = _firstChildByLocalName(pEl, 'pPr');
            const lvl = Number(pPr ? _getAttrByLocalName(pPr, 'lvl') : 0) || 0;
            const hasBuNone = pPr && Boolean(_firstChildByLocalName(pPr, 'buNone'));
            const hasExplicitBullet = pPr && Boolean(
                _firstChildByLocalName(pPr, 'buChar') ||
                _firstChildByLocalName(pPr, 'buAutoNum')
            );

            const frag = document.createDocumentFragment();
            let plainText = '';
            for (let child = pEl.firstElementChild; child; child = child.nextElementSibling) {
                const ln = child.localName;
                if (ln === 'r' || ln === 'fld') {
                    const tEl = _firstChildByLocalName(child, 't');
                    const txt = tEl ? (tEl.textContent || '') : '';
                    if (!txt) continue;
                    plainText += txt;
                    const rPr = _firstChildByLocalName(child, 'rPr');
                    const bold = rPr && _getAttrByLocalName(rPr, 'b') === '1';
                    const italic = rPr && _getAttrByLocalName(rPr, 'i') === '1';
                    let node = document.createTextNode(txt);
                    if (italic) { const em = document.createElement('em'); em.appendChild(node); node = em; }
                    if (bold) { const b = document.createElement('strong'); b.appendChild(node); node = b; }
                    frag.appendChild(node);
                } else if (ln === 'br') {
                    frag.appendChild(document.createElement('br'));
                }
            }
            if (!plainText.trim()) return null;

            const el = document.createElement(isTitle ? 'h3' : 'p');
            el.className = isTitle ? 'fp-pptx-title' : 'fp-pptx-para';
            if (!isTitle && (hasExplicitBullet || (lvl > 0 && !hasBuNone))) {
                el.classList.add('fp-pptx-bullet');
                el.style.paddingLeft = `${14 + Math.min(lvl, 5) * 16}px`;
            }
            el.appendChild(frag);
            return { el, plainText: plainText.trim() };
        }

        function _renderSlideTable(tblEl) {
            const wrap = document.createElement('div');
            wrap.className = 'fp-docx-table-wrap';
            const table = document.createElement('table');
            table.className = 'fp-docx-table';
            const tbody = document.createElement('tbody');
            const trs = _directChildrenByLocalName(tblEl, 'tr');
            trs.forEach((trEl, rIdx) => {
                const tr = document.createElement('tr');
                const tcs = _directChildrenByLocalName(trEl, 'tc');
                tcs.forEach((tcEl) => {
                    const cell = document.createElement(rIdx === 0 ? 'th' : 'td');
                    const ts = _descendantsByLocalName(tcEl, 't');
                    cell.textContent = ts.map((t) => t.textContent || '').join('');
                    tr.appendChild(cell);
                });
                tbody.appendChild(tr);
            });
            table.appendChild(tbody);
            wrap.appendChild(table);
            return wrap;
        }

        for (let i = 0; i < total; i++) {
            if (ctx.isStale()) return;
            const slidePath = slidePaths[i];
            const slideXml = await zip.extractText(slidePath);
            if (!slideXml) continue;

            const slideFileName = _baseName(slidePath);
            const slideDir = slidePath.slice(0, slidePath.lastIndexOf('/'));
            const relsPath = `${slideDir}/_rels/${slideFileName}.rels`;
            const slideRels = _parseRels(await zip.extractText(relsPath));

            const sDoc = _parseXml(slideXml);
            const card = document.createElement('section');
            card.className = 'fp-slide-card';
            card.dataset.slideIndex = String(i + 1);

            const header = document.createElement('div');
            header.className = 'fp-slide-header';
            const badge = document.createElement('span');
            badge.className = 'fp-slide-badge';
            badge.textContent = `#${i + 1} / ${total}`;
            const headerTitle = document.createElement('span');
            headerTitle.className = 'fp-slide-header-title';
            header.append(badge, headerTitle);

            const body = document.createElement('div');
            body.className = 'fp-slide-body';

            let firstTitleText = '';

            // Shapes (text boxes & placeholders)
            const shapes = _descendantsByLocalName(sDoc, 'sp');
            for (const sp of shapes) {
                const ph = _descendantsByLocalName(sp, 'ph')[0];
                const phType = ph ? _getAttrByLocalName(ph, 'type').toLowerCase() : '';
                const isTitleShape = phType === 'title' || phType === 'ctrtitle';
                const txBody = _firstChildByLocalName(sp, 'txBody');
                if (!txBody) continue;
                const paras = _directChildrenByLocalName(txBody, 'p');
                for (const pEl of paras) {
                    const res = _extractParagraphElement(pEl, isTitleShape);
                    if (!res) continue;
                    if (isTitleShape && !firstTitleText) {
                        firstTitleText = res.plainText;
                    }
                    body.appendChild(res.el);
                }
            }

            // Tables
            const tables = _descendantsByLocalName(sDoc, 'tbl');
            for (const tbl of tables) {
                body.appendChild( _renderSlideTable(tbl) );
            }

            // Embedded slide images
            const pics = _descendantsByLocalName(sDoc, 'pic');
            if (pics.length) {
                const gallery = document.createElement('div');
                gallery.className = 'fp-pptx-media';
                for (const pic of pics) {
                    const blip = _descendantsByLocalName(pic, 'blip')[0];
                    if (!blip) continue;
                    const embedId = _getRelId(blip, 'embed') || _getAttrByLocalName(blip, 'embed');
                    const url = await _getSlideMedia(slidePath, slideRels, embedId);
                    if (url) {
                        const img = document.createElement('img');
                        img.className = 'fp-pptx-img';
                        img.src = url;
                        img.alt = '';
                        gallery.appendChild(img);
                    }
                }
                if (gallery.childNodes.length) body.appendChild(gallery);
            }

            headerTitle.textContent = firstTitleText || _t(ctx, 'Slide {n}', { n: i + 1 });
            if (!body.childNodes.length) {
                const empty = document.createElement('div');
                empty.className = 'fp-empty-state';
                empty.textContent = _t(ctx, 'Empty slide');
                body.appendChild(empty);
            }

            card.append(header, body);
            deck.appendChild(card);
        }

        if (ctx.isStale()) return;

        ctx.contentEl.className = 'flex-1 text-xs fp-container-scroll';
        ctx.contentEl.style.cssText = 'overflow-y:auto;overflow-x:hidden;max-height:calc(86vh - 54px)';
        ctx.contentEl.replaceChildren(deck);
    }

    // ═════════════════════════════════════════════════════════════════════════
    // 6. Archive Explorer (.zip, .aab, .apk, .whl, .jar, .epub)
    // ═════════════════════════════════════════════════════════════════════════

    function _isArchiveEntryPreviewable(entry) {
        if (entry.isDir) return false;
        const ext = _extOf(entry.path);
        const base = _baseName(entry.path).toLowerCase();
        if (ARCHIVE_IMAGE_EXTS.has(ext)) return 'image';
        if (ARCHIVE_TEXT_EXTS.has(ext) || base === 'readme' || base === 'license' || base === 'makefile' || base === 'dockerfile') {
            return 'text';
        }
        return false;
    }

    async function _renderArchive(ctx) {
        const buffer = await _fetchArrayBuffer(ctx.rawUrl);
        if (ctx.isStale()) return;

        const zip = new ZipReader(buffer);
        const fileEntries = zip.entries.filter((e) => !e.isDir);
        const totalRaw = fileEntries.reduce((s, e) => s + e.uncompressedSize, 0);
        const totalComp = fileEntries.reduce((s, e) => s + e.compressedSize, 0);
        const ratio = totalRaw > 0 ? Math.max(0, Math.round((1 - totalComp / totalRaw) * 100)) : 0;

        let searchQuery = '';
        let entryCleanup = null;
        function _cleanupEntry() {
            if (entryCleanup) {
                try { entryCleanup(); } catch {}
                entryCleanup = null;
            }
        }
        ctx.registerCleanup?.(_cleanupEntry);

        ctx.contentEl.className = 'flex-1 text-xs fp-container-rich';
        ctx.contentEl.style.cssText = 'overflow:hidden;display:flex;flex-direction:column;max-height:calc(86vh - 54px)';

        async function _openEntryPreview(entry, kind) {
            _cleanupEntry();
            const shell = document.createElement('div');
            shell.className = 'fp-zip-preview-shell';

            const subBar = document.createElement('div');
            subBar.className = 'fp-zip-subbar';

            const backBtn = document.createElement('button');
            backBtn.type = 'button';
            backBtn.className = 'fp-header-btn fp-zip-back-btn';
            backBtn.textContent = `← ${_t(ctx, 'Back to archive')}`;
            backBtn.addEventListener('click', () => {
                _cleanupEntry();
                _renderListing();
            });

            const entryPathEl = document.createElement('span');
            entryPathEl.className = 'fp-zip-entry-title';
            entryPathEl.textContent = entry.path;

            const sizeBadge = document.createElement('span');
            sizeBadge.className = 'fp-stats-badge';
            sizeBadge.textContent = _formatBytes(entry.uncompressedSize);

            subBar.append(backBtn, entryPathEl, sizeBadge);

            const body = document.createElement('div');
            body.className = 'fp-zip-preview-body';
            body.textContent = _t(ctx, 'Loading…');

            shell.append(subBar, body);
            ctx.contentEl.replaceChildren(shell);

            try {
                if (kind === 'image') {
                    const url = await zip.extractBlobUrl(entry, ctx, MAX_ENTRY_EXTRACT_BYTES);
                    if (ctx.isStale()) return;
                    body.className = 'fp-zip-preview-body fp-zip-preview-body-img';
                    const stage = document.createElement('div');
                    stage.className = 'fp-img-stage';
                    const img = document.createElement('img');
                    img.className = 'fp-preview-img';
                    img.src = url;
                    img.alt = entry.path;
                    stage.appendChild(img);
                    body.replaceChildren(stage);
                    if (typeof window.attachImageZoomPan === 'function') {
                        const ctrl = window.attachImageZoomPan(stage, img, {
                            keyboard: true,
                            t: (k) => _t(ctx, k),
                        });
                        subBar.appendChild(ctrl.createControls({ variant: 'inline' }));
                        entryCleanup = () => ctrl.destroy();
                    }
                } else {
                    if (entry.uncompressedSize > MAX_INLINE_TEXT_BYTES) {
                        const warn = document.createElement('div');
                        warn.className = 'fp-empty-state';
                        warn.textContent = _t(ctx, 'File inside archive is too large for inline preview ({size})', {
                            size: _formatBytes(entry.uncompressedSize),
                        });
                        body.replaceChildren(warn);
                        return;
                    }
                    const text = await zip.extractText(entry, MAX_INLINE_TEXT_BYTES);
                    if (ctx.isStale()) return;
                    const ext = _extOf(entry.path);
                    let displayText = text ?? '';
                    if (ext === 'json') {
                        try { JSON.parse(displayText); displayText = ctx.prettyJsonText(displayText); } catch {}
                    }
                    const codeHost = document.createElement('div');
                    codeHost.className = 'fp-zip-code-host';
                    ctx.renderCodeInto(codeHost, displayText, LANG_BY_EXT[ext] || null, null);
                    body.replaceChildren(codeHost);
                }
            } catch (err) {
                if (ctx.isStale()) return;
                const errEl = document.createElement('div');
                errEl.className = 'fp-error-state';
                errEl.textContent = `⚠ ${err.message}`;
                body.replaceChildren(errEl);
            }
        }

        function _renderListing() {
            const shell = document.createElement('div');
            shell.className = 'fp-zip-shell';

            const bar = document.createElement('div');
            bar.className = 'fp-table-bar';

            const searchInput = document.createElement('input');
            searchInput.type = 'search';
            searchInput.className = 'fp-search-input';
            searchInput.value = searchQuery;
            searchInput.placeholder = _t(ctx, 'Filter files…');
            searchInput.setAttribute('aria-label', _t(ctx, 'Filter files…'));

            const stats = document.createElement('span');
            stats.className = 'fp-stats-badge';
            stats.textContent = `${_t(ctx, '{n} files', { n: fileEntries.length })} · ${_formatBytes(totalRaw)} (${_formatBytes(totalComp)}, -${ratio}%)`;

            bar.append(searchInput, stats);

            const scrollBox = document.createElement('div');
            scrollBox.className = 'fp-table-scroll';

            shell.append(bar, scrollBox);
            ctx.contentEl.replaceChildren(shell);

            function _fillTable() {
                const q = searchQuery.trim().toLowerCase();
                const filtered = fileEntries.filter((e) => !q || e.path.toLowerCase().includes(q));

                const table = document.createElement('table');
                table.className = 'fp-data-table fp-zip-table';

                const thead = document.createElement('thead');
                const htr = document.createElement('tr');
                [_t(ctx, 'Path'), _t(ctx, 'Type'), _t(ctx, 'Size'), _t(ctx, 'Compressed')].forEach((label) => {
                    const th = document.createElement('th');
                    th.textContent = label;
                    htr.appendChild(th);
                });
                thead.appendChild(htr);
                table.appendChild(thead);

                const tbody = document.createElement('tbody');
                if (!filtered.length) {
                    const tr = document.createElement('tr');
                    const td = document.createElement('td');
                    td.colSpan = 4;
                    td.className = 'fp-empty-cell';
                    td.textContent = _t(ctx, 'No matching files');
                    tr.appendChild(td);
                    tbody.appendChild(tr);
                } else {
                    const frag = document.createDocumentFragment();
                    const sorted = filtered.slice().sort((a, b) => a.path.localeCompare(b.path));
                    const cap = Math.min(sorted.length, 2000);
                    for (let i = 0; i < cap; i++) {
                        const entry = sorted[i];
                        const previewKind = _isArchiveEntryPreviewable(entry);
                        const tr = document.createElement('tr');
                        if (previewKind) {
                            tr.className = 'fp-zip-row-previewable';
                            tr.dataset.entryPath = entry.path;
                            tr.title = _t(ctx, 'Click to preview');
                            tr.addEventListener('click', () => _openEntryPreview(entry, previewKind));
                        }

                        const pathTd = document.createElement('td');
                        pathTd.className = 'fp-zip-path-cell';
                        const icon = previewKind === 'image' ? '🖼 ' : previewKind === 'text' ? '📄 ' : '📦 ';
                        pathTd.textContent = icon + entry.path;

                        const ext = _extOf(entry.path);
                        const typeTd = document.createElement('td');
                        const badge = document.createElement('span');
                        badge.className = 'fp-type-pill';
                        badge.textContent = ext ? ext.toUpperCase() : 'FILE';
                        typeTd.appendChild(badge);

                        const rawTd = document.createElement('td');
                        rawTd.className = 'fp-cell-num';
                        rawTd.textContent = _formatBytes(entry.uncompressedSize);

                        const compTd = document.createElement('td');
                        compTd.className = 'fp-cell-num';
                        compTd.textContent = _formatBytes(entry.compressedSize);

                        tr.append(pathTd, typeTd, rawTd, compTd);
                        frag.appendChild(tr);
                    }
                    tbody.appendChild(frag);
                }

                table.appendChild(tbody);
                scrollBox.replaceChildren(table);
            }

            searchInput.addEventListener('input', () => {
                searchQuery = searchInput.value;
                _fillTable();
            });

            _fillTable();
        }

        _renderListing();
    }

    // ═════════════════════════════════════════════════════════════════════════
    // 7. Native Media & Documents (.pdf, video, audio, image, .svg, .html)
    // ═════════════════════════════════════════════════════════════════════════

    async function _renderPdf(ctx) {
        // Strictly NO sandbox so Chromium's built-in PDF viewer renders.
        ctx.contentEl.className = 'flex-1 p-0 fp-container-frame';
        ctx.contentEl.style.cssText = 'overflow:hidden;height:78vh;max-height:calc(86vh - 54px)';
        const frame = document.createElement('iframe');
        frame.src = ctx.rawUrl;
        frame.className = 'fp-pdf-frame';
        frame.title = _baseName(ctx.path);
        ctx.contentEl.replaceChildren(frame);
    }

    async function _renderVideo(ctx) {
        ctx.contentEl.className = 'flex-1 p-4 fp-container-media';
        ctx.contentEl.style.cssText = 'display:flex;align-items:center;justify-content:center;max-height:calc(86vh - 54px)';
        const video = ctx.createVideo(ctx.rawUrl);
        video.className = 'fp-preview-video';
        ctx.contentEl.replaceChildren(video);
    }

    async function _renderAudio(ctx) {
        ctx.contentEl.className = 'flex-1 p-6 fp-container-media';
        ctx.contentEl.style.cssText = 'display:flex;align-items:center;justify-content:center;max-height:calc(86vh - 54px)';

        const card = document.createElement('div');
        card.className = 'fp-audio-card';

        const header = document.createElement('div');
        header.className = 'fp-audio-meta';

        const icon = document.createElement('div');
        icon.className = 'fp-audio-icon';
        icon.textContent = '🎵';

        const info = document.createElement('div');
        info.className = 'fp-audio-info';

        const nameEl = document.createElement('div');
        nameEl.className = 'fp-audio-name';
        nameEl.textContent = _baseName(ctx.path);

        const subEl = document.createElement('div');
        subEl.className = 'fp-audio-sub';
        subEl.textContent = ctx.ext.toUpperCase();

        info.append(nameEl, subEl);
        header.append(icon, info);

        const audio = document.createElement('audio');
        audio.src = ctx.rawUrl;
        audio.controls = true;
        audio.preload = 'metadata';
        audio.className = 'fp-audio-player';

        card.append(header, audio);
        ctx.contentEl.replaceChildren(card);

        // Fetch Content-Length metadata asynchronously without blocking playback.
        try {
            const headRes = await fetch(ctx.rawUrl, { method: 'HEAD' });
            if (ctx.isStale()) return;
            const len = Number(headRes.headers.get('content-length') || 0);
            const ctype = (headRes.headers.get('content-type') || '').split(';')[0].trim();
            const parts = [ctx.ext.toUpperCase()];
            if (len > 0) parts.push(_formatBytes(len));
            if (ctype && ctype !== 'application/octet-stream') parts.push(ctype);
            subEl.textContent = parts.join(' · ');
        } catch {
            // Optional metadata only.
        }
    }

    async function _renderImage(ctx) {
        ctx.contentEl.className = 'flex-1 text-xs fp-container-rich';
        ctx.contentEl.style.cssText = 'overflow:hidden;display:flex;flex-direction:column;max-height:calc(86vh - 54px)';

        const shell = document.createElement('div');
        shell.className = 'fp-img-shell';

        const bar = document.createElement('div');
        bar.className = 'fp-img-bar';

        const dimBadge = document.createElement('span');
        dimBadge.className = 'fp-stats-badge fp-img-dims';
        dimBadge.textContent = ctx.ext.toUpperCase();

        const actions = document.createElement('div');
        actions.className = 'fp-img-bar-actions';

        const zoomHint = document.createElement('button');
        zoomHint.type = 'button';
        zoomHint.className = 'fp-header-btn fp-zoom-toggle';
        zoomHint.textContent = _t(ctx, 'Fit');
        zoomHint.title = _t(ctx, 'Toggle the displayed image between fit and actual size');
        zoomHint.setAttribute('aria-pressed', 'false');

        const stage = document.createElement('div');
        stage.className = 'fp-img-stage';

        const img = document.createElement('img');
        img.className = 'fp-preview-img';
        img.decoding = 'async';
        img.alt = _baseName(ctx.path);

        let ctrl = null;
        let downscaled = false;
        function _syncZoomClass(isZoomed) {
            img.classList.toggle('fp-preview-img-zoomed', isZoomed);
            zoomHint.setAttribute('aria-pressed', isZoomed ? 'true' : 'false');
            zoomHint.textContent = isZoomed && !downscaled ? '1:1' : _t(ctx, 'Fit');
        }

        if (typeof window.attachImageZoomPan === 'function') {
            ctrl = window.attachImageZoomPan(stage, img, {
                keyboard: true,
                dblClickToggle: false,
                t: (k) => _t(ctx, k),
                onScaleChange: (scale) => {
                    _syncZoomClass(scale > 1.01);
                },
            });
            ctx.registerCleanup?.(() => ctrl.destroy());

            function _toggleZoom(anchorEvent) {
                if (ctrl.getState().scale > 1.01) {
                    ctrl.reset({ animate: true });
                } else {
                    ctrl.showActualSize({
                        clientX: anchorEvent?.clientX,
                        clientY: anchorEvent?.clientY,
                        toggle: !downscaled,
                    });
                }
            }

            stage.addEventListener('click', (e) => {
                if (e.target !== img && !e.target.classList.contains('image-preview-placeholder')) return;
                if (ctrl.consumeSuppressClick()) return;
                _toggleZoom(e);
            });
            zoomHint.addEventListener('click', (e) => {
                e.stopPropagation();
                _toggleZoom(null);
            });

            actions.append(ctrl.createControls({ variant: 'inline', actualLabel: _t(ctx, 'Actual size') }), zoomHint);
        } else {
            let zoomed = false;
            function _toggleZoomFallback() {
                zoomed = !zoomed;
                stage.classList.toggle('fp-img-stage-zoomed', zoomed);
                _syncZoomClass(zoomed);
            }
            img.addEventListener('click', _toggleZoomFallback);
            zoomHint.addEventListener('click', _toggleZoomFallback);
            actions.append(zoomHint);
        }

        bar.append(dimBadge, actions);

        const onLoad = (size) => {
            downscaled = Boolean(size);
            if (ctrl) _syncZoomClass(ctrl.getState().scale > 1.01);
            const width = size?.width || img.naturalWidth;
            const height = size?.height || img.naturalHeight;
            if (width && height) {
                dimBadge.textContent = `${width} × ${height} px · ${ctx.ext.toUpperCase()}`;
            }
        };
        const onError = () => {
            dimBadge.textContent = `${ctx.ext.toUpperCase()} · ${_t(ctx, 'Failed to load')}`;
        };

        stage.appendChild(img);
        shell.append(bar, stage);
        ctx.contentEl.replaceChildren(shell);
        if (ctx.loadImage) {
            ctx.loadImage(img, {zoomCtrl: ctrl, onLoad, onError});
        } else {
            img.addEventListener('load', () => {
                onLoad();
                ctrl?.imageReady();
            });
            img.addEventListener('error', onError);
            img.src = ctx.rawUrl;
        }
    }

    async function _renderSvg(ctx) {
        let showSource = Boolean(ctx.lineRange);
        let darkBg = true;
        let cachedSource = null;
        let activeCleanup = null;

        function _cleanupSvg() {
            if (activeCleanup) {
                try { activeCleanup(); } catch {}
                activeCleanup = null;
            }
        }
        ctx.registerCleanup?.(_cleanupSvg);

        async function _loadSourceText() {
            if (cachedSource !== null) return cachedSource;
            const res = await fetch(ctx.contentUrl);
            const data = await res.json();
            if (data && typeof data.content === 'string') {
                cachedSource = data.content;
            } else {
                const rawRes = await fetch(ctx.rawUrl);
                cachedSource = await rawRes.text();
            }
            return cachedSource;
        }

        async function _paint() {
            _cleanupSvg();
            if (showSource) {
                ctx.contentEl.textContent = _t(ctx, 'Loading…');
                try {
                    const srcText = await _loadSourceText();
                    if (ctx.isStale()) return;
                    ctx.renderCode(srcText, 'xml', ctx.lineRange);
                } catch (err) {
                    if (ctx.isStale()) return;
                    ctx.contentEl.textContent = `⚠ ${err.message}`;
                }
                return;
            }

            ctx.contentEl.className = 'flex-1 text-xs fp-container-rich';
            ctx.contentEl.style.cssText = 'overflow:hidden;display:flex;flex-direction:column;max-height:calc(86vh - 54px)';

            const shell = document.createElement('div');
            shell.className = 'fp-img-shell';

            const bar = document.createElement('div');
            bar.className = 'fp-img-bar';

            const badge = document.createElement('span');
            badge.className = 'fp-stats-badge';
            badge.textContent = 'SVG';

            const actions = document.createElement('div');
            actions.className = 'fp-img-bar-actions';

            const bgBtn = document.createElement('button');
            bgBtn.type = 'button';
            bgBtn.className = 'fp-header-btn fp-svg-bg-toggle';

            const stage = document.createElement('div');
            stage.className = 'fp-img-stage fp-svg-checker';

            function _syncBg() {
                stage.classList.toggle('fp-checker-light', !darkBg);
                stage.classList.toggle('fp-checker-dark', darkBg);
                bgBtn.textContent = darkBg ? _t(ctx, 'Light background') : _t(ctx, 'Dark background');
                bgBtn.setAttribute('aria-pressed', darkBg ? 'false' : 'true');
            }
            bgBtn.addEventListener('click', () => {
                darkBg = !darkBg;
                _syncBg();
            });
            _syncBg();

            const img = document.createElement('img');
            img.className = 'fp-preview-img fp-svg-img';
            img.src = ctx.rawUrl;
            img.alt = _baseName(ctx.path);
            img.addEventListener('load', () => {
                if (img.naturalWidth && img.naturalHeight) {
                    badge.textContent = `${img.naturalWidth} × ${img.naturalHeight} px · SVG`;
                }
            });

            if (typeof window.attachImageZoomPan === 'function') {
                const ctrl = window.attachImageZoomPan(stage, img, {
                    keyboard: true,
                    t: (k) => _t(ctx, k),
                });
                activeCleanup = () => ctrl.destroy();
                actions.append(ctrl.createControls({ variant: 'inline' }), bgBtn);
            } else {
                actions.append(bgBtn);
            }

            bar.append(badge, actions);
            stage.appendChild(img);
            shell.append(bar, stage);
            ctx.contentEl.replaceChildren(shell);
        }

        ctx.setModeToggle({
            label: _t(ctx, 'Source'),
            activeLabel: _t(ctx, 'Preview'),
            title: _t(ctx, 'Show raw source'),
            activeTitle: _t(ctx, 'Show preview'),
            pressed: showSource,
            onToggle: (next) => {
                showSource = next;
                _paint();
            },
        });

        await _paint();
    }

    async function _renderHtml(ctx) {
        let showSource = Boolean(ctx.lineRange);
        let cachedSource = null;

        async function _paint() {
            if (!showSource) {
                ctx.contentEl.className = 'flex-1 p-0 fp-container-frame';
                ctx.contentEl.style.cssText = 'overflow:hidden;height:75vh;max-height:calc(86vh - 54px)';
                const iframe = document.createElement('iframe');
                iframe.src = ctx.rawUrl;
                // Strictly ONLY allow-scripts — NEVER allow-same-origin!
                iframe.setAttribute('sandbox', 'allow-scripts');
                iframe.className = 'fp-html-frame';
                iframe.title = _baseName(ctx.path);
                ctx.contentEl.replaceChildren(iframe);
                return;
            }

            ctx.contentEl.textContent = _t(ctx, 'Loading…');
            try {
                if (cachedSource === null) {
                    const res = await fetch(ctx.contentUrl);
                    const data = await res.json();
                    if (ctx.isStale()) return;
                    if (data && typeof data.content === 'string') {
                        cachedSource = data.content;
                    } else if (data && data.error) {
                        const rawRes = await fetch(ctx.rawUrl);
                        if (!rawRes.ok) throw new Error(data.error);
                        cachedSource = await rawRes.text();
                    } else {
                        cachedSource = '';
                    }
                }
                if (ctx.isStale()) return;
                ctx.renderCode(cachedSource, 'xml', ctx.lineRange);
            } catch (err) {
                if (ctx.isStale()) return;
                ctx.contentEl.textContent = `⚠ ${err.message}`;
            }
        }

        ctx.setModeToggle({
            label: _t(ctx, 'Source'),
            activeLabel: _t(ctx, 'Preview'),
            title: _t(ctx, 'Show raw source'),
            activeTitle: _t(ctx, 'Show preview'),
            pressed: showSource,
            onToggle: (next) => {
                showSource = next;
                _paint();
            },
        });

        await _paint();
    }

    // ═════════════════════════════════════════════════════════════════════════
    // 8. Structured Text: .csv / .tsv (RFC-4180), .ipynb, .jsonl / .ndjson
    // ═════════════════════════════════════════════════════════════════════════

    function _parseCsvRows(text, delimiter) {
        const clean = String(text || '').replace(/^\uFEFF/, '');
        const rows = [];
        let row = [];
        let field = '';
        let inQuotes = false;

        for (let i = 0; i < clean.length; i++) {
            const ch = clean[i];
            if (inQuotes) {
                if (ch === '"') {
                    if (clean[i + 1] === '"') {
                        field += '"';
                        i += 1;
                    } else {
                        inQuotes = false;
                    }
                } else {
                    field += ch;
                }
            } else if (ch === '"' && field.length === 0) {
                inQuotes = true;
            } else if (ch === delimiter) {
                row.push(field);
                field = '';
            } else if (ch === '\r') {
                if (clean[i + 1] === '\n') i += 1;
                row.push(field);
                rows.push(row);
                row = [];
                field = '';
            } else if (ch === '\n') {
                row.push(field);
                rows.push(row);
                row = [];
                field = '';
            } else {
                field += ch;
            }
        }
        if (field.length > 0 || row.length > 0) {
            row.push(field);
            rows.push(row);
        }
        // Drop single trailing completely empty row caused by final newline.
        while (rows.length > 0 && rows[rows.length - 1].length === 1 && rows[rows.length - 1][0] === '') {
            rows.pop();
        }
        return rows;
    }

    function _detectCsvDelimiter(text, ext) {
        if (ext === 'tsv') return '\t';
        const sample = String(text || '').replace(/^\uFEFF/, '').slice(0, 16384);
        const candidates = [',', ';', '\t'];
        let best = ',';
        let bestScore = -1;

        for (const sep of candidates) {
            const rows = _parseCsvRows(sample, sep).slice(0, 20);
            if (!rows.length) continue;
            const counts = rows.map((r) => r.length).filter((c) => c > 0);
            const first = counts[0] || 1;
            if (first <= 1) continue;
            const consistent = counts.filter((c) => c === first).length;
            const score = consistent * 100 + Math.min(first, 50);
            if (score > bestScore) {
                bestScore = score;
                best = sep;
            }
        }
        return best;
    }

    async function _fetchContentOrRawText(ctx) {
        const res = await fetch(ctx.contentUrl);
        const data = await res.json();
        if (ctx.isStale()) return null;
        if (data && typeof data.content === 'string') {
            return data.content;
        }
        if (data && data.error === 'too large') {
            // Allow larger CSV/JSONL/IPYNB up to MAX_INLINE_TEXT_BYTES via /api/files/raw
            if (data.size && data.size <= MAX_INLINE_TEXT_BYTES) {
                const rawRes = await fetch(ctx.rawUrl);
                if (rawRes.ok) return await rawRes.text();
            }
            const sizeStr = data.size ? ` (${_formatBytes(data.size)})` : '';
            throw new Error(`${data.error}${sizeStr}`);
        }
        if (data && data.error) {
            const sizeStr = data.size ? ` (${_formatBytes(data.size)})` : '';
            throw new Error(`${data.error}${sizeStr}`);
        }
        return '';
    }

    async function _renderCsv(ctx) {
        const raw = await _fetchContentOrRawText(ctx);
        if (raw === null || ctx.isStale()) return;

        const sep = _detectCsvDelimiter(raw, ctx.ext);
        const rows = _parseCsvRows(raw, sep);
        const sepLabel = sep === '\t' ? 'TSV' : `CSV (${sep})`;
        let showSource = Boolean(ctx.lineRange);

        function _paint() {
            if (showSource) {
                ctx.renderCode(raw, null, ctx.lineRange);
                return;
            }
            ctx.contentEl.className = 'flex-1 text-xs fp-container-rich';
            ctx.contentEl.style.cssText = 'overflow:hidden;display:flex;flex-direction:column;max-height:calc(86vh - 54px)';
            _renderFilterableTable(ctx.contentEl, {
                ctx,
                rows,
                badgePrefix: sepLabel,
                headerRowFirst: true,
                emptyText: _t(ctx, 'Empty table'),
            });
        }

        ctx.setModeToggle({
            label: _t(ctx, 'Source'),
            activeLabel: _t(ctx, 'Table'),
            title: _t(ctx, 'Show raw source'),
            activeTitle: _t(ctx, 'Show table'),
            pressed: showSource,
            onToggle: (next) => {
                showSource = next;
                _paint();
            },
        });

        _paint();
    }

    function _joinNbSource(src) {
        if (Array.isArray(src)) return src.join('');
        return typeof src === 'string' ? src : '';
    }

    function _renderNbOutput(out, ctx) {
        const type = out && out.output_type;
        if (type === 'stream') {
            const pre = document.createElement('pre');
            pre.className = out.name === 'stderr' ? 'fp-nb-stream fp-nb-stderr' : 'fp-nb-stream';
            pre.textContent = _stripAnsi(_joinNbSource(out.text));
            return pre;
        }
        if (type === 'error') {
            const pre = document.createElement('pre');
            pre.className = 'fp-nb-error';
            const tb = Array.isArray(out.traceback) && out.traceback.length
                ? out.traceback.map(_stripAnsi).join('\n')
                : `${out.ename || 'Error'}: ${out.evalue || ''}`;
            pre.textContent = tb;
            return pre;
        }
        if (type === 'execute_result' || type === 'display_data') {
            const data = out.data || {};
            const box = document.createElement('div');
            box.className = 'fp-nb-rich-out';

            for (const mime of ['image/png', 'image/jpeg', 'image/gif', 'image/webp']) {
                if (data[mime]) {
                    const b64 = _joinNbSource(data[mime]).replace(/\s+/g, '');
                    if (/^[A-Za-z0-9+/=]+$/.test(b64)) {
                        const img = document.createElement('img');
                        img.className = 'fp-nb-img';
                        img.src = `data:${mime};base64,${b64}`;
                        img.alt = 'Notebook output';
                        box.appendChild(img);
                        return box;
                    }
                }
            }
            if (data['image/svg+xml']) {
                const svgText = _joinNbSource(data['image/svg+xml']);
                const blob = new Blob([svgText], { type: 'image/svg+xml' });
                const url = URL.createObjectURL(blob);
                const tracked = ctx.trackBlobUrl ? ctx.trackBlobUrl(url) : url;
                const img = document.createElement('img');
                img.className = 'fp-nb-img';
                img.src = tracked;
                img.alt = 'SVG output';
                box.appendChild(img);
                return box;
            }
            if (data['text/html']) {
                const htmlHost = document.createElement('div');
                htmlHost.className = 'fp-nb-html';
                htmlHost.innerHTML = ctx.sanitizeHtml(_joinNbSource(data['text/html']));
                box.appendChild(htmlHost);
                return box;
            }
            if (data['text/plain']) {
                const pre = document.createElement('pre');
                pre.className = 'fp-nb-plain';
                pre.textContent = _stripAnsi(_joinNbSource(data['text/plain']));
                box.appendChild(pre);
                return box;
            }
        }
        return null;
    }

    async function _renderIpynb(ctx) {
        const raw = await _fetchContentOrRawText(ctx);
        if (raw === null || ctx.isStale()) return;

        let nb;
        try {
            nb = JSON.parse(raw);
        } catch {
            ctx.renderCode(raw, 'json', ctx.lineRange);
            return;
        }

        const cells = Array.isArray(nb.cells) ? nb.cells : [];
        const lang = (nb.metadata?.kernelspec?.language || nb.metadata?.language_info?.name || 'python').toLowerCase();
        const kernelLabel = nb.metadata?.kernelspec?.display_name || lang;
        let showJson = Boolean(ctx.lineRange);

        function _paint() {
            if (showJson) {
                let pretty = raw;
                if (!ctx.lineRange) {
                    try { pretty = ctx.prettyJsonText(raw); } catch {}
                }
                ctx.renderCode(pretty, 'json', ctx.lineRange);
                return;
            }

            const wrap = document.createElement('div');
            wrap.className = 'fp-nb-wrap';

            const metaBar = document.createElement('div');
            metaBar.className = 'fp-nb-meta';
            metaBar.textContent = `${kernelLabel} · ${_t(ctx, '{n} cells', { n: cells.length })}`;
            wrap.appendChild(metaBar);

            if (!cells.length) {
                const empty = document.createElement('div');
                empty.className = 'fp-empty-state';
                empty.textContent = _t(ctx, 'Empty notebook');
                wrap.appendChild(empty);
            }

            for (const cell of cells) {
                const cellType = cell.cell_type || 'code';
                const source = _joinNbSource(cell.source);
                const card = document.createElement('section');
                card.className = `fp-nb-cell fp-nb-cell-${cellType}`;

                if (cellType === 'markdown') {
                    const mdBox = document.createElement('div');
                    mdBox.className = 'fp-nb-md markdown-body';
                    mdBox.innerHTML = ctx.renderRichMarkdownHtml(source);
                    card.appendChild(mdBox);
                } else if (cellType === 'code') {
                    const codeRow = document.createElement('div');
                    codeRow.className = 'fp-nb-code-row';

                    const promptEl = document.createElement('div');
                    promptEl.className = 'fp-nb-prompt';
                    const execNum = cell.execution_count != null ? String(cell.execution_count) : ' ';
                    promptEl.textContent = `In [${execNum}]:`;

                    const pre = document.createElement('pre');
                    pre.className = 'fp-nb-code-pre';
                    const code = document.createElement('code');
                    if (window.hljs && lang) {
                        try {
                            code.className = `hljs language-${lang}`;
                            code.innerHTML = window.hljs.highlight(source, { language: lang, ignoreIllegals: true }).value;
                        } catch {
                            code.textContent = source;
                        }
                    } else {
                        code.textContent = source;
                    }
                    pre.appendChild(code);
                    codeRow.append(promptEl, pre);
                    card.appendChild(codeRow);

                    const outputs = Array.isArray(cell.outputs) ? cell.outputs : [];
                    if (outputs.length) {
                        const outHost = document.createElement('div');
                        outHost.className = 'fp-nb-outputs';
                        for (const out of outputs) {
                            const rendered = _renderNbOutput(out, ctx);
                            if (rendered) outHost.appendChild(rendered);
                        }
                        if (outHost.childNodes.length) card.appendChild(outHost);
                    }
                } else {
                    const pre = document.createElement('pre');
                    pre.className = 'fp-nb-raw';
                    pre.textContent = source;
                    card.appendChild(pre);
                }
                wrap.appendChild(card);
            }

            ctx.contentEl.className = 'flex-1 text-xs fp-container-scroll';
            ctx.contentEl.style.cssText = 'overflow-y:auto;overflow-x:hidden;max-height:calc(86vh - 54px)';
            ctx.contentEl.replaceChildren(wrap);
        }

        ctx.setModeToggle({
            label: _t(ctx, 'JSON'),
            activeLabel: _t(ctx, 'Notebook'),
            title: _t(ctx, 'Show raw JSON'),
            activeTitle: _t(ctx, 'Show notebook'),
            pressed: showJson,
            onToggle: (next) => {
                showJson = next;
                _paint();
            },
        });

        _paint();
    }

    async function _renderJsonl(ctx) {
        const raw = await _fetchContentOrRawText(ctx);
        if (raw === null || ctx.isStale()) return;

        const lines = raw.replace(/\r\n/g, '\n').split('\n');
        const records = [];
        for (let i = 0; i < lines.length; i++) {
            const trimmed = lines[i].trim();
            if (!trimmed) continue;
            let formatted = trimmed;
            let valid = true;
            try {
                JSON.parse(trimmed);
                formatted = ctx.prettyJsonText(trimmed);
            } catch {
                valid = false;
            }
            records.push({ lineNo: i + 1, raw: trimmed, formatted, valid });
        }

        let showSource = Boolean(ctx.lineRange);
        let query = '';
        let visibleLimit = JSONL_BATCH_SIZE;

        function _paint() {
            if (showSource) {
                ctx.renderCode(raw, 'json', ctx.lineRange);
                return;
            }

            const shell = document.createElement('div');
            shell.className = 'fp-jsonl-shell';

            const bar = document.createElement('div');
            bar.className = 'fp-table-bar';

            const searchInput = document.createElement('input');
            searchInput.type = 'search';
            searchInput.className = 'fp-search-input';
            searchInput.value = query;
            searchInput.placeholder = _t(ctx, 'Filter records…');
            searchInput.setAttribute('aria-label', _t(ctx, 'Filter records…'));

            const statsEl = document.createElement('span');
            statsEl.className = 'fp-stats-badge';

            bar.append(searchInput, statsEl);

            const listBox = document.createElement('div');
            listBox.className = 'fp-jsonl-list';

            const footer = document.createElement('div');
            footer.className = 'fp-table-footer hidden';

            shell.append(bar, listBox, footer);
            ctx.contentEl.className = 'flex-1 text-xs fp-container-rich';
            ctx.contentEl.style.cssText = 'overflow:hidden;display:flex;flex-direction:column;max-height:calc(86vh - 54px)';
            ctx.contentEl.replaceChildren(shell);

            function _renderCards() {
                const q = query.trim().toLowerCase();
                const matched = q
                    ? records.filter((r) => r.raw.toLowerCase().includes(q))
                    : records;

                statsEl.textContent = q
                    ? `${_t(ctx, '{n} records', { n: records.length })} · ${_t(ctx, 'found: {n}', { n: matched.length })}`
                    : _t(ctx, '{n} records', { n: records.length });

                const count = Math.min(matched.length, visibleLimit);
                if (!count) {
                    const empty = document.createElement('div');
                    empty.className = 'fp-empty-state';
                    empty.textContent = q ? _t(ctx, 'No matching records') : _t(ctx, 'Empty file');
                    listBox.replaceChildren(empty);
                } else {
                    const frag = document.createDocumentFragment();
                    for (let i = 0; i < count; i++) {
                        const rec = matched[i];
                        const card = document.createElement('div');
                        card.className = rec.valid ? 'fp-jsonl-card' : 'fp-jsonl-card fp-jsonl-invalid';

                        const head = document.createElement('div');
                        head.className = 'fp-jsonl-head';
                        head.textContent = `#${rec.lineNo}${rec.valid ? '' : ' (invalid JSON)'}`;

                        const pre = document.createElement('pre');
                        pre.className = 'fp-jsonl-pre';
                        const code = document.createElement('code');
                        if (rec.valid && window.hljs) {
                            try {
                                code.className = 'hljs language-json';
                                code.innerHTML = window.hljs.highlight(rec.formatted, { language: 'json', ignoreIllegals: true }).value;
                            } catch {
                                code.textContent = rec.formatted;
                            }
                        } else {
                            code.textContent = rec.formatted;
                        }
                        pre.appendChild(code);
                        card.append(head, pre);
                        frag.appendChild(card);
                    }
                    listBox.replaceChildren(frag);
                }

                const remaining = matched.length - count;
                if (remaining > 0) {
                    footer.classList.remove('hidden');
                    const next = Math.min(remaining, JSONL_BATCH_SIZE);
                    const btn = document.createElement('button');
                    btn.type = 'button';
                    btn.className = 'fp-more-btn';
                    btn.textContent = _t(ctx, 'Show more ({next} of {left})', { next, left: remaining });
                    btn.addEventListener('click', () => {
                        visibleLimit += JSONL_BATCH_SIZE;
                        _renderCards();
                    });
                    footer.replaceChildren(btn);
                } else {
                    footer.classList.add('hidden');
                    footer.replaceChildren();
                }
            }

            searchInput.addEventListener('input', () => {
                query = searchInput.value;
                visibleLimit = JSONL_BATCH_SIZE;
                _renderCards();
            });

            _renderCards();
        }

        ctx.setModeToggle({
            label: _t(ctx, 'Source'),
            activeLabel: _t(ctx, 'Records'),
            title: _t(ctx, 'Show raw source'),
            activeTitle: _t(ctx, 'Show records'),
            pressed: showSource,
            onToggle: (next) => {
                showSource = next;
                _paint();
            },
        });

        _paint();
    }

    // ═════════════════════════════════════════════════════════════════════════
    // 9. Dispatcher API
    // ═════════════════════════════════════════════════════════════════════════

    function isWideFormat(ext) {
        return WIDE_EXTS.has(String(ext || '').toLowerCase());
    }

    function canHandle(ext) {
        const e = String(ext || '').toLowerCase();
        for (const set of Object.values(EXT_GROUPS)) {
            if (set.has(e)) return true;
        }
        return false;
    }

    async function render(ctx) {
        const ext = String(ctx.ext || _extOf(ctx.path)).toLowerCase();
        if (EXT_GROUPS.xlsx.has(ext)) { await _renderXlsx(ctx); return true; }
        if (EXT_GROUPS.docx.has(ext)) { await _renderDocx(ctx); return true; }
        if (EXT_GROUPS.pptx.has(ext)) { await _renderPptx(ctx); return true; }
        if (EXT_GROUPS.archive.has(ext)) { await _renderArchive(ctx); return true; }
        if (EXT_GROUPS.pdf.has(ext)) { await _renderPdf(ctx); return true; }
        if (EXT_GROUPS.video.has(ext)) { await _renderVideo(ctx); return true; }
        if (EXT_GROUPS.audio.has(ext)) { await _renderAudio(ctx); return true; }
        if (EXT_GROUPS.image.has(ext)) { await _renderImage(ctx); return true; }
        if (EXT_GROUPS.svg.has(ext)) { await _renderSvg(ctx); return true; }
        if (EXT_GROUPS.html.has(ext)) { await _renderHtml(ctx); return true; }
        if (EXT_GROUPS.csv.has(ext)) { await _renderCsv(ctx); return true; }
        if (EXT_GROUPS.ipynb.has(ext)) { await _renderIpynb(ctx); return true; }
        if (EXT_GROUPS.jsonl.has(ext)) { await _renderJsonl(ctx); return true; }
        return false;
    }

    window.FilePreviewRenderers = {
        canHandle,
        isWideFormat,
        render,
        // Exposed for unit/diagnostic inspection without duplicating parsers:
        ZipReader,
        _parseCsvRows,
        _detectCsvDelimiter,
        _formatExcelSerialDate,
    };
})();
