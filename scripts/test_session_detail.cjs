const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = readFileSync(join(__dirname, '../ui/js/session_detail.js'), 'utf8');
const logsSource = readFileSync(join(__dirname, '../ui/js/logs_view.js'), 'utf8');

function setup({ response = { ok: true } } = {}) {
    const calls = [];
    const window = {
        FinchvoxPreferences: { load: () => ({}) },
        location: { replace(path) { calls.push(['navigate', path]); } },
    };
    const mixin = () => ({});
    const app = vm.runInNewContext(`${logsSource}\n${source}\nsessionDetailApp()`, {
        window,
        document: { activeElement: null, querySelector: () => null },
        conversationViewMixin: mixin,
        metricsViewMixin: mixin,
        environmentViewMixin: mixin,
        async fetch(url, options) { calls.push([options.method, url]); return response; },
    });
    app.sessionId = 'disposable';
    const dialog = {
        open: false,
        showModal() { this.open = true; },
        close() { this.open = false; },
    };
    app.$refs = { deleteDialog: dialog };
    return { app, calls, dialog };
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
