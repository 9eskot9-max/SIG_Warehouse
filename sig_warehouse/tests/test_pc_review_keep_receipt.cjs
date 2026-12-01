// A reload must keep the viewed receipt even when earlier receipts leave the queue.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../sig_accounting/page/pc_invoice_review/pc_invoice_review.js'), 'utf8').replace(/\r\n/g, '\n');
const start = source.indexOf('    async function load() {');
const load = source.slice(start, source.indexOf('    // Possible duplicates', start));
const row = (name) => ({name, employee_name: 'A'});
const alerts = [];
let server = [];
const S = {rows: ['r1', 'r2', 'r3', 'r4'].map(row), index: 2, senders: {}};
const context = {S, setCount() {}, __: String, isPhone: () => false, prepare() {}, render() {},
    personRows: () => S.rows, frappe: {show_alert: (a) => alerts.push(a)},
    call: async (method) => (method.endsWith('pending_receipts') ? server : {})};
vm.createContext(context);
vm.runInContext(load, context);
(async () => {
    server = ['r2', 'r3', 'r4'].map(row);
    await context.load();
    assert.equal(S.rows[S.index].name, 'r3');
    assert.equal(alerts.length, 0);
    server = ['r2', 'r4'].map(row);
    await context.load();
    assert.equal(alerts.length, 1);
    S.rows = []; S.index = 0;
    await context.load();
    assert.equal(alerts.length, 1, 'first load stays silent');
    console.log('PC Review keeps viewed receipt PASS');
})().catch((error) => { console.error(error); process.exitCode = 1; });
