/* Display receipt evidence using the same access checks as PC review. */
frappe.ui.form.on('Journal Entry', {
    refresh(frm) {
        if (frm._pc_receipt_url) URL.revokeObjectURL(frm._pc_receipt_url);
        frm._pc_receipt_url = null;
        frm._pc_receipt_panel?.remove();
        if (frm.is_new()) return;
        if (!frm.doc.custom_pc_receipt && !frm.doc.custom_pc_clearance_source && !frm.doc.custom_pc_clearance) return;
        const accounts = frm.fields_dict.accounts?.$wrapper;
        if (!accounts?.length) return;

        const panel = $('<div class="sig-pc-journal-receipt" style="margin: 0 0 16px; padding: 14px 15px; border: 1px solid var(--border-color); border-radius: 8px;"></div>');
        const button = $('<button type="button" class="btn btn-default btn-sm"></button>').text(__('View receipt'));
        const title = $('<strong style="margin-right: 12px;"></strong>').text(__('Petty Cash Receipt'));
        const body = $('<div style="margin-top: 12px;"></div>').hide();
        panel.append(title, button, body);
        accounts.before(panel);
        frm._pc_receipt_panel = panel;

        const showReceipt = async () => {
            if (frm._pc_receipt_url) {
                body.toggle();
                button.text(body.is(':visible') ? __('Hide receipt') : __('View receipt'));
                return;
            }
            const journal = frm.doc.name;
            button.prop('disabled', true);
            body.show().text(__('Loading receipt…'));
            try {
                const response = await frappe.call({
                    method: 'sig_warehouse.sig_warehouse.pc_journal.journal_receipt_media',
                    args: {journal_name: journal},
                });
                if (frm.doc.name !== journal || frm._pc_receipt_panel?.[0] !== panel[0]) return;
                const result = response.message || {};
                if (result.status !== 'available' || !['image/jpeg', 'image/png', 'application/pdf'].includes(result.mime_type) || !/^[A-Za-z0-9+/=]+$/.test(result.data || '')) {
                    body.text(__('Receipt preview is unavailable.'));
                    return;
                }
                const bytes = Uint8Array.from(atob(result.data), c => c.charCodeAt(0));
                frm._pc_receipt_url = URL.createObjectURL(new Blob([bytes], {type: result.mime_type}));
                const open = $('<a target="_blank" rel="noopener" class="btn btn-default btn-sm" style="margin-bottom: 8px;"></a>')
                    .attr('href', frm._pc_receipt_url).text(__('Open full size'));
                const viewer = result.mime_type === 'application/pdf'
                    ? $('<iframe title="Receipt" style="width:100%;height:75vh;border:0;"></iframe>').attr('src', frm._pc_receipt_url)
                    : $('<img alt="Receipt" style="display:block;max-width:100%;max-height:75vh;object-fit:contain;">').attr('src', frm._pc_receipt_url);
                body.empty().append(open);
                if (result.mime_type !== 'application/pdf') {
                    let zoom = 100;
                    let rotation = 0;
                    const controls = $('<div style="display:flex;gap:6px;margin-bottom:8px;"></div>');
                    const addControl = (label, action) => {
                        $('<button type="button" class="btn btn-default btn-sm"></button>')
                            .text(label).on('click', action).appendTo(controls);
                    };
                    const update = () => viewer.css({maxWidth: 'none', maxHeight: 'none', width: `${zoom}%`, transform: `rotate(${rotation}deg)`, transformOrigin: 'center'});
                    addControl(__('Zoom in'), () => { zoom = Math.min(zoom + 25, 300); update(); });
                    addControl(__('Zoom out'), () => { zoom = Math.max(zoom - 25, 50); update(); });
                    addControl(__('Rotate'), () => { rotation = (rotation + 90) % 360; update(); });
                    body.append(controls, $('<div style="max-height:75vh;overflow:auto;"></div>').append(viewer));
                } else {
                    body.append(viewer);
                }
                button.text(__('Hide receipt'));
            } catch (error) {
                body.text(__('Receipt preview could not be loaded. Check receipt access and availability.'));
            } finally {
                button.prop('disabled', false);
            }
        };
        button.on('click', showReceipt);
        if (frm.doc.custom_pc_receipt) void showReceipt();
    },
});
