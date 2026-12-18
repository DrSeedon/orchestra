const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(process.argv[2] || path.join(__dirname, '../app/static/js/app.js'), 'utf8');
const read = (start, end) => source.slice(source.indexOf(start), source.indexOf(end));
const historyCode = [
    read('const _CHAT_BACKFILL_MIN_VISIBLE', 'const _chatHistorySnapshots'),
    read('function _chatSameRow', 'function _commitChatSnapshot'),
    read('async function _fetchHistory', 'let _chatLoadController'),
].join('\n');

function reader(data, options = {}) {
    const calls = [];
    const scope = '/example';
    const api = async (url, opts) => {
        const query = new URL(url, 'http://localhost').searchParams;
        const before = Number(query.get('before_id'));
        const limit = Number(query.get('limit'));
        calls.push({before, limit, query});
        assert.equal(query.get('scope'), scope);
        assert.equal(query.get('compact_tools'), '1');
        assert.ok(limit <= 1000);
        const tail = before === (2 ** 31 - 1);
        if (tail) {
            opts.onResponse({headers: new Headers({ETag: '"tail"'})});
            if (options.status === 304 && opts.headers['If-None-Match']) return null;
        } else {
            if (options.fail) throw new Error('older page unavailable');
            options.abort?.abort();
        }
        let rows = data.filter(row => row.id < before).slice(-limit);
        if (!tail && options.short) rows = rows.slice(-Math.min(options.short, limit));
        return rows;
    };
    const vmContext = vm.createContext({api, URLSearchParams, performance, console, _CHAT_PAGE: 100,
        _CHAT_ROW_CAP: 16384, _chatEncoder: new TextEncoder(), _chatAccessDenied: () => false,
        _lookupChatSnapshot: () => options.previous});
    const {fetchHistory, meta} = vm.runInContext(
        historyCode + '\n({fetchHistory: _fetchHistory, meta: rows => _historyFetchMeta.get(rows)})',
        vmContext,
    );
    return {
        calls,
        open: async afterId => {
            const rows = await fetchHistory('agent', scope, options.abort?.signal, afterId);
            return {rows, meta: meta(rows)};
        },
    };
}

function logs(count, content = 'reply') {
    return Array.from({length: count}, (_, i) => ({id: (i + 1) * 11, type: 'text', session_id: 'a', content}));
}

async function main() {
    const data = logs(1540);
    const receipt = 40 * 11 + 4;
    const cold = reader(data);
    const {rows, meta} = await cold.open(receipt);
    assert.deepEqual(rows.map(row => row.id), data.slice(25).map(row => row.id), 'the cold tail must reach the persisted receipt');
    assert.equal(meta.unreadGap, false);
    assert.deepEqual(cold.calls.map(call => call.limit), [100, 500, 500, 500]);

    for (const status of [200, 304]) {
        const tail = data.slice(-100);
        const warm = reader(data, {status, previous: {etag: '"tail"', rows: tail, wireTail: tail, hasMore: true}});
        const expanded = await warm.open(receipt);
        assert.equal(expanded.rows[0].id, data[25].id);
        assert.equal(expanded.meta.reuse, undefined, 'a prepended window cannot promote the old frame');
        assert.equal(warm.calls.length, 4);
    }

    for (const afterId of [null, data.at(-1).id, data.at(-50).id]) {
        const ordinary = reader(data);
        assert.equal((await ordinary.open(afterId)).rows.length, 100);
        assert.equal(ordinary.calls.length, 1);
    }

    const short = reader(logs(350), {short: 37});
    const shortResult = await short.open(30 * 11 + 4);
    assert.equal(shortResult.rows[0].id, 16 * 11);
    assert.equal(shortResult.meta.unreadGap, false);
    assert.ok(short.calls.length > 3, 'a byte-limited short page does not mean end of history');

    const heavy = reader(logs(1200, 'ж'.repeat(8000)), {short: 60});
    const heavyResult = await heavy.open(11);
    assert.ok(heavyResult.rows.length < 650);
    assert.ok(Buffer.byteLength(JSON.stringify(heavyResult.rows)) <= 8 * 1024 * 1024);
    assert.equal(heavyResult.meta.unreadGap, true);

    const limit = reader(logs(3000));
    const capped = await limit.open(11);
    assert.equal(capped.rows.length, 2500);
    assert.equal(capped.meta.unreadGap, true);
    assert.equal(capped.meta.hasMore, true);

    const failed = reader(data, {fail: true});
    const partial = await failed.open(receipt);
    assert.equal(partial.rows.length, 100);
    assert.equal(partial.meta.unreadGap, true);
    assert.equal(partial.meta.hasMore, true);

    const abort = new AbortController();
    const interrupted = reader(data, {abort});
    await assert.rejects(interrupted.open(receipt), {name: 'AbortError'});
    assert.equal(interrupted.calls.length, 2);
}

main().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
