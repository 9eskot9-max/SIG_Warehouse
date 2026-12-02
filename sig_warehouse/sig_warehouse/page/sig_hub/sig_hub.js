// The home page uses the same role-filtered Page list as the existing SIG Hub.
frappe.pages['sig-hub'].on_page_load = function (wrapper) {
    const page = frappe.ui.make_app_page({ parent: wrapper, title: '', single_column: true });
    $(wrapper).find('.page-head').hide();
    const root = $('<main class="sig-hub"></main>').appendTo(page.main);
    const hero = $('<header class="sig-hub-head"><div class="sig-hub-kicker"></div><h1></h1><p></p></header>').appendTo(root);
    hero.find('.sig-hub-kicker').text(__('Your personal workspace'));
    const firstName = String(frappe.session.user_fullname || '').trim().split(/\s+/)[0];
    hero.find('h1').text(firstName && frappe.session.user !== 'Administrator' ? __('Welcome, {0}', [firstName]) : __('My Page'));
    hero.find('p').text(__('See your assigned work and what needs your attention.'));
    root.attr('dir', String(frappe.boot?.lang || '').toLowerCase().startsWith('ar') ? 'rtl' : 'ltr');
    const dashboard = $('<div class="sig-hub-dashboard"><div class="sig-hub-main"></div><div class="sig-hub-side"></div></div>').appendTo(root);
    const main = dashboard.find('.sig-hub-main');
    const side = dashboard.find('.sig-hub-side');
    const attention = $('<section class="sig-hub-section"><h2></h2><div class="sig-hub-panel sig-hub-attention" aria-live="polite"></div></section>').appendTo(main);
    attention.find('h2').text(__('Needs my attention'));
    const tasksSection = $('<section class="sig-hub-section"><h2></h2><div class="sig-hub-tasks" aria-live="polite"></div></section>').appendTo(main);
    tasksSection.find('h2').text(__('My work'));
    if (frappe.model.can_create('ToDo')) {
        $('<button type="button" class="sig-hub-add"></button>').text(__('Add a task')).appendTo(tasksSection.find('h2'))
            .on('click', () => frappe.new_doc('ToDo', { allocated_to: frappe.session.user }));
    }
    const tasks = tasksSection.find('.sig-hub-tasks').text(__('Loading...'));
    const attendance = $('<section class="sig-hub-section"><h2></h2><div class="sig-hub-panel"></div></section>').appendTo(side);
    attendance.find('h2').text(__('My attendance'));
    const requests = $('<section class="sig-hub-section"><h2></h2><div class="sig-hub-panel"></div></section>').appendTo(side);
    requests.find('h2').text(__('My requests'));
    const details = $('<section class="sig-hub-section"><h2></h2><div class="sig-hub-panel"></div></section>').appendTo(side);
    details.find('h2').text(__('My details and documents'));

    function message(section, value) {
        section.find('.sig-hub-panel').empty().append($('<p class="sig-hub-message"></p>').text(value));
    }

    function button(section, label, callback) {
        return $('<button type="button" class="sig-hub-link"></button>').text(label).appendTo(section.find('.sig-hub-panel')).on('click', callback);
    }

    function openList(doctype, employee) {
        frappe.route_options = { employee };
        frappe.set_route('List', doctype);
    }

    function loadPersonal() {
        [attendance, requests, details].forEach((section) => message(section, __('Loading...')));
        if (!frappe.model.can_read('Employee')) {
            [attendance, requests, details].forEach((section) => message(section, __('Employee information is unavailable for your role.')));
            return Promise.resolve([]);
        }
        return frappe.call({
            method: 'frappe.client.get_value',
            args: {
                doctype: 'Employee',
                filters: { user_id: frappe.session.user, status: 'Active' },
                fieldname: ['name', 'employee_name', 'custom_iqama_expiry_date', 'custom_passport_expiry_date', 'custom_work_permit_expiry']
            }
        }).then((response) => {
            const employee = response.message;
            if (!employee || !employee.name) {
                [attendance, requests, details].forEach((section) => message(section, __('No active employee record is linked to this login.')));
                return [];
            }
            const employeeName = employee.name;
            const documents = [
                [__('Iqama'), employee.custom_iqama_expiry_date],
                [__('Passport'), employee.custom_passport_expiry_date],
                [__('Work permit'), employee.custom_work_permit_expiry]
            ];
            const renewals = documents
                .filter(([, date]) => date && frappe.datetime.get_day_diff(date, frappe.datetime.get_today()) <= 30)
                .map(([name, date]) => ({
                    label: __('{0} renewal due', [name]), detail: frappe.datetime.str_to_user(date), tone: 'bad',
                    open: () => frappe.set_route('Form', 'Employee', employeeName)
                }));
            details.find('.sig-hub-panel').empty();
            documents.forEach(([name, date]) => {
                const row = $('<div class="sig-hub-personal-row"></div>').appendTo(details.find('.sig-hub-panel'));
                $('<span></span>').text(name).appendTo(row);
                $('<span></span>').text(date ? frappe.datetime.str_to_user(date) : __('Not recorded')).appendTo(row);
            });
            button(details, __('My employee record'), () => frappe.set_route('Form', 'Employee', employeeName));

            function correctAttendance(date) {
                const values = {
                    employee: employeeName,
                    subject: __('Attendance correction'),
                    raised_via: 'Manual'
                };
                if (date) values.details = __('Attendance date: {0}', [frappe.datetime.str_to_user(date)]);
                frappe.new_doc('SIG HR Ticket', values);
            }

            if (frappe.model.can_read('Employee Checkin')) {
                frappe.call({
                    method: 'frappe.client.get_list',
                    args: { doctype: 'Employee Checkin', filters: { employee: employeeName }, fields: ['name', 'time', 'log_type'], order_by: 'time desc', limit_page_length: 20 }
                }).then((result) => {
                    const panel = attendance.find('.sig-hub-panel').empty();
                    const rows = result.message || [];
                    if (!rows.length) panel.append($('<p class="sig-hub-message"></p>').text(__('No check-ins found.')));
                    const grouped = new Map();
                    rows.forEach((item) => {
                        if (!item.time) return;
                        const parts = item.time.split(' ');
                        const date = parts[0];
                        const group = grouped.get(date) || { in: [], out: [], other: [] };
                        const type = String(item.log_type || '').toUpperCase();
                        const key = type === 'IN' ? 'in' : type === 'OUT' ? 'out' : 'other';
                        group[key].push(String(parts[1] || '').slice(0, 5) || '—');
                        grouped.set(date, group);
                    });
                    if (grouped.size) {
                        const table = $('<table class="sig-hub-attendance"><thead><tr></tr></thead><tbody></tbody></table>').appendTo(panel);
                        [__('Date'), __('IN'), __('OUT'), ''].forEach((label) => $('<th scope="col"></th>').text(label).appendTo(table.find('tr')));
                        [...grouped.entries()].slice(0, 5).forEach(([date, punches]) => {
                            const row = $('<tr></tr>').appendTo(table.find('tbody'));
                            [frappe.datetime.str_to_user(date), punches.in.join(', ') || '—', punches.out.join(', ') || '—']
                                .forEach((value) => $('<td></td>').text(value).appendTo(row));
                            if (frappe.model.can_create('SIG HR Ticket')) {
                                const cell = $('<td></td>').appendTo(row);
                                $('<button type="button" class="sig-hub-link"></button>').text(__('Report issue')).appendTo(cell)
                                    .on('click', () => correctAttendance(date));
                            } else {
                                $('<td></td>').appendTo(row);
                            }
                        });
                        if ([...grouped.values()].some((punches) => punches.other.length)) {
                            panel.append($('<p class="sig-hub-message"></p>').text(__('Some check-ins have no IN or OUT type. Open My check-ins to review them.')));
                        }
                    }
                    button(attendance, __('My check-ins'), () => openList('Employee Checkin', employeeName));
                    if (frappe.model.can_create('SIG HR Ticket')) {
                        button(attendance, __('Report a missing or incorrect punch'), () => correctAttendance());
                    }
                }).catch(() => message(attendance, __('Check-ins could not be loaded.')));
            } else {
                message(attendance, __('Check-ins are unavailable for your role.'));
            }

            const requestPanel = requests.find('.sig-hub-panel').empty();
            if (frappe.model.can_create('SIG HR Ticket')) {
                button(requests, __('Ask HR'), () => frappe.new_doc('SIG HR Ticket', { employee: employeeName, raised_via: 'Manual' }));
            }
            if (frappe.model.can_read('SIG HR Ticket')) {
                frappe.call({
                    method: 'frappe.client.get_list',
                    args: { doctype: 'SIG HR Ticket', filters: { employee: employeeName }, fields: ['name', 'subject', 'status'], order_by: 'modified desc', limit_page_length: 5 }
                }).then((result) => {
                    const rows = result.message || [];
                    if (!rows.length) requestPanel.append($('<p class="sig-hub-message"></p>').text(__('No HR requests found.')));
                    rows.forEach((item) => {
                        const row = $('<div class="sig-hub-personal-row"></div>').appendTo(requestPanel);
                        $('<button type="button" class="sig-hub-link"></button>').text(item.subject || item.name).appendTo(row)
                            .on('click', () => frappe.set_route('Form', 'SIG HR Ticket', item.name));
                        $('<span></span>').text(__(item.status || '')).appendTo(row);
                    });
                    button(requests, __('My HR tickets'), () => openList('SIG HR Ticket', employeeName));
                }).catch(() => requestPanel.append($('<p class="sig-hub-message"></p>').text(__('HR requests could not be loaded.'))));
            } else if (!requestPanel.children().length) {
                message(requests, __('HR requests are unavailable for your role.'));
            }
            return renewals;
        }).catch(() => {
            [attendance, requests, details].forEach((section) => message(section, __('Employee information could not be loaded.')));
            return [];
        });
    }

    const benchSection = $('<section class="sig-hub-section"><h2></h2><div class="sig-hub-grid"></div></section>').appendTo(root);
    benchSection.find('h2').text(__('Workbenches'));
    const grid = benchSection.find('.sig-hub-grid').text(__('Loading...'));
    const moreSection = $('<section class="sig-hub-section"><h2></h2><div class="sig-hub-groups"></div></section>').appendTo(root);
    moreSection.find('h2').text(__('Other available SIG tools'));
    const more = moreSection.find('.sig-hub-groups');
    function groupGrid(title) {
        const block = $('<div class="sig-hub-group"><h3></h3><div class="sig-hub-grid"></div></div>').appendTo(more);
        block.find('h3').text(__(title, null, 'SIG pages'));
        return block.find('.sig-hub-grid');
    }
    const targets = [
        ['Operations', 'operations-workbench'],
        ['Finance', 'finance-workbench'],
        ['HR', 'hr-workbench'],
        ['Warehouse', 'warehouse-workspace'],
        ['Petty Cash', 'pc-invoice-review']
    ];
    function card(label, description, route, target = grid) {
        const link = $('<a class="sig-hub-card" href="#"><strong></strong><span></span></a>').appendTo(target);
        link.find('strong').text(__(label));
        link.find('span').text(__(description));
        link.on('click', (e) => { e.preventDefault(); frappe.set_route(route); });
    }
    const cardsReady = frappe.call({ method: 'sig_warehouse.sig_warehouse.hub.get_cards' }).then((r) => (r && r.message) || []);
    cardsReady.then((loaded) => {
        grid.empty();
        const groups = loaded.map((group) => ({ ...group, cards: [...(group.cards || [])] }));
        const all = groups.flatMap((group) => group.cards || []);
        targets.forEach(([label, name]) => {
            const entry = all.find((item) => item.route && item.route[0] === name);
            if (entry) card(label, entry.description, entry.route);
        });
        if (!grid.children().length) grid.text(__('No workbench is available for your roles.'));
        // Remaining tools stay in the hub's own groups so a long list reads by business area.
        const main = new Set(targets.map((item) => item[1]));
        const isAdmin = (frappe.user_roles || []).includes('System Manager');
        if (isAdmin && !groups.some((group) => group.group === 'Setup')) groups.push({ group: 'Setup', cards: [] });
        groups.forEach((group) => {
            const cards = (group.cards || []).filter((item) => item.route && !main.has(item.route[0]));
            if (group.group === 'Setup' && isAdmin) {
                cards.push({ label: 'System setup', description: 'Frappe and ERPNext configuration, users and roles.', route: ['setup', 'home'] });
            }
            if (!cards.length) return;
            const target = groupGrid(group.group);
            cards.forEach((item) => card(item.route[0] === 'employee-workbench' ? 'My employee page' : item.label, item.description, item.route, target));
        });
        if (!more.children().length) moreSection.hide();
    }).catch(() => grid.text(__('Workbenches could not be loaded.')));

    // Needs my attention: personal renewals, overdue tasks, and the waiting count of each queue this user works.
    // Each source is called only for the roles its endpoint accepts, so no one sees a permission pop-up.
    const roles = new Set(frappe.user_roles || []);
    const hasAny = (list) => list.some((role) => roles.has(role));
    function attentionSources(groups) {
        const pages = new Set(groups.flatMap((group) => group.cards || []).map((item) => item.route && item.route[0]));
        const call = (method, args) => frappe.call({ method, args }).then((r) => r && r.message);
        const today = frappe.datetime.get_today();
        const list = [];
        if (frappe.model.can_read('ToDo')) {
            list.push(call('frappe.client.get_count', { doctype: 'ToDo', filters: [['allocated_to', '=', frappe.session.user], ['status', '=', 'Open'], ['date', '<', today]] })
                .then((n) => [{ label: __('Overdue tasks'), count: n, tone: 'bad', open: () => {
                    frappe.route_options = { allocated_to: frappe.session.user, status: 'Open' };
                    frappe.set_route('List', 'ToDo');
                } }]));
        }
        if (hasAny(['System Manager', 'Accounts User', 'Accounts Manager']) && frappe.model.can_read('SNB Movement Review')) {
            list.push(call('sig_warehouse.sig_accounting.snb_movement_router.list_inbox', { tab: 'needs', bank: 'ALL', kind_group: 'ALL', start: 0, limit: 1 })
                .then((m) => [{ label: __('Bank movements needing a decision'), count: ((m || {}).counts || {}).needs, route: ['snb-movement-router'] }]));
        }
        if (pages.has('pc-invoice-review') && hasAny(['System Manager', 'Accounts User', 'Accounts Manager', 'Operations User', 'Operations Manager', 'SIG PC Clearance'])) {
            list.push(call('sig_warehouse.sig_warehouse.pc_journal.pending_receipts', {})
                .then((rows) => [{ label: __('Petty-cash receipts to review'), count: (rows || []).length, route: ['pc-invoice-review'] }]));
        }
        if (pages.has('warehouse-workspace')) {
            list.push(call('sig_warehouse.sig_warehouse.warehouse_workspace.waiting_counts', {})
                .then((rows) => (rows || []).filter((row) => row.count).slice(0, 3)
                    .map((row) => ({ label: __(row.title), count: row.count, tone: row.variant === 'bad' ? 'bad' : '', route: row.route }))));
        }
        if (hasAny(['System Manager', 'Projects Manager', 'Projects User', 'SIG Field Ops']) && frappe.model.can_read('SIG Site Cycle')) {
            list.push(call('sig_warehouse.sig_warehouse.project_progress.get_progress', { view: 'followup' })
                .then((m) => [{ label: __('Site cycle follow-ups due'), count: (m || {}).total, route: ['site-cycles'] }]));
        }
        if (pages.has('hr-workbench') && frappe.model.can_read('SIG HR Ticket')) {
            list.push(call('frappe.client.get_count', { doctype: 'SIG HR Ticket', filters: [['status', 'in', ['Open', 'In Progress']]] })
                .then((n) => [{ label: __('Open HR requests'), count: n, route: ['List', 'SIG HR Ticket'] }]));
        }
        return list;
    }

    function loadAttention(personal) {
        const panel = attention.find('.sig-hub-panel').empty().append($('<p class="sig-hub-message"></p>').text(__('Loading...')));
        cardsReady.catch(() => []).then((groups) => Promise.allSettled([personal, ...attentionSources(groups)])).then((results) => {
            const items = results.filter((r) => r.status === 'fulfilled').flatMap((r) => r.value || [])
                .filter((item) => item.detail || Number(item.count) > 0);
            panel.empty();
            if (!items.length) {
                panel.append($('<p class="sig-hub-message"></p>').text(__('Nothing needs your attention right now.')));
                return;
            }
            items.forEach((item) => {
                const row = $('<button type="button" class="sig-hub-attn"><span class="sig-hub-attn-label"></span><span class="sig-hub-attn-value"></span></button>').appendTo(panel);
                row.toggleClass('is-bad', item.tone === 'bad');
                row.find('.sig-hub-attn-label').text(item.label);
                row.find('.sig-hub-attn-value').text(item.detail || new Intl.NumberFormat().format(item.count));
                row.on('click', () => (item.open ? item.open() : frappe.set_route(...item.route)));
            });
            if (results.some((r) => r.status === 'rejected')) {
                panel.append($('<p class="sig-hub-message"></p>').text(__('Some counts could not be loaded.')));
            }
        });
    }

    function loadTasks() {
    if (!frappe.model.can_read('ToDo')) {
        tasks.text(__('Tasks are unavailable for your role.'));
        return;
    }
    frappe.call({
        method: 'frappe.client.get_list',
        args: {
            doctype: 'ToDo',
            filters: { allocated_to: frappe.session.user, status: ['not in', ['Closed', 'Cancelled']] },
            fields: ['name', 'description', 'date'],
            order_by: 'date asc',
            limit_page_length: 8
        }
    }).then((r) => {
        tasks.empty();
        const rows = (r && r.message) || [];
        if (!rows.length) return tasks.text(__('No open tasks assigned to you.'));
        rows.forEach((row) => {
            const link = $('<a href="#" class="sig-hub-task"><strong></strong><span></span></a>').appendTo(tasks);
            // Descriptions can contain rich text; show text only.
            const description = new DOMParser().parseFromString(row.description || '', 'text/html').body.textContent.trim();
            link.find('strong').text(description || row.name);
            const overdue = row.date && row.date < frappe.datetime.get_today();
            link.find('span').text(row.date ? (overdue ? __('Overdue', null, 'SIG pages') + ' · ' : '') + frappe.datetime.str_to_user(row.date) : __('No due date'))
                .toggleClass('is-overdue', Boolean(overdue));
            link.on('click', (e) => { e.preventDefault(); frappe.set_route('Form', 'ToDo', row.name); });
        });
    }).catch(() => tasks.text(__('Your tasks could not be loaded.')));
    }
    $(wrapper).on('sig-refresh-tasks', () => { loadTasks(); loadAttention(loadPersonal()); });
};

frappe.pages['sig-hub'].on_page_show = function (wrapper) {
    $(wrapper).trigger('sig-refresh-tasks');
};
