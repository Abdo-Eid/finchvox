const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = readFileSync(join(__dirname, '../ui/js/session_detail.js'), 'utf8');
const logsSource = readFileSync(join(__dirname, '../ui/js/logs_view.js'), 'utf8');
const audioSource = readFileSync(join(__dirname, '../ui/js/audio_player.js'), 'utf8');
const traceSource = readFileSync(join(__dirname, '../ui/js/trace_view.js'), 'utf8');

function setup({ response = { ok: true } } = {}) {
    const calls = [];
    const window = {
        FinchvoxPreferences: { load: () => ({}) },
        location: { replace(path) { calls.push(['navigate', path]); } },
    };
    const mixin = () => ({});
    const app = vm.runInNewContext(`${logsSource}\n${audioSource}\n${traceSource}\n${source}\nsessionDetailApp()`, {
        window,
        URLSearchParams,
        document: { activeElement: null, querySelector: () => null },
        conversationViewMixin: mixin,
        metricsViewMixin: mixin,
        environmentViewMixin: mixin,
        async fetch(url, options) { calls.push([options?.method, url]); return response; },
    });
    app.sessionId = 'disposable';
    const dialog = {
        open: false,
        showModal() { this.open = true; },
        close() { this.open = false; },
    };
    app.$refs = { deleteDialog: dialog };
    return { app, calls, dialog, location: window.location };
}

test('opening and canceling the dialog leaves the session untouched', async () => {
    const { app, calls, dialog } = setup();
    app.openDeleteDialog();
    assert.equal(dialog.open, true);
    dialog.close();
    await app.deleteSession();
    assert.deepEqual(calls, []);
});

test('confirm deletes just this session and returns to the session list', async () => {
    const { app, calls } = setup();
    app.openDeleteDialog();
    await app.deleteSession();
    assert.deepEqual(calls, [['DELETE', '/api/sessions/disposable'], ['navigate', '/']]);
});

test('a pending recording cleanup returns to the session list with a notice', async () => {
    const { app, calls } = setup({ response: { ok: true, status: 202 } });
    app.openDeleteDialog();
    await app.deleteSession();
    assert.deepEqual(calls, [['DELETE', '/api/sessions/disposable'], ['navigate', '/?recording-cleanup=pending']]);
});

test('a delete failure keeps the dialog open and reports the reason', async () => {
    const { app, calls, dialog } = setup({
        response: { ok: false, status: 409, json: async () => ({ detail: 'Session is in use.' }) },
    });
    app.openDeleteDialog();
    await app.deleteSession();
    assert.deepEqual(calls.map(call => call[0]), ['DELETE']);
    assert.equal(dialog.open, true);
    assert.equal(app.deleteError, 'Session is in use.');
    assert.equal(app.deletingSession, false);
});

test('replay shortcuts do not intercept keys while the dialog is open', () => {
    const { app } = setup();
    app.openDeleteDialog();
    app.handleKeydown({ key: ' ', preventDefault() { assert.fail('Shortcut intercepted'); } });
});

test('focused buttons keep Space and Enter for native activation', () => {
    const { app } = setup();
    app.togglePlay = () => assert.fail('Audio shortcut ran on a focused button');
    for (const key of [' ', 'Enter']) {
        app.handleKeydown({
            key,
            target: { closest: selector => selector.includes('button') ? {} : null },
            preventDefault() { assert.fail('Button activation was canceled'); },
        });
    }
});

test('ArrowDown and Enter open the first visible log after filtering', () => {
    const { app } = setup();
    const start = { severity_text: 'INFO' };
    const error = { severity_text: 'ERROR' };
    app.selectedView = 'logs';
    app.logs = [start, error];
    app.logLevelFilters = { ERROR: true };
    app.highlightedLog = start;
    const target = { closest: () => null };

    app.handleKeydown({ key: 'ArrowDown', target, preventDefault() {} });
    app.handleKeydown({ key: 'Enter', target, preventDefault() {} });

    assert.equal(app.highlightedLog, error);
    assert.equal(app.selectedLog, error);
});

test('a second citation in the same session selects its exact span', () => {
    const { app, location } = setup();
    app.selectedView = 'logs';
    app.isLogPanelOpen = true;
    const first = { span_id_hex: 'reply' };
    const second = { span_id_hex: 'tool+retry' };
    app.spans = [first, second];
    app.expandToSpan = () => {};
    app.selectSpan = (span, seek) => {
        assert.equal(seek, true);
        app.selectedSpan = span;
    };

    location.hash = '#trace?span=reply';
    app.openCitedSpan();
    assert.equal(app.selectedView, 'trace');
    assert.equal(app.isLogPanelOpen, false);
    assert.equal(app.selectedSpan, first);

    location.hash = '#trace?span=tool%2Bretry';
    app.openCitedSpan();
    assert.equal(app.selectedSpan, second);
});

test('the final poll applies its spans and updates the clock for the selected span', async () => {
    const es = (ms) => String(ms * 1_000_000);
    const root = {
        span_id_hex: 'root',
        end_time_unix_nano: es(60),
        _normalized: { category: 'root' },
        timing: { start_time_unix_nano: es(10), end_time_unix_nano: es(60), relative_time_ms: 0, duration_ms: 50 },
    };
    const turn = {
        span_id_hex: 'reply',
        parent_span_id_hex: 'root',
        timing: { start_time_unix_nano: es(20), end_time_unix_nano: es(30), relative_time_ms: 10, duration_ms: 10 },
    };
    const { app } = setup({ response: { ok: true, async json() { return { spans: [root, turn] }; } } });
    app.spans = [app.enrichSpan({ ...turn, timing: { ...turn.timing, relative_time_ms: 0 } })];
    app.selectedSpan = app.spans[0];
    app.isPolling = true;
    app.buildWaterfallTree = () => {};
    app.reloadAudioIfNotPlaying = async () => {};

    await app.pollForSpans();

    assert.equal(app.isPolling, false);
    assert.equal(app.spans.length, 2);
    assert.equal(app.selectedSpan.timing.relative_time_ms, 10);
    assert.equal(app.minTime, 10);
});
