// Supplier Invoices - inbox of supplier invoice files (SIG F WhatsApp group, uploads; email later).
// Same pattern as the Petty Cash page: queue | invoice image or PDF | review panel. The page only makes
// DRAFT Purchase Invoices through ERPNext's own receipt/order mapper; Finance submits on the native form.
frappe.pages['supplier-invoice-inbox'].on_page_load = function (wrapper) {
    const page = frappe.ui.make_app_page({parent: wrapper, title: '', single_column: true});
    $(wrapper).find('.page-head').hide();
    const language = String(frappe.boot?.lang || 'en').toLowerCase();
    const root = $('<main class="sig-si-home"></main>').attr('dir', language.startsWith('ar') ? 'rtl' : 'ltr').appendTo(page.main);
    const el = root[0];
    const q = (s) => el.querySelector(s);
    const API = 'sig_warehouse.sig_accounting.supplier_inbox.';
    const t = (s) => __(s, null, 'SIG pages');
    const esc = (v) => frappe.utils.escape_html(v == null ? '' : String(v));
    const money = (n) => new Intl.NumberFormat('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2}).format(Number(n) || 0);
    const fmtDate = (d) => !d ? '—' : frappe.datetime.str_to_user(String(d).slice(0, 10));
    const isPdf = (x) => x.mime_type === 'application/pdf' || /\.pdf(?:[?#]|$)/i.test(String(x.source_media_url || ''));
    const REASON = {
        missing_total: [t('No total read from the invoice'), 'is-bad'], unknown_supplier: [t('Supplier not identified'), 'is-bad'],
        needs_po: [t('Above 20,000 before VAT: needs a Purchase Order'), 'is-bad'], no_receipt_or_po: [t('No receipt or order chosen'), ''],
        possible_duplicate: [t('Possible duplicate'), 'is-bad'], missing_invoice_number: [t('No invoice number'), ''],
        missing_date: [t('No invoice date'), ''], missing_vat_number: [t('VAT charged but no supplier VAT number'), ''],
        vat_mismatch: [t('VAT is not 15% of the net'), ''],
    };
    const BLOCKING = ['missing_total', 'unknown_supplier', 'needs_po', 'no_receipt_or_po'];
    const S = {rows: [], filter: 'all', current: null, detail: null, view: {s: 1, x: 0, y: 0, r: 0, mode: 'page'}};

    root.html(`<header class="sig-si-header"><div><h1>${t('Supplier Invoices')}</h1>
        <p>${t('Invoices from the SIG F group and uploads. Check each against its image, then make the draft Purchase Invoice.')}</p></div>
        <div><button type="button" class="sig-si-ghost" data-upload><i class="fa fa-upload"></i> ${t('Upload invoice')}</button>
        <button type="button" class="sig-si-ghost" data-reload>${t('Reload')}</button></div></header>
        <div class="sig-si-chips"></div><div class="sig-si-work"><nav class="sig-si-queue"></nav><section class="sig-si-photo-wrap"></section><aside class="sig-si-side"></aside></div>`);

    function call(method, args) {
        return new Promise((resolve, reject) => frappe.call({method: API + method, args, type: 'POST', freeze: false,
            callback: (r) => resolve(r.message), error: (r) => reject(r)}));
    }
    // "No receipt or order chosen" is the normal matching step, not an exception.
    const blocked = (x) => x.reasons.some((r) => BLOCKING.includes(r) && r !== 'no_receipt_or_po');
    const unmatched = (x) => x.reasons.includes('no_receipt_or_po');
    const FILTERS = [
        ['all', t('Open'), () => true, ''],
        ['ready', t('Ready for draft'), (x) => x.status === 'New' && !blocked(x) && !unmatched(x), 'is-ok'],
        ['match', t('To match'), (x) => x.status === 'New' && !blocked(x) && unmatched(x), ''],
        ['exceptions', t('Exceptions'), (x) => x.status === 'New' && blocked(x), 'is-bad'],
        ['dup', t('Possible duplicates'), (x) => x.reasons.includes('possible_duplicate'), 'is-bad'],
        ['draft', t('Draft awaiting submit'), (x) => x.status === 'Draft Created', 'is-warn'],
    ];
    const visible = () => S.rows.filter(FILTERS.find((f) => f[0] === S.filter)[2]);

    async function load() {
        q('.sig-si-queue').innerHTML = `<div class="sig-si-empty">${t('Loading…')}</div>`;
        try { S.rows = (await call('queue')) || []; } catch (e) { S.rows = []; }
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
            <span class="sig-si-tags">${x.status === 'Draft Created' ? `<span class="sig-si-tag">${esc(x.purchase_invoice)}</span>` : x.reasons.length ? x.reasons.slice(0, 2).map((r) => `<span class="sig-si-tag ${(REASON[r] || [])[1] || ''}">${esc((REASON[r] || [r])[0])}</span>`).join('') : `<span class="sig-si-tag is-ok">${t('Ready for draft')}</span>`}</span></button>`).join('')
            : `<div class="sig-si-empty">${t('Nothing here.')}</div>`;
        showCurrent();
    }
    function step(d) {
        const rows = visible(), i = rows.findIndex((x) => x.name === S.current);
        const next = rows[Math.max(0, Math.min(rows.length - 1, i + d))];
        if (next && next.name !== S.current) { S.current = next.name; render(); }
    }

    // ---- invoice viewer: fit page by default; fit width, zoom, rotate, drag (as on Petty Cash) ----
    function showCurrent() {
        const x = S.rows.find((r) => r.name === S.current), wrap = q('.sig-si-photo-wrap');
        if (!x) { wrap.innerHTML = `<div class="sig-si-empty">${t('No invoice selected.')}</div>`; q('.sig-si-side').innerHTML = ''; return; }
        const rows = visible(), i = rows.findIndex((r) => r.name === x.name), url = x.attachment || x.source_media_url;
        const pdf = isPdf(x);
        wrap.innerHTML = `<div class="sig-si-nav"><button type="button" class="btn btn-default btn-xs" data-step="-1" ${i <= 0 ? 'disabled' : ''}>←</button>
            <span>${i + 1} / ${rows.length}</span><button type="button" class="btn btn-default btn-xs" data-step="1" ${i >= rows.length - 1 ? 'disabled' : ''}>→</button>
            ${pdf ? '' : `<button type="button" class="btn btn-default btn-xs" data-z="out">−</button><button type="button" class="btn btn-default btn-xs" data-z="in">+</button>
            <button type="button" class="btn btn-default btn-xs" data-z="mode">${t('Fit width')}</button><button type="button" class="btn btn-default btn-xs" data-z="rot">⟳</button>`}
            <span class="sig-si-sp"></span>${url ? `<a href="${esc(url)}" target="_blank" rel="noopener">${t('Open file')}</a>` : ''}
            ${x.source_row_url ? ` · <a href="${esc(x.source_row_url)}" target="_blank" rel="noopener">${t('Intake row')}</a>` : ''}</div>
            ${!url ? `<div class="sig-si-none">${t('No file is linked.')}</div>` : pdf ? `<iframe class="sig-si-pdf" src="${esc(url)}" title="${t('Invoice PDF')}"></iframe>`
            : `<div class="sig-si-stage"><img src="${esc(url)}" alt="${t('Supplier invoice')}" draggable="false"></div>`}`;
        S.view = {s: 1, x: 0, y: 0, r: 0, mode: 'page'};
        wireViewer();
        side(x);
    }
    function layoutImg() {
        const st = q('.sig-si-stage'), img = q('.sig-si-stage img'), v = S.view;
        if (!st || !img || !img.naturalWidth) return;
        const rot = v.r % 180 !== 0, nw = rot ? img.naturalHeight : img.naturalWidth, nh = rot ? img.naturalWidth : img.naturalHeight;
        const base = v.mode === 'width' ? st.clientWidth / nw : Math.min(st.clientWidth / nw, st.clientHeight / nh);
        img.style.width = img.naturalWidth * base + 'px'; img.style.height = img.naturalHeight * base + 'px';
        // Fit width opens at the top of the invoice (supplier and number), not its middle.
        if (v.top) { v.y = Math.max(0, (nh * base * v.s - st.clientHeight) / 2); v.top = false; }
        img.style.transform = `translate(${v.x}px,${v.y}px) rotate(${v.r}deg) scale(${v.s})`;
        const mb = q('[data-z="mode"]'); if (mb) mb.textContent = v.mode === 'width' ? t('Fit page') : t('Fit width');
    }
    function wireViewer() {
        const st = q('.sig-si-stage'), img = q('.sig-si-stage img');
        if (!st) return;
        if (img.complete && img.naturalWidth) layoutImg(); else img.addEventListener('load', layoutImg);
        img.addEventListener('error', () => { st.outerHTML = `<div class="sig-si-none">${t('Preview unavailable — use Open file')}</div>`; });
        st.addEventListener('wheel', (e) => { e.preventDefault(); if (e.ctrlKey) S.view.s = Math.max(0.3, Math.min(12, S.view.s * Math.pow(1.0015, -e.deltaY))); else { S.view.x -= e.deltaX; S.view.y -= e.deltaY; } layoutImg(); }, {passive: false});
        st.addEventListener('dblclick', () => { S.view = {...S.view, s: S.view.s === 1 ? 2.5 : 1, x: 0, y: 0}; layoutImg(); });
        let drag = null;
        st.addEventListener('pointerdown', (e) => { drag = {x: e.clientX - S.view.x, y: e.clientY - S.view.y}; st.setPointerCapture(e.pointerId); });
        st.addEventListener('pointermove', (e) => { if (drag) { S.view.x = e.clientX - drag.x; S.view.y = e.clientY - drag.y; layoutImg(); } });
        st.addEventListener('pointerup', () => { drag = null; });
    }
    function zoom(a) {
        const v = S.view;
        if (a === 'in') v.s = Math.min(12, v.s * 1.3); else if (a === 'out') v.s = Math.max(0.3, v.s / 1.3);
        else if (a === 'mode') Object.assign(v, {mode: v.mode === 'width' ? 'page' : 'width', s: 1, x: 0, y: 0, top: v.mode !== 'width'});
        else if (a === 'rot') Object.assign(v, {r: (v.r + 90) % 360, s: 1, x: 0, y: 0});
        layoutImg();
    }

    // ---- review panel ----
    const input = (f, label, v, type, cls) => `<div class="${cls || ''}"><label>${label}</label><input class="form-control input-xs" data-f="${f}" type="${type || 'text'}" value="${esc(v == null ? '' : v)}"></div>`;
    function docList(items, field, selected) {
        if (!items || !items.length) return `<p class="text-muted">${t('None open.')}</p>`;
        return `<ul class="sig-si-docs">${items.map((d) => `<li><label><input type="radio" name="${field}" value="${esc(d.name)}" ${d.name === selected ? 'checked' : ''}>
            <a href="/app/${frappe.router.slug(d.doctype)}/${encodeURIComponent(d.name)}" target="_blank" rel="noopener">${esc(d.name)}</a></label>
            <span class="${d.exact ? 'exact' : ''}">${fmtDate(d.date)} · ${money(d.open != null ? d.open : d.total)}${d.exact ? ' ✓' : ''}</span></li>`).join('')}</ul>`;
    }
    async function side(x) {
        const box = q('.sig-si-side');
        const reasons = x.reasons.map((r) => `<p class="sig-si-reason ${(REASON[r] || [])[1] || ''}">${esc((REASON[r] || [r])[0])}</p>`).join('');
        const dups = (x.duplicates || []).map((d) => `<li>${esc(d.kind === 'invoice_in_erp' ? t('Already in ERP') : t('Inbox'))}: <a href="/app/${d.kind === 'invoice_in_erp' ? 'purchase-invoice' : 'sig-supplier-invoice-inbox'}/${encodeURIComponent(d.name)}" target="_blank" rel="noopener">${esc(d.name)}</a></li>`).join('');
        if (x.status === 'Draft Created') {
            box.innerHTML = `<h3>${t('Draft made')}</h3><p><a href="/app/purchase-invoice/${encodeURIComponent(x.purchase_invoice)}" target="_blank" rel="noopener">${esc(x.purchase_invoice)}</a>
                · ${money(x.pi_total)} SAR</p>${Math.abs((x.pi_total || 0) - (x.total_amount || 0)) > 0.05 ? `<p class="sig-si-reason">${t('The draft total differs from the invoice total')}: ${money(x.total_amount)} SAR</p>` : ''}
                <p class="text-muted">${t('Finance checks the draft against this image and submits it on the Purchase Invoice form.')}</p>`;
            return;
        }
        box.innerHTML = `${reasons}${dups ? `<ul class="sig-si-docs">${dups}</ul>` : ''}
            <h3>${t('Invoice')}</h3><div class="sig-si-grid">
            <div class="full"><label>${t('Supplier')}</label><div data-supplier></div><small class="text-muted">${t('Read as')}: ${esc(x.supplier_name_ocr || '—')}</small></div>
            ${input('invoice_number', t('Invoice number'), x.invoice_number)}${input('invoice_date', t('Invoice date'), x.invoice_date, 'date')}
            ${input('supplier_vat_number', t('Supplier VAT number'), x.supplier_vat_number, 'text', 'full')}
            ${input('vat_amount', t('VAT'), x.vat_amount, 'number')}${input('total_amount', t('Total'), x.total_amount, 'number')}
            ${x.item_summary ? `<div class="full"><label>${t('Items (as read)')}</label>${esc(x.item_summary)}</div>` : ''}</div>
            <div data-match><p class="text-muted">${t('Loading…')}</p></div>
            <div class="sig-si-actions"><button type="button" class="btn btn-primary btn-sm" data-act="draft">${t('Make draft Purchase Invoice')}</button>
            <button type="button" class="btn btn-default btn-sm" data-act="save">${t('Save')}</button>
            <button type="button" class="btn btn-default btn-sm" data-act="link">${t('Link existing invoice')}</button>
            <button type="button" class="btn btn-default btn-sm" data-act="reject">${t('Reject')}</button></div><div class="sig-si-msg"></div>`;
        const supplier = frappe.ui.form.make_control({parent: box.querySelector('[data-supplier]'), df: {fieldtype: 'Link', options: 'Supplier', fieldname: 'supplier',
            change: () => { if ((supplier.get_value() || null) !== (x.supplier || null)) persist(x, false).then(load); }}, render_input: true});
        supplier.set_value(x.supplier || '');
        let d;
        try { d = await call('detail', {name: x.name}); } catch (e) { return; }
        if (S.current !== x.name) return;
        S.detail = d;
        const od = d.open_docs || {}, pick = d.basis || {};
        const cand = (d.supplier_candidates || []).map((c) => `<button type="button" class="btn btn-default btn-xs" data-cand="${esc(c.name)}">${esc(c.name)} (${c.why === 'vat' ? t('VAT number') : t('name')})</button>`).join(' ');
        const bank = (d.bank || []).map((b) => `<li><label><input type="radio" name="bank" value="${esc(b.name)}" ${b.name === x.bank_movement ? 'checked' : ''}>
            <a href="/app/snb-movement-review/${encodeURIComponent(b.name)}" target="_blank" rel="noopener">${fmtDate(b.event_date)}</a></label>
            <span class="${b.rank === 2 ? 'exact' : ''}">${money(Math.abs(b.amount))} · ${esc(b.party || b.engine_state || '')}${b.erp_document ? ' · ' + esc(b.erp_document) : ''}</span></li>`).join('');
        box.querySelector('[data-match]').innerHTML = `${cand ? `<h3>${t('Suggested supplier')}</h3>${cand}` : ''}
            ${x.supplier ? `<h3>${x.needs_po ? t('Purchase Order (required above 20,000)') : t('Purchase Receipt to bill')}</h3>
            ${x.needs_po ? docList(od.orders, 'purchase_order', x.purchase_order || (pick.doctype === 'Purchase Order' && pick.name))
            : docList(od.receipts, 'purchase_receipt', x.purchase_receipt || (pick.doctype === 'Purchase Receipt' && pick.name))}
            ${!x.needs_po && (od.orders || []).length ? `<details><summary>${t('Or bill an order')}</summary>${docList(od.orders, 'purchase_order', x.purchase_order)}</details>` : ''}
            ${(od.invoices || []).length ? `<details><summary>${t('Open invoices of this supplier')} (${od.invoices.length})</summary>${docList(od.invoices, 'existing', '')}</details>` : ''}` : ''}
            ${bank ? `<h3>${t('Bank payment found')}</h3><ul class="sig-si-docs">${bank}</ul>` : ''}`;
        box.querySelectorAll('[data-cand]').forEach((b) => b.addEventListener('click', () => supplier.set_value(b.dataset.cand)));
        box.querySelectorAll('input[name="bank"]').forEach((r) => r.addEventListener('change', () => call('pick_bank_line', {name: x.name, expected_modified: x.modified, movement: r.value}).then(load)));
    }
    function values(x) {
        const box = q('.sig-si-side'), v = {};
        box.querySelectorAll('[data-f]').forEach((i) => { v[i.dataset.f] = i.value; });
        const sup = box.querySelector('[data-supplier] input'); v.supplier = sup ? sup.value : x.supplier;
        const pr = box.querySelector('input[name="purchase_receipt"]:checked'), po = box.querySelector('input[name="purchase_order"]:checked');
        v.purchase_receipt = pr ? pr.value : ''; v.purchase_order = po ? po.value : '';
        return v;
    }
    const msg = (html) => { const m = q('.sig-si-msg'); if (m) m.innerHTML = html; };
    function persist(x, quiet) {
        return call('save_match', {name: x.name, expected_modified: x.modified, values: JSON.stringify(values(x))})
            .then((r) => { x.modified = r.modified; if (!quiet) frappe.show_alert({message: t('Saved'), indicator: 'green'}); });
    }
    root.on('click', '[data-act]', async function () {
        const x = S.rows.find((r) => r.name === S.current); if (!x) return;
        const act = this.dataset.act;
        try {
            if (act === 'save') { await persist(x); await load(); }
            else if (act === 'draft') {
                const r = await call('create_draft', {name: x.name, expected_modified: x.modified, values: JSON.stringify(values(x))});
                frappe.show_alert({message: `${t('Draft made')}: ${r.purchase_invoice}`, indicator: r.agrees ? 'green' : 'orange'});
                await load();
            } else if (act === 'link') {
                frappe.prompt({fieldname: 'pi', fieldtype: 'Link', options: 'Purchase Invoice', label: t('Purchase Invoice'), reqd: 1},
                    (v) => call('link_existing', {name: x.name, expected_modified: x.modified, purchase_invoice: v.pi}).then(load), t('Link existing invoice'));
            } else if (act === 'reject') {
                frappe.prompt([{fieldname: 'status', fieldtype: 'Select', options: 'Rejected\nNot an Invoice', default: 'Rejected', label: t('Status')},
                    {fieldname: 'notes', fieldtype: 'Small Text', label: t('Reason')}],
                    (v) => call('reject', {name: x.name, expected_modified: x.modified, status: v.status, notes: v.notes}).then(load), t('Reject'));
            }
        } catch (e) { msg(''); }
    });
    root.on('click', '[data-filter]', function () { S.filter = this.dataset.filter; render(); });
    root.on('click', '.sig-si-qi', function () { S.current = this.dataset.name; render(); });
    root.on('click', '[data-step]', function () { step(Number(this.dataset.step)); });
    root.on('click', '[data-z]', function () { zoom(this.dataset.z); });
    root.on('click', '[data-reload]', load);
    root.on('click', '[data-upload]', () => new frappe.ui.FileUploader({allow_multiple: false, restrictions: {allowed_file_types: ['.pdf', '.jpg', '.jpeg', '.png']},
        make_attachments_public: false, on_success: (file) => call('add_upload', {file_url: file.file_url}).then((r) => { S.current = r.name; S.filter = 'all'; load(); })}));
    document.addEventListener('keydown', (e) => {
        if ((frappe.get_route() || [])[0] !== 'supplier-invoice-inbox') return;
        if (['INPUT', 'SELECT', 'TEXTAREA'].includes((document.activeElement || {}).tagName) || $('.modal.show').length) return;
        if (e.key === 'ArrowRight') step(1); else if (e.key === 'ArrowLeft') step(-1);
        else if (e.key === '+' || e.key === '=') zoom('in'); else if (e.key === '-') zoom('out');
        else if (e.key === 'f') zoom('mode'); else if (e.key === 'r') zoom('rot');
    });
    window.addEventListener('resize', () => layoutImg());
    // Back from a Purchase Invoice or receipt form: reload, keeping the same invoice selected.
    frappe.pages['supplier-invoice-inbox'].on_page_show = () => { if (S.rows.length) load(); };
    load();
};
