frappe.pages['project-progress'].on_page_load = function (wrapper) {
    const page = frappe.ui.make_app_page({parent: wrapper, title: __('Project Progress'), single_column: true});
    const root = $('<div class="sig-pp-page"></div>').appendTo(page.main);
    const state = {project: '', view: 'current', search: '', selected: null, payload: null, events: []};
    const esc = (value) => frappe.utils.escape_html(value == null ? '' : String(value));  // keep 0 visible
    const date = (value) => value ? frappe.datetime.str_to_user(String(value).slice(0, 19)) : '—';
    const dayMonth = (value) => { const d = String(value || '').slice(0, 10).split('-'); return d.length === 3 ? `${d[2]}-${d[1]}` : '—'; };
    const today = frappe.datetime.get_today();
    // Short column heads for the 11 evidence items; the full label is in the tooltip and the side panel.
    const SHORT = {'Mapping': __('Map', null, 'SIG pages'), 'BOQ': __('BOQ', null, 'SIG pages'), 'Plan document': __('Plan', null, 'SIG pages'), 'TCN': __('TCN', null, 'SIG pages'), 'MIR': __('MIR', null, 'SIG pages'), 'Visit': __('Visit', null, 'SIG pages'),
        'Tags': __('Tags', null, 'SIG pages'), 'Photos': __('Photo', null, 'SIG pages'), 'Warranty': __('Warr.'), 'Handover document': __('H/O'), 'As-built BOQ': __('As-blt')};
    const isReview = (r) => r.resolution_state === 'AMBIGUOUS' || String(r.cycle_flags || '').includes('AMBIGUOUS');

    function shell() {
        root.html(`<div class="sig-pp-toolbar">
            <select class="sig-pp-project form-control" aria-label="${__('Project', null, 'SIG pages')}"><option value="">${__('All projects')}</option></select>
            <select class="sig-pp-view form-control" aria-label="${__('View', null, 'SIG pages')}">
                <option value="current">${__('Current work')}</option><option value="followup">${__('Follow-up due')}</option>
                <option value="blockers">${__('Reported blockers')}</option><option value="review">${__('Needs review')}</option><option value="history">${__('History', null, 'SIG pages')}</option>
            </select>
            <input class="sig-pp-search form-control" placeholder="${__('Search site, PO or WO')}" aria-label="${__('Site or reference')}">
            <span class="sig-pp-summary"></span>
            <button type="button" class="btn btn-default btn-sm sig-pp-insights">${__('Open Ops KPIs')}</button>
        </div><div class="sig-pp-notice"></div><div class="sig-pp-main"><div class="sig-pp-table-wrap"></div><aside class="sig-pp-detail"></aside></div>`);
        root.find('.sig-pp-project').on('change', function () { state.project = this.value; load(); });
        root.find('.sig-pp-view').on('change', function () { state.view = this.value; load(); });
        root.find('.sig-pp-search').on('input', frappe.utils.debounce(function () { state.search = this.value; load(); }, 250));
        root.find('.sig-pp-insights').on('click', function () { window.open('/insights/dashboard/dh657cqj78', '_blank', 'noopener'); });
    }

    function renderFilters() {
        const sel = root.find('.sig-pp-project').empty().append(`<option value="">${__('All projects')}</option>`);
        (state.payload.projects || []).forEach((p) => sel.append($('<option></option>').val(p).text(p)));
        sel.val(state.project); root.find('.sig-pp-view').val(state.view); root.find('.sig-pp-search').val(state.search);
    }

    function renderSummary() {
        const s = state.payload.summary || {};
        const chip = (view, count, label) => `<button type="button" class="sig-pp-stat" data-view="${view}" aria-pressed="${state.view === view}"><b>${esc(count)}</b> ${label}</button>`;
        root.find('.sig-pp-summary').html(`<span class="sig-pp-count">${__('{0} rows · {1} sites', [`<b>${esc(s.scopes)}</b>`, `<b>${esc(s.sites)}</b>`])}</span>` +
            chip('followup', s.due, __('follow-ups due')) + chip('blockers', s.blockers, __('blockers', null, 'SIG pages')) + chip('review', s.reviews, __('review', null, 'SIG pages')));
        root.find('.sig-pp-stat').on('click', function () { state.view = state.view === this.dataset.view ? 'current' : this.dataset.view; load(); });
        const p = state.payload;
        root.find('.sig-pp-notice').html(p.truncated ? `<div class="sig-pp-cap">${__('Showing the first {0} of {1} cycles. Narrow by project or search to see the rest.', [esc((p.rows || []).length), esc(p.total)])}</div>` : '');
    }

    function flags(r) {
        const overdue = r.todo && r.todo.date && r.todo.date < today;
        return (r.todo ? `<span class="sig-pp-flag ${overdue ? 'red' : ''}" title="${esc(r.todo.description)} · ${__('Due', null, 'SIG pages')} ${esc(date(r.todo.date))}">${overdue ? __('Overdue', null, 'SIG pages') : __('ToDo', null, 'SIG pages')}</span>` : '') +
            (r.delay_reason ? `<span class="sig-pp-flag" title="${esc(r.delay_reason)}">${__('Blocked', null, 'SIG pages')}</span>` : '') +
            (isReview(r) ? `<span class="sig-pp-flag">${__('Review', null, 'SIG pages')}</span>` : '') +
            (r.comment_count ? `<span class="sig-pp-flag">${esc(r.comment_count)} ${__('updates', null, 'SIG pages')}</span>` : '');
    }

    function renderTable() {
        const rows = state.payload.rows || [];
        const labels = rows.length ? rows[0].activities.map((a) => a.label) : Object.keys(SHORT);
        const body = rows.map((r) => `<tr tabindex="0" data-cycle="${esc(r.name)}" class="${state.selected === r.name ? 'sig-selected' : ''}">
            <td class="sig-pp-l"><b>${esc(r.site)}</b>${flags(r)}<br><span class="sig-pp-muted">${esc(r.project)}</span></td>
            <td class="sig-pp-l" title="${esc(r.basis)}">${esc(r.position)}</td>` +
            (r.activities || []).map((a) => a.state === 'Recorded'
                ? `<td title="${esc(a.label)}: ${esc(date(a.at))}"><span class="sig-pp-on">${esc(dayMonth(a.at))}</span></td>`
                : `<td title="${esc(a.label)}: ${__('not recorded')}"><span class="sig-pp-off" aria-label="${esc(a.label)} ${__('not recorded')}">–</span></td>`).join('') + '</tr>').join('');
        root.find('.sig-pp-table-wrap').html(`<table class="sig-pp-grid"><colgroup><col class="sig-pp-col-site"><col class="sig-pp-col-pos">${'<col>'.repeat(labels.length)}</colgroup>
            <thead><tr><th class="sig-pp-l" scope="col">${__('Site / project')}</th><th class="sig-pp-l" scope="col">${__('Position', null, 'SIG pages')}</th>${labels.map((l) => `<th scope="col" title="${esc(__(l, null, 'SIG pages'))}">${esc(SHORT[l] || __(l, null, 'SIG pages'))}</th>`).join('')}</tr></thead>
            <tbody>${body || `<tr><td colspan="${labels.length + 2}" class="text-muted text-center">${__('No cycles match these filters.')}</td></tr>`}</tbody></table>`);
        root.find('tbody tr[data-cycle]').each(function () {
            const pick = () => { state.selected = this.dataset.cycle; state.events = []; root.find('tbody tr.sig-selected').removeClass('sig-selected'); $(this).addClass('sig-selected'); renderDetail(); loadEvents(); };
            $(this).on('click', pick).on('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(); } });
        });
    }

    function renderDetail() {
        const row = (state.payload.rows || []).find((r) => r.name === state.selected);
        if (!row) { root.find('.sig-pp-detail').html(`<div class="sig-pp-detail-body text-muted">${__('Select a row to see updates and evidence.')}</div>`); return; }
        const comments = (row.comments || []).length ? row.comments.map((comment) => `<div class="sig-pp-comment"><div>${esc(comment.content)}</div><div class="sig-pp-comment-meta">${esc(comment.owner)} · ${esc(date(comment.creation))}</div></div>`).join('') : `<div class="sig-pp-muted">${__('No human updates yet. Add the first update below.')}</div>`;
        const events = (state.events || []).map((e) => `<div class="sig-pp-event"><span class="sig-pp-event-dot"></span><div><strong>${esc(e.code)}</strong><div class="sig-pp-meta">${esc(date(e.occurred_at))}</div></div></div>`).join('');
        const todo = row.todo ? `<div class="sig-pp-note"><div class="sig-pp-note-label">${__('Next follow-up')}</div>${esc(row.todo.description)}<div class="sig-pp-meta">${__('Due', null, 'SIG pages')} ${esc(date(row.todo.date))}</div></div>` : `<div class="sig-pp-muted sig-pp-gap">${__('No open ToDo')}</div>`;
        const evidence = (row.activities || []).map((a) => `<span>${esc(__(a.label, null, 'SIG pages'))}</span><span class="${a.state === 'Recorded' ? 'sig-pp-good' : 'sig-pp-muted'}">${a.state === 'Recorded' ? esc(date(a.at)) : __('not recorded')}</span>`).join('');
        root.find('.sig-pp-detail').html(`<div class="sig-pp-detail-head"><h3>${esc(row.site)}</h3><div class="sig-pp-muted">${esc(row.project)} · ${esc(row.position)} · ${esc(row.basis)}</div></div><div class="sig-pp-detail-body">${todo}
            <div class="sig-pp-note"><div class="sig-pp-note-label">${__('Updates', null, 'SIG pages')}</div><div class="sig-pp-comment-list">${comments}</div></div>
            <textarea class="sig-pp-update form-control" placeholder="${__('Add an update for this site…')}" aria-label="${__('Add an update for this site…')}"></textarea><button class="btn btn-primary btn-sm sig-pp-add-update">${__('Update', null, 'SIG pages')}</button>
            <div class="sig-pp-all">${evidence}</div>
            <div class="sig-pp-evidence"><h4>${__('EVIDENCE HISTORY')}</h4>${events || `<div class="sig-pp-muted">${__('No evidence events returned.')}</div>`}</div><div class="sig-pp-muted" style="margin-top:10px">${row.wo && row.po ? __('WO / PO reference available in record') : __('WO is hidden: this scope is unambiguous')}</div></div>`);
        root.find('.sig-pp-add-update').on('click', function () { const btn = $(this); const content = root.find('.sig-pp-update').val().trim(); if (!content) { frappe.msgprint(__('Write an update first.')); return; } btn.prop('disabled', true); frappe.call({method: 'sig_warehouse.sig_warehouse.project_progress.add_comment', args: {cycle: row.name, content: content}}).then(() => { frappe.show_alert({message: __('Update added'), indicator: 'green'}); state.selected = row.name; load(); }).always(() => btn.prop('disabled', false)); });
    }

    function loadEvents() { if (!state.selected) return; const cycle = state.selected; frappe.call({method: 'sig_warehouse.sig_warehouse.project_progress.get_events', args: {cycle}}).then((r) => { if (r.message && state.selected === cycle) { state.events = r.message; renderDetail(); } }); }
    function load() { frappe.call({method: 'sig_warehouse.sig_warehouse.project_progress.get_progress', args: {project: state.project, view: state.view, search: state.search}}).then((r) => { state.payload = r.message || {rows: [], projects: [], summary: {}}; if (!state.selected || !(state.payload.rows || []).some((x) => x.name === state.selected)) state.selected = (state.payload.rows || [])[0]?.name || null; renderFilters(); renderSummary(); renderTable(); renderDetail(); if (state.selected) loadEvents(); }); }
    shell(); load();
};
