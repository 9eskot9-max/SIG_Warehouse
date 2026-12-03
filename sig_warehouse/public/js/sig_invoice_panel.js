// Shared supplier-invoice panel: the invoice image or PDF beside its review (receipts, line pairing, Purchase Invoice).
// Used by the Supplier Invoices page (invoice first) and the bank router's supplier card (payment first).
// Loaded with frappe.require; every action is a POST to supplier_inbox.py, which applies native permissions.
(function () {
    const API = 'sig_warehouse.sig_accounting.supplier_inbox.';
    const t = (s) => __(s, null, 'SIG pages');
    const esc = (v) => frappe.utils.escape_html(v == null ? '' : String(v));
    const money = (n) => new Intl.NumberFormat('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2}).format(Number(n) || 0);
    const fmtDate = (d) => !d ? '—' : frappe.datetime.str_to_user(String(d).slice(0, 10));
    const isPdf = (x) => x.mime_type === 'application/pdf' || /\.pdf(?:[?#]|$)/i.test(String(x.attachment || x.source_media_url || ''));
    const REASON = {
        missing_total: [t('No total read from the invoice'), 'is-bad'], unknown_supplier: [t('Supplier not identified'), 'is-bad'],
        needs_po: [t('Above 20,000 before VAT: needs a Purchase Order'), 'is-bad'], no_receipt_or_po: [t('No receipt or order chosen'), ''],
        possible_duplicate: [t('Possible duplicate'), 'is-bad'], missing_invoice_number: [t('No invoice number'), ''],
        missing_date: [t('No invoice date'), ''], missing_vat_number: [t('VAT charged but no supplier VAT number'), ''],
        vat_mismatch: [t('VAT is not 15% of the net'), ''],
        over_qty: [t('Bills more than the receipt has left'), 'is-bad'], unpaired_line: [t('An invoice line has no receipt line'), ''],
        price_variance: [t('Price differs from the receipt beyond tolerance (Accounts Manager)'), ''],
        zero_value_receipt: [t('Receipt has no price: the invoice sets it (Accounts Manager)'), ''],
        lines_total_mismatch: [t('Lines do not add up to the net'), ''],
        over_auto_limit: [t('10,000 or more before VAT'), ''], supplier_not_by_vat: [t('Supplier not matched by VAT number'), ''],
        no_lines_read: [t('No invoice lines read'), ''], order_without_receipt: [t('Order without a receipt'), ''],
    };
    const BLOCKING = ['missing_total', 'unknown_supplier', 'needs_po', 'no_receipt_or_po', 'over_qty'];
    const reasonText = (r) => (REASON[r] || [r])[0];
    function call(method, args) {
        return new Promise((resolve, reject) => frappe.call({method: API + method, args, type: 'POST', freeze: false,
            callback: (r) => resolve(r.message), error: (r) => reject(r)}));
    }

    // opts: {name, movement (router line), layout: 'columns' | 'stack', nav (html, or a function returning it, placed first in the viewer bar), onChange(kind, result)}
    function mount(el, opts) {
        const P = {d: null, view: {s: 1, x: 0, y: 0, r: 0, mode: 'page'}, alive: true};
        const q = (s) => el.querySelector(s);
        const changed = (kind, result) => opts.onChange && opts.onChange(kind, result);
        el.className = `sig-si-panel ${opts.layout === 'stack' ? 'is-stack' : ''}`;
        el.innerHTML = `<section class="sig-si-photo-wrap"></section><aside class="sig-si-side"><div class="sig-si-empty">${t('Loading…')}</div></aside>`;

        async function load(viewerToo) {
            let d;
            try { d = await call('detail', {name: opts.name}); } catch (e) { if (P.alive) q('.sig-si-side').innerHTML = `<div class="sig-si-empty">${t('Could not load this invoice.')}</div>`; return; }
            if (!P.alive) return;
            P.d = d;
            if (viewerToo) viewer();
            side();
        }

        // ---- viewer: fit page by default; fit width, zoom, rotate, drag ----
        async function viewer() {
            // Pages of one invoice sent as separate photos: page 1 is the main file, the rest come from extra_pages.
            const x = P.d.doc, files = [x.attachment || x.source_media_url].concat(String(x.extra_pages || '').split(/\s+/).map((u) => u.trim()).filter(Boolean));
            P.page = Math.min(P.page || 0, files.length - 1);
            let url = files[P.page], mime = P.page ? '' : x.mime_type;
            // Archived WhatsApp pages come from the SIG VPS through ERP (the media links expire); the link is the fallback.
            if (x.archive_status === 'Archived') {
                const page = P.page;
                try {
                    const m = await call('page_media', {name: opts.name, page});
                    if (!P.alive || page !== P.page) return;
                    if (!m || !['image/jpeg', 'image/png', 'application/pdf'].includes(m.mime_type) || !/^[A-Za-z0-9+/=]+$/.test(m.data || '')) throw new Error('invalid');
                    if (P.blob) URL.revokeObjectURL(P.blob);
                    url = P.blob = URL.createObjectURL(new Blob([Uint8Array.from(atob(m.data), (ch) => ch.charCodeAt(0))], {type: m.mime_type}));
                    mime = m.mime_type;
                } catch (e) { if (!P.alive) return; }
            }
            const pdf = isPdf({mime_type: mime, source_media_url: url});
            const archive = x.channel !== 'WhatsApp' ? '' : x.archive_status === 'Archived' ? `<span class="sig-si-tag is-ok">${t('Archived')}</span>`
                : `<span class="sig-si-tag ${x.archive_status === 'Failed' ? 'is-bad' : ''}" title="${esc(x.archive_error || '')}">${x.archive_status === 'Failed' ? t('Archive failed') : t('Not archived yet')}</span>
                   <button type="button" class="btn btn-default btn-xs" data-archive>${t('Archive now')}</button>`;
            const pageNav = files.length > 1 ? files.map((u, i) => `<button type="button" class="btn btn-xs ${i === P.page ? 'btn-primary' : 'btn-default'}" data-page="${i}">${t('Page')} ${i + 1}</button>`).join('') : '';
            q('.sig-si-photo-wrap').innerHTML = `<div class="sig-si-nav"><span data-nav>${typeof opts.nav === 'function' ? opts.nav() : opts.nav || ''}</span>${pageNav}
                ${pdf ? '' : `<button type="button" class="btn btn-default btn-xs" data-z="out">−</button><button type="button" class="btn btn-default btn-xs" data-z="in">+</button>
                <button type="button" class="btn btn-default btn-xs" data-z="mode">${t('Fit width')}</button><button type="button" class="btn btn-default btn-xs" data-z="rot">⟳</button>`}
                <span class="sig-si-sp"></span>${archive} ${url ? `<a href="${esc(url)}" target="_blank" rel="noopener">${t('Open file')}</a>` : ''}
                ${x.source_row_url ? ` · <a href="${esc(x.source_row_url)}" target="_blank" rel="noopener">${t('Intake row')}</a>` : ''}</div>
                ${!url ? `<div class="sig-si-none">${t('No file is linked.')}</div>` : pdf ? `<iframe class="sig-si-pdf" src="${esc(url)}" title="${t('Invoice PDF')}"></iframe>`
                : `<div class="sig-si-stage"><img src="${esc(url)}" alt="${t('Supplier invoice')}" draggable="false"></div>`}`;
            P.view = {s: 1, x: 0, y: 0, r: 0, mode: 'page'};
            const st = q('.sig-si-stage'), img = q('.sig-si-stage img');
            if (!st) return;
            if (img.complete && img.naturalWidth) layout(); else img.addEventListener('load', layout);
            img.addEventListener('error', () => { st.outerHTML = `<div class="sig-si-none">${t('Preview unavailable — use Open file')}</div>`; });
            st.addEventListener('wheel', (e) => { e.preventDefault(); if (e.ctrlKey) P.view.s = Math.max(0.3, Math.min(12, P.view.s * Math.pow(1.0015, -e.deltaY))); else { P.view.x -= e.deltaX; P.view.y -= e.deltaY; } layout(); }, {passive: false});
            st.addEventListener('dblclick', () => { P.view = {...P.view, s: P.view.s === 1 ? 2.5 : 1, x: 0, y: 0}; layout(); });
            let drag = null;
            st.addEventListener('pointerdown', (e) => { drag = {x: e.clientX - P.view.x, y: e.clientY - P.view.y}; st.setPointerCapture(e.pointerId); });
            st.addEventListener('pointermove', (e) => { if (drag) { P.view.x = e.clientX - drag.x; P.view.y = e.clientY - drag.y; layout(); } });
            st.addEventListener('pointerup', () => { drag = null; });
        }
        function layout() {
            const st = q('.sig-si-stage'), img = q('.sig-si-stage img'), v = P.view;
            if (!st || !img || !img.naturalWidth) return;
            const rot = v.r % 180 !== 0, nw = rot ? img.naturalHeight : img.naturalWidth, nh = rot ? img.naturalWidth : img.naturalHeight;
            const base = v.mode === 'width' ? st.clientWidth / nw : Math.min(st.clientWidth / nw, st.clientHeight / nh);
            img.style.width = img.naturalWidth * base + 'px'; img.style.height = img.naturalHeight * base + 'px';
            // Fit width opens at the top of the invoice (supplier and number), not its middle.
            if (v.top) { v.y = Math.max(0, (nh * base * v.s - st.clientHeight) / 2); v.top = false; }
            img.style.transform = `translate(${v.x}px,${v.y}px) rotate(${v.r}deg) scale(${v.s})`;
            const mb = q('[data-z="mode"]'); if (mb) mb.textContent = v.mode === 'width' ? t('Fit page') : t('Fit width');
        }
        function zoom(a) {
            const v = P.view;
            if (a === 'in') v.s = Math.min(12, v.s * 1.3); else if (a === 'out') v.s = Math.max(0.3, v.s / 1.3);
            else if (a === 'mode') Object.assign(v, {mode: v.mode === 'width' ? 'page' : 'width', s: 1, x: 0, y: 0, top: v.mode !== 'width'});
            else if (a === 'rot') Object.assign(v, {r: (v.r + 90) % 360, s: 1, x: 0, y: 0});
            layout();
        }

        // ---- review side ----
        const input = (f, label, v, type, cls) => `<div class="${cls || ''}"><label>${label}</label><input class="form-control input-xs" data-f="${f}" type="${type || 'text'}" value="${esc(v == null ? '' : v)}"></div>`;
        const docLink = (doctype, name) => `<a href="/app/${frappe.router.slug(doctype)}/${encodeURIComponent(name)}" target="_blank" rel="noopener">${esc(name)}</a>`;
        const reasonsHtml = (list) => list.map((r) => `<p class="sig-si-reason ${(REASON[r] || [])[1] || ''}">${esc(reasonText(r))}</p>`).join('');
        function shadowHtml(d) {
            if (d.doc.status !== 'New') return '';
            return d.shadow_auto ? `<p class="sig-si-shadow is-ok">${t('Test mode: the small-invoice automation would post this one.')}</p>`
                : `<p class="sig-si-shadow">${t('Not automatic')}: ${esc((d.shadow_reason || '').split(', ').filter(Boolean).map(reasonText).join(' · ') || '—')}</p>`;
        }
        function receiptsHtml(d) {
            const od = d.open_docs || {}, x = d.doc, chosen = new Set(d.receipts);
            const list = (od.receipts || []).slice();
            d.receipts.forEach((n) => { if (!list.some((r) => r.name === n)) list.push({doctype: 'Purchase Receipt', name: n}); });
            const orders = (od.orders || []).map((o) => `<li><label><input type="radio" name="purchase_order" value="${esc(o.name)}" ${o.name === x.purchase_order ? 'checked' : ''}> ${docLink(o.doctype, o.name)}</label>
                <span class="${o.exact ? 'exact' : ''}">${fmtDate(o.date)} · ${money(o.open != null ? o.open : o.total)}${o.exact ? ' ✓' : ''}</span></li>`).join('');
            const receipts = list.map((r) => `<li><label><input type="checkbox" name="receipt" value="${esc(r.name)}" ${chosen.has(r.name) ? 'checked' : ''}> ${docLink('Purchase Receipt', r.name)}</label>
                <span class="${r.exact ? 'exact' : ''}">${fmtDate(r.date)} · ${money(r.open != null ? r.open : r.total)}${r.exact ? ' ✓' : ''}</span></li>`).join('');
            const orderBlock = `<ul class="sig-si-docs">${orders || `<li class="text-muted">${t('None open.')}</li>`}${x.purchase_order ? `<li><label><input type="radio" name="purchase_order" value=""> ${t('No order')}</label></li>` : ''}</ul>`;
            return `<h3>${t('Purchase Receipts to bill')}</h3><ul class="sig-si-docs">${receipts || `<li class="text-muted">${t('None open.')}</li>`}</ul>
                ${d.needs_po ? `<h3>${t('Purchase Order (required above 20,000)')}</h3>${orderBlock}` : (od.orders || []).length || x.purchase_order ? `<details><summary>${t('Purchase Order')}</summary>${orderBlock}</details>` : ''}
                ${(od.invoices || []).length ? `<details><summary>${t('Open invoices of this supplier')} (${od.invoices.length})</summary><ul class="sig-si-docs">${od.invoices.map((i) => `<li>${docLink(i.doctype, i.name)}<span>${money(i.open != null ? i.open : i.total)}</span></li>`).join('')}</ul></details>` : ''}`;
        }
        // Invoice lines: read by OCR, corrected here. Each line is paired with one open receipt line; the draft bills those.
        const rowLabel = (d, r) => `${r.item_code} · ${money(r.pending_qty)} ${r.uom || ''} @ ${money(r.rate)}${d.receipts.length > 1 ? ' · ' + r.parent : ''}`;
        function lineFlag(line, r) {
            if (!r) return `<span class="sig-si-tag">${t('No receipt line')}</span>`;
            const out = [];
            if (Number(line.qty) > Number(r.pending_qty) + 0.001) out.push(`<span class="sig-si-tag is-bad">${t('Qty over')}</span>`);
            if (!Number(r.rate)) out.push(`<span class="sig-si-tag">${t('Receipt has no price')}</span>`);
            else if (Math.abs(Number(line.rate) - Number(r.rate)) > 0.005) out.push(`<span class="sig-si-tag">${((Number(line.rate) - Number(r.rate)) / Number(r.rate) * 100).toFixed(1)}%</span>`);
            return out.join(' ') || `<span class="sig-si-tag is-ok">✓</span>`;
        }
        function linesHtml(d, editable) {
            const lines = editable ? P.lines : d.lines, rows = d.rows, x = d.doc;
            const used = new Set(lines.map((l) => l.pr_detail).filter(Boolean));
            const net = (Number(x.total_amount) || 0) - (Number(x.vat_amount) || 0);
            const sum = lines.reduce((a, l) => a + (Number(l.amount) || 0), 0);
            const num = (i, f, label, v, step) => `<label>${label}<input class="form-control input-xs" type="number" min="0" step="${step}" data-line-f="${f}" data-i="${i}" value="${esc(v == null ? '' : v)}"></label>`;
            const body = lines.map((line, i) => {
                const r = rows.find((row) => row.name === line.pr_detail);
                if (!editable) return `<tr><td>${esc(line.description)}<div class="text-muted">${esc(r ? rowLabel(d, r) : '—')}</div></td><td class="num">${money(line.qty)}</td><td class="num">${money(line.rate)}</td><td class="num">${money(line.amount)}</td><td>${lineFlag(line, r)}</td></tr>`;
                const select = `<select class="form-control input-xs" data-pair="${i}"><option value="">${t('Not on a receipt')}</option>${rows.map((row) =>
                    `<option value="${esc(row.name)}" ${row.name === line.pr_detail ? 'selected' : ''} ${used.has(row.name) && row.name !== line.pr_detail ? 'disabled' : ''}>${esc(rowLabel(d, row))}</option>`).join('')}</select>`;
                return `<div class="sig-si-line"><div class="sig-si-line-head"><b>${i + 1}</b><textarea class="form-control input-xs" rows="2" data-line-f="description" data-i="${i}">${esc(line.description)}</textarea>
                    <button type="button" class="btn btn-default btn-xs" data-line-del="${i}" title="${t('Remove line')}" aria-label="${t('Remove line')}">×</button></div>
                    <div class="sig-si-line-nums">${num(i, 'qty', t('Qty'), line.qty, 'any')}${num(i, 'rate', t('Rate'), line.rate, 'any')}${num(i, 'amount', t('Amount'), line.amount, '0.01')}</div>
                    ${rows.length ? `<div class="sig-si-line-pair">${select}${lineFlag(line, r)}</div>` : ''}</div>`;
            }).join('');
            const left = rows.filter((r) => !used.has(r.name));
            const agree = Math.abs(sum - net) <= 1;
            return `<h3>${t('Invoice lines')} ${d.manual ? `<small>(${t('paired by hand')})</small>` : ''}</h3>
                ${!lines.length ? `<p class="text-muted">${t('No lines were read. Add them from the image, or make the draft from the whole receipt.')}</p>` : ''}
                ${editable ? body : `<table class="sig-si-lines"><thead><tr><th>${t('Line')}</th><th class="num">${t('Qty')}</th><th class="num">${t('Rate')}</th><th class="num">${t('Amount')}</th><th></th></tr></thead><tbody>${body}</tbody></table>`}
                <div class="sig-si-line-foot"><span>${t('Lines total')} <span data-lines-sum class="${agree ? 'exact' : 'sig-si-tag'}">${money(sum)}</span> · ${t('Net')} ${money(net)}</span>
                ${editable ? `<button type="button" class="btn btn-default btn-xs" data-line-add>+ ${t('Add line')}</button>` : ''}</div>
                ${editable && lines.some((l) => !l.pr_detail) && rows.length ? `<p class="text-muted">${t('A line not on a receipt (freight, labour) is left off the draft; add it on the Purchase Invoice form.')}</p>` : ''}
                ${!rows.length && d.receipts.length ? `<p class="text-muted">${t('The chosen receipts have nothing left to bill.')}</p>` : ''}
                ${left.length ? `<details><summary>${t('Receipt lines left to bill later')} (${left.length})</summary><ul class="sig-si-docs">${left.map((r) => `<li><span>${esc(rowLabel(d, r))}</span></li>`).join('')}</ul>
                    ${d.receipts.map((pr) => `<button type="button" class="btn btn-default btn-xs" data-close-receipt="${esc(pr)}">${t('Close')} ${esc(pr)}</button>`).join(' ')}</details>` : ''}`;
        }
        function redrawLines() {
            const host = q('[data-lines]');
            if (host) host.innerHTML = linesHtml(P.d, true);
        }
        function side() {
            const d = P.d, x = d.doc, box = q('.sig-si-side');
            const dups = (d.duplicates || []).map((p) => `<li>${esc(p.kind === 'invoice_in_erp' ? t('Already in ERP') : t('Inbox'))}: ${docLink(p.kind === 'invoice_in_erp' ? 'Purchase Invoice' : 'SIG Supplier Invoice Inbox', p.name)}</li>`).join('');
            const head = `<h3>${t('Invoice')}</h3><p><b>${esc(x.supplier || x.supplier_name_ocr || t('Unknown supplier'))}</b> · ${esc(x.invoice_number || '—')} · ${fmtDate(x.invoice_date)}<br>
                ${t('Net')} ${money((x.total_amount || 0) - (x.vat_amount || 0))} · ${t('VAT')} ${money(x.vat_amount)} · <b>${money(x.total_amount)} SAR</b>
                ${x.po_reference ? `<br>${t('PO / delivery note on invoice')}: ${esc(x.po_reference)}` : ''}</p>`;
            if (x.status !== 'New') {
                const pi = d.purchase_invoice, held = d.reasons.filter((r) => ['price_variance', 'zero_value_receipt'].includes(r));
                const differs = pi && Math.abs((pi.grand_total || 0) - (x.total_amount || 0)) > 0.5;
                box.innerHTML = `${head}<h3>${x.status === 'Submitted' || (pi && pi.docstatus === 1) ? t('Invoice posted') : t('Draft Purchase Invoice')}</h3>
                    <p>${pi ? `${docLink('Purchase Invoice', pi.name)} · ${money(pi.grand_total)} SAR${pi.docstatus === 1 ? ` · ${t('Outstanding')} ${money(pi.outstanding_amount)}` : ''}` : esc(x.purchase_invoice || '')}</p>
                    ${differs ? `<p class="sig-si-reason is-bad">${t('The draft total differs from the invoice total')}: ${money(x.total_amount)} SAR</p>` : ''}
                    ${reasonsHtml(d.reasons)}${linesHtml(d, false)}
                    <div class="sig-si-actions">${pi && pi.docstatus === 0 && d.can_submit ? `<button type="button" class="btn btn-primary btn-sm" data-act="submit" ${differs || (held.length && !d.is_manager) ? 'disabled' : ''}>${t('Submit Purchase Invoice')}</button>` : ''}
                    ${pi && pi.docstatus === 0 ? `<a class="btn btn-default btn-sm" href="/app/purchase-invoice/${encodeURIComponent(pi.name)}" target="_blank" rel="noopener">${t('Open draft')}</a>` : ''}
                    ${d.can_ask_warehouse ? `<button type="button" class="btn btn-default btn-sm" data-act="ask">${t('Ask warehouse')}</button>` : ''}</div>
                    ${held.length && !d.is_manager ? `<p class="text-muted">${t('An Accounts Manager submits this invoice.')}</p>` : ''}
                    ${pi && pi.docstatus === 1 && opts.movement ? `<p class="text-muted">${t('Posted. Use it as the payment reference above, then create the payment draft.')}</p>` : ''}<div class="sig-si-msg"></div>`;
                return;
            }
            const cand = (d.supplier_candidates || []).map((c) => `<button type="button" class="btn btn-default btn-xs" data-cand="${esc(c.name)}">${esc(c.name)} (${c.why === 'vat' ? t('VAT number') : t('name')})</button>`).join(' ');
            const bank = (d.bank || []).map((b) => `<li><label><input type="radio" name="bank" value="${esc(b.name)}" ${b.name === x.bank_movement ? 'checked' : ''}>
                ${docLink('SNB Movement Review', b.name)}</label><span class="${b.rank === 2 ? 'exact' : ''}">${fmtDate(b.event_date)} · ${money(Math.abs(b.amount))}${b.erp_document ? ' · ' + esc(b.erp_document) : ''}</span></li>`).join('');
            P.lines = d.lines.map((l) => ({...l}));
            P.manual = false;
            box.innerHTML = `${shadowHtml(d)}${reasonsHtml(d.reasons)}${dups ? `<ul class="sig-si-docs">${dups}</ul>` : ''}
                <h3>${t('Invoice')}</h3><div class="sig-si-grid">
                <div class="full"><label>${t('Supplier')}</label><div data-supplier></div><small class="text-muted">${t('Read as')}: ${esc(x.supplier_name_ocr || '—')}</small>${cand ? `<div>${cand}</div>` : ''}</div>
                ${input('invoice_number', t('Invoice number'), x.invoice_number)}${input('invoice_date', t('Invoice date'), x.invoice_date, 'date')}
                ${input('supplier_vat_number', t('Supplier VAT number'), x.supplier_vat_number, 'text', 'full')}
                ${input('vat_amount', t('VAT'), x.vat_amount, 'number')}${input('total_amount', t('Total'), x.total_amount, 'number')}</div>
                ${x.po_reference ? `<p class="text-muted">${t('PO / delivery note on invoice')}: ${esc(x.po_reference)}</p>` : ''}
                ${x.supplier ? receiptsHtml(d) : ''}<div data-lines></div>
                ${bank && !opts.movement ? `<h3>${t('Bank payment found')}</h3><ul class="sig-si-docs">${bank}</ul>` : ''}
                <div class="sig-si-actions"><button type="button" class="btn btn-primary btn-sm" data-act="draft">${t('Make draft Purchase Invoice')}</button>
                <button type="button" class="btn btn-default btn-sm" data-act="save">${t('Save')}</button>
                <button type="button" class="btn btn-default btn-sm" data-act="service">${t('Service invoice')}</button>
                <button type="button" class="btn btn-default btn-sm" data-act="link">${t('Link existing invoice')}</button>
                ${d.can_ask_warehouse ? `<button type="button" class="btn btn-default btn-sm" data-act="ask">${t('Ask warehouse')}</button>` : ''}
                <button type="button" class="btn btn-default btn-sm" data-act="reject">${t('Reject')}</button></div><div class="sig-si-msg"></div>`;
            const supplier = frappe.ui.form.make_control({parent: box.querySelector('[data-supplier]'), df: {fieldtype: 'Link', options: 'Supplier', fieldname: 'supplier',
                change: () => { if ((supplier.get_value() || null) !== (x.supplier || null)) persist({receipts: [], purchase_order: ''}); }}, render_input: true});
            supplier.set_value(x.supplier || '');
            box.querySelectorAll('[data-cand]').forEach((b) => b.addEventListener('click', () => supplier.set_value(b.dataset.cand)));
            box.querySelectorAll('input[name="receipt"], input[name="purchase_order"]').forEach((i) => i.addEventListener('change', () => persist()));
            redrawLines();
            box.querySelectorAll('input[name="bank"]').forEach((r) => r.addEventListener('change', () => call('pick_bank_line', {name: x.name, expected_modified: x.modified, movement: r.value}).then(() => load())));
        }
        $(el).on('input', '[data-line-f]', function () {
            const line = P.lines[Number(this.dataset.i)], f = this.dataset.lineF;
            if (!line) return;
            line[f] = f === 'description' ? this.value : this.value === '' ? null : Number(this.value);
            if ((f === 'qty' || f === 'rate') && line.qty && line.rate) {
                line.amount = Math.round(line.qty * line.rate * 100) / 100;
                const a = el.querySelector(`[data-line-f="amount"][data-i="${this.dataset.i}"]`); if (a) a.value = line.amount;
            }
            const sum = P.lines.reduce((acc, l) => acc + (Number(l.amount) || 0), 0), out = q('[data-lines-sum]');
            if (out) out.textContent = money(sum);
        });
        $(el).on('change', '[data-pair]', function () {
            P.lines[Number(this.dataset.pair)].pr_detail = this.value || null;
            P.manual = true;
            persist(null, true);
        });
        $(el).on('click', '[data-line-add]', () => { P.lines.push({description: '', qty: null, uom: '', rate: null, amount: null, pr_detail: null}); redrawLines(); });
        $(el).on('click', '[data-line-del]', function () { P.lines.splice(Number(this.dataset.lineDel), 1); redrawLines(); });
        function values(extra) {
            const v = {}, x = P.d.doc;
            el.querySelectorAll('[data-f]').forEach((i) => { v[i.dataset.f] = i.value; });
            const sup = el.querySelector('[data-supplier] input'); v.supplier = sup ? sup.value : x.supplier;
            if (x.supplier) {
                v.receipts = [...el.querySelectorAll('input[name="receipt"]:checked')].map((i) => i.value);
                const po = el.querySelector('input[name="purchase_order"]:checked'); v.purchase_order = po ? po.value : (x.purchase_order || '');
            }
            if (x.status === 'New') { v.lines = P.lines; v.manual = P.manual ? 1 : 0; }
            return Object.assign(v, extra || {});
        }
        const msg = (html) => { const m = q('.sig-si-msg'); if (m) m.innerHTML = html; };
        async function persist(extra, quiet) {
            try {
                P.d = await call('save_match', {name: P.d.doc.name, expected_modified: P.d.doc.modified, values: JSON.stringify(values(extra))});
                if (!quiet) frappe.show_alert({message: t('Saved'), indicator: 'green'});
                side(); changed('saved');
            } catch (e) { load(); }
        }
        const ask = (fields, title, fn) => frappe.prompt(fields, fn, title);
        async function act(a) {
            const x = P.d.doc, base = {name: x.name, expected_modified: x.modified};
            const after = (kind, r) => load().then(() => changed(kind, r));
            try {
                if (a === 'save') await persist();
                else if (a === 'draft') {
                    const r = await call('create_draft', {...base, values: JSON.stringify(values()), movement: opts.movement || ''});
                    frappe.show_alert({message: `${t('Draft made')}: ${r.purchase_invoice}`, indicator: r.agrees ? 'green' : 'orange'});
                    after('draft', r);
                } else if (a === 'service') {
                    ask({fieldname: 'item', fieldtype: 'Link', options: 'Item', label: t('Service item'), reqd: 1, get_query: () => ({filters: {is_stock_item: 0, disabled: 0}})}, t('Service invoice'),
                        (v) => call('create_service_draft', {...base, item_code: v.item, values: JSON.stringify(values()), movement: opts.movement || ''}).then((r) => after('draft', r)));
                } else if (a === 'submit') {
                    const pi = P.d.purchase_invoice;
                    frappe.confirm(t('Submit {0} for {1} SAR?').replace('{0}', esc(pi.name)).replace('{1}', money(pi.grand_total)),
                        () => call('submit_invoice', {...base, movement: opts.movement || ''}).then((r) => { frappe.show_alert({message: t('Invoice posted'), indicator: 'green'}); after('submitted', r); }));
                } else if (a === 'link') {
                    ask({fieldname: 'pi', fieldtype: 'Link', options: 'Purchase Invoice', label: t('Purchase Invoice'), reqd: 1}, t('Link existing invoice'),
                        (v) => call('link_existing', {...base, purchase_invoice: v.pi, movement: opts.movement || ''}).then((r) => after('linked', r)));
                } else if (a === 'ask') {
                    ask({fieldname: 'message', fieldtype: 'Small Text', label: t('Question for the warehouse'), reqd: 1}, t('Ask warehouse'),
                        (v) => call('ask_warehouse', {...base, message: v.message}).then(() => { frappe.show_alert({message: t('Sent to the warehouse'), indicator: 'green'}); after('asked'); }));
                } else if (a === 'reject') {
                    ask([{fieldname: 'status', fieldtype: 'Select', options: 'Rejected\nNot an Invoice', default: 'Rejected', label: t('Status')},
                        {fieldname: 'notes', fieldtype: 'Small Text', label: t('Reason')}], t('Reject'),
                        (v) => call('reject', {...base, status: v.status, notes: v.notes}).then((r) => changed('rejected', r)));
                }
            } catch (e) { msg(''); }
        }
        $(el).on('click', '[data-act]', function () { act(this.dataset.act); });
        $(el).on('click', '[data-z]', function () { zoom(this.dataset.z); });
        $(el).on('click', '[data-page]', function () { P.page = Number(this.dataset.page); viewer(); });
        $(el).on('click', '[data-archive]', async function () {
            this.disabled = true;
            try { await call('archive_now', {name: opts.name}); frappe.show_alert({message: t('Archived'), indicator: 'green'}); }
            catch (e) { /* the server message is shown; the failure is saved on the record */ }
            if (P.alive) load(true);
        });
        $(el).on('click', '[data-close-receipt]', function () {
            const pr = this.dataset.closeReceipt, x = P.d.doc;
            ask({fieldname: 'reason', fieldtype: 'Small Text', label: t('Why will the rest never be billed?'), reqd: 1}, `${t('Close')} ${pr}`,
                (v) => call('close_receipt', {name: x.name, expected_modified: x.modified, purchase_receipt: pr, reason: v.reason}).then(() => load().then(() => changed('closed'))));
        });
        const onResize = () => layout();
        window.addEventListener('resize', onResize);
        load(true);
        return {name: opts.name, zoom, reload: () => load(), destroy() { P.alive = false; if (P.blob) URL.revokeObjectURL(P.blob); $(el).off(); window.removeEventListener('resize', onResize); el.innerHTML = ''; }};
    }

    window.sig_invoice_panel = {mount, REASON, BLOCKING, reasonText, call};
})();
