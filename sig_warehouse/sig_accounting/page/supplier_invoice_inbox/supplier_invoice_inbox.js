// Supplier Invoices - inbox of supplier invoice files (SIG F WhatsApp group, uploads; email later).
// Queue on the left; the shared invoice panel (public/js/sig_invoice_panel.js) shows the file beside its review,
// pairs the invoice lines with the receipts and makes, then submits, the Purchase Invoice. The bank router uses the same panel.
frappe.pages['supplier-invoice-inbox'].on_page_load = async function (wrapper) {
    const page = frappe.ui.make_app_page({parent: wrapper, title: '', single_column: true});
    $(wrapper).find('.page-head').hide();
    await frappe.require(['/assets/sig_warehouse/js/sig_invoice_panel.js', '/assets/sig_warehouse/css/sig_invoice_panel.css']);
    const language = String(frappe.boot?.lang || 'en').toLowerCase();
    const root = $('<main class="sig-si-home"></main>').attr('dir', language.startsWith('ar') ? 'rtl' : 'ltr').appendTo(page.main);
    const el = root[0];
    const q = (s) => el.querySelector(s);
    const panelApi = window.sig_invoice_panel;
    const t = (s) => __(s, null, 'SIG pages');
    const esc = (v) => frappe.utils.escape_html(v == null ? '' : String(v));
    const money = (n) => new Intl.NumberFormat('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2}).format(Number(n) || 0);
    const fmtDate = (d) => !d ? '—' : frappe.datetime.str_to_user(String(d).slice(0, 10));
    const S = {rows: [], filter: 'all', current: null, panel: null};

    root.html(`<header class="sig-si-header"><div><h1>${t('Supplier Invoices')}</h1>
        <p>${t('Invoices from the SIG F group and uploads. Check each against its image, pair its lines with the receipts, then make and submit the Purchase Invoice.')}</p></div>
        <div><button type="button" class="sig-si-ghost" data-upload><i class="fa fa-upload"></i> ${t('Upload invoice')}</button>
        <button type="button" class="sig-si-ghost" data-reload>${t('Reload')}</button>
        <a class="sig-si-ghost" href="/app/snb-movement-router">${t('Bank Router')}</a></div></header>
        <div class="sig-si-chips"></div><div class="sig-si-work"><nav class="sig-si-queue"></nav><div data-panel></div></div>`);

    // "No receipt or order chosen" is the normal matching step, not an exception.
    const blocked = (x) => x.reasons.some((r) => panelApi.BLOCKING.includes(r) && r !== 'no_receipt_or_po');
    const unmatched = (x) => x.reasons.includes('no_receipt_or_po');
    const FILTERS = [
        ['all', t('Open'), () => true, ''],
        ['ready', t('Ready for draft'), (x) => x.status === 'New' && !blocked(x) && !unmatched(x), 'is-ok'],
        ['match', t('To match'), (x) => x.status === 'New' && !blocked(x) && unmatched(x), ''],
        ['exceptions', t('Exceptions'), (x) => x.status === 'New' && blocked(x), 'is-bad'],
        ['dup', t('Possible duplicates'), (x) => x.reasons.includes('possible_duplicate'), 'is-bad'],
        ['draft', t('Draft awaiting submit'), (x) => x.status === 'Draft Created', 'is-warn'],
        ['shadow', t('Would post automatically (test)'), (x) => x.status === 'New' && x.shadow_auto, 'is-ok'],
    ];
    const visible = () => S.rows.filter(FILTERS.find((f) => f[0] === S.filter)[2]);

    async function load() {
        if (!S.rows.length) q('.sig-si-queue').innerHTML = `<div class="sig-si-empty">${t('Loading…')}</div>`;
        try { S.rows = (await panelApi.call('queue')) || []; } catch (e) { S.rows = []; }
        render();
    }
    function render() {
        q('.sig-si-chips').innerHTML = FILTERS.map(([k, label, fn, v]) => `<button type="button" class="sig-si-chip ${v} ${S.filter === k ? 'active' : ''}" data-filter="${k}"><strong>${S.rows.filter(fn).length}</strong>${esc(label)}</button>`).join('');
        const rows = visible();
        // Stay on the same invoice after a reload, not the same queue position.
        if (!rows.some((x) => x.name === S.current)) S.current = rows[0] ? rows[0].name : null;
        q('.sig-si-queue').innerHTML = rows.length ? rows.map((x) => `<button type="button" class="sig-si-qi ${x.name === S.current ? 'active' : ''}" data-name="${esc(x.name)}">
            <b>${esc(x.supplier || x.supplier_name_ocr || t('Unknown supplier'))}</b>
            <small>${esc(x.invoice_number || '—')} · ${fmtDate(x.invoice_date || x.received_at)} · ${money(x.total_amount)} SAR</small>
            <span class="sig-si-tags">${x.status === 'Draft Created' ? `<span class="sig-si-tag">${esc(x.purchase_invoice)}</span>` : x.reasons.length ? x.reasons.slice(0, 2).map((r) => `<span class="sig-si-tag ${(panelApi.REASON[r] || [])[1] || ''}">${esc(panelApi.reasonText(r))}</span>`).join('') : `<span class="sig-si-tag is-ok">${t('Ready for draft')}</span>`}</span></button>`).join('')
            : `<div class="sig-si-empty">${t('Nothing here.')}</div>`;
        showCurrent();
    }
    // Position in the visible queue; recomputed on every render, so a filter change cannot leave it stale.
    function nav() {
        const rows = visible(), i = rows.findIndex((r) => r.name === S.current);
        return `<button type="button" class="btn btn-default btn-xs" data-step="-1" ${i <= 0 ? 'disabled' : ''}>←</button>
            <span>${i + 1} / ${rows.length}</span><button type="button" class="btn btn-default btn-xs" data-step="1" ${i >= rows.length - 1 ? 'disabled' : ''}>→</button>`;
    }
    function showCurrent() {
        if (S.panel && S.panel.name === S.current) {  // same invoice: keep the panel (and its zoom)
            const n = q('[data-nav]'); if (n) n.innerHTML = nav();
            return;
        }
        if (S.panel) S.panel.destroy();
        S.panel = null;
        const host = q('[data-panel]');
        if (!S.current) { host.className = ''; host.innerHTML = `<div class="sig-si-empty">${t('No invoice selected.')}</div>`; return; }
        S.panel = panelApi.mount(host, {name: S.current, nav, onChange: () => load()});
    }
    function step(d) {
        const rows = visible(), i = rows.findIndex((x) => x.name === S.current);
        const next = rows[Math.max(0, Math.min(rows.length - 1, i + d))];
        if (next && next.name !== S.current) { S.current = next.name; render(); }
    }
    root.on('click', '[data-filter]', function () { S.filter = this.dataset.filter; render(); });
    root.on('click', '.sig-si-qi', function () { S.current = this.dataset.name; render(); });
    root.on('click', '[data-step]', function () { step(Number(this.dataset.step)); });
    root.on('click', '[data-reload]', load);
    root.on('click', '[data-upload]', () => new frappe.ui.FileUploader({allow_multiple: false, restrictions: {allowed_file_types: ['.pdf', '.jpg', '.jpeg', '.png']},
        make_attachments_public: false, on_success: (file) => panelApi.call('add_upload', {file_url: file.file_url}).then((r) => { S.current = r.name; S.filter = 'all'; load(); })}));
    document.addEventListener('keydown', (e) => {
        if ((frappe.get_route() || [])[0] !== 'supplier-invoice-inbox') return;
        if (['INPUT', 'SELECT', 'TEXTAREA'].includes((document.activeElement || {}).tagName) || $('.modal.show').length) return;
        if (e.key === 'ArrowRight') step(1); else if (e.key === 'ArrowLeft') step(-1);
        else if (!S.panel) return;
        else if (e.key === '+' || e.key === '=') S.panel.zoom('in'); else if (e.key === '-') S.panel.zoom('out');
        else if (e.key === 'f') S.panel.zoom('mode'); else if (e.key === 'r') S.panel.zoom('rot');
    });
    // Back from a Purchase Invoice or receipt form: reload, keeping the same invoice selected.
    frappe.pages['supplier-invoice-inbox'].on_page_show = () => { if (S.rows.length) { load(); if (S.panel) S.panel.reload(); } };
    load();
};
