// The home page uses the same role-filtered Page list as the existing SIG Hub.
frappe.pages['sig-hub'].on_page_load = function (wrapper) {
    const page = frappe.ui.make_app_page({ parent: wrapper, title: '', single_column: true });
    $(wrapper).find('.page-head').hide();
    const root = $('<main class="sig-hub"></main>').appendTo(page.main);
    const hero = $('<header class="sig-hub-head"><div class="sig-hub-kicker"></div><h1></h1><p></p></header>').appendTo(root);
    hero.find('.sig-hub-kicker').text(__('Your personal workspace'));
    hero.find('h1').text(__('My Page'));
    hero.find('p').text(__('See your assigned work and what needs your attention.'));
    root.attr('dir', String(frappe.boot?.lang || '').toLowerCase().startsWith('ar') ? 'rtl' : 'ltr');
    const dashboard = $('<div class="sig-hub-dashboard"><div class="sig-hub-main"></div><div class="sig-hub-side"></div></div>').appendTo(root);
    const main = dashboard.find('.sig-hub-main');
    const side = dashboard.find('.sig-hub-side');
    $('<button type="button" class="sig-hub-native"></button>').text(__('Original Employee Workspace')).appendTo(hero)
        .on('click', () => {
            window.sessionStorage.setItem('sig_my_work_allow_native_workspace_once', '1');
            frappe.set_route('Workspaces', 'SIG - My Work');
        });
    const tasksSection = $('<section class="sig-hub-section"><h2></h2><div class="sig-hub-tasks" aria-live="polite"></div></section>').appendTo(main);
    tasksSection.find('h2').text(__('My work'));
    if (frappe.model.can_create('ToDo')) {
        $('<button type="button" class="sig-hub-add"></button>').text(__('Add a task')).appendTo(tasksSection.find('h2'))
            .on('click', () => frappe.new_doc('ToDo', { allocated_to: frappe.session.user }));
    }
    const tasks = tasksSection.find('.sig-hub-tasks').text(__('Loading...'));
    const attention = $('<section class="sig-hub-section"><h2></h2><div class="sig-hub-panel"></div></section>').appendTo(main);
    attention.find('h2').text(__('Needs my attention'));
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
        [attention, attendance, requests, details].forEach((section) => message(section, __('Loading...')));
        if (!frappe.model.can_read('Employee')) {
            [attention, attendance, requests, details].forEach((section) => message(section, __('Employee information is unavailable for your role.')));
            return;
        }
        frappe.call({
            method: 'frappe.client.get_value',
            args: {
                doctype: 'Employee',
                filters: { user_id: frappe.session.user, status: 'Active' },
                fieldname: ['name', 'employee_name', 'custom_iqama_expiry_date', 'custom_passport_expiry_date', 'custom_work_permit_expiry']
            }
        }).then((response) => {
            const employee = response.message;
            if (!employee || !employee.name) {
                [attention, attendance, requests, details].forEach((section) => message(section, __('No active employee record is linked to this login.')));
                return;
            }
            const employeeName = employee.name;
            const documents = [
                [__('Iqama'), employee.custom_iqama_expiry_date],
                [__('Passport'), employee.custom_passport_expiry_date],
                [__('Work permit'), employee.custom_work_permit_expiry]
            ];
            message(attention, __('No recorded document renewal is due within 30 days.'));
            const due = documents.filter(([, date]) => date && frappe.datetime.get_day_diff(date, frappe.datetime.get_today()) <= 30);
            if (due.length) {
                attention.find('.sig-hub-panel').empty();
                due.forEach(([name, date]) => {
                    const row = $('<div class="sig-hub-personal-row"></div>').appendTo(attention.find('.sig-hub-panel'));
                    $('<span></span>').text(name + ' · ' + frappe.datetime.str_to_user(date)).appendTo(row);
                    $('<button type="button" class="sig-hub-link"></button>').text(__('View details')).appendTo(row)
                        .on('click', () => frappe.set_route('Form', 'Employee', employeeName));
                });
            }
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
                        group[key].push(parts.slice(1).join(' ') || '—');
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
        }).catch(() => {
            [attention, attendance, requests, details].forEach((section) => message(section, __('Employee information could not be loaded.')));
        });
    }

    const benchSection = $('<section class="sig-hub-section"><h2></h2><div class="sig-hub-grid"></div></section>').appendTo(root);
    benchSection.find('h2').text(__('Workbenches'));
    const grid = benchSection.find('.sig-hub-grid').text(__('Loading...'));
    const moreSection = $('<section class="sig-hub-section"><h2></h2><div class="sig-hub-grid"></div></section>').appendTo(root);
    moreSection.find('h2').text(__('Other available SIG tools'));
    const more = moreSection.find('.sig-hub-grid');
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
    frappe.call({ method: 'sig_warehouse.sig_warehouse.hub.get_cards' }).then((r) => {
        grid.empty();
        const all = ((r && r.message) || []).flatMap((group) => group.cards || []);
        targets.forEach(([label, name]) => {
            const entry = all.find((item) => item.route && item.route[0] === name);
            if (entry) card(label, entry.description, entry.route);
        });
        const employee = all.find((item) => item.route && item.route[0] === 'employee-workbench');
        if (employee) card('My employee page', employee.description, employee.route, more);
        if ((frappe.user_roles || []).includes('System Manager')) {
            card('Setup', 'System configuration and administration', ['setup', 'home'], more);
        }
        if (!grid.children().length) grid.text(__('No workbench is available for your roles.'));
        const main = new Set(targets.map((item) => item[1]).concat(['employee-workbench']));
        all.filter((item) => item.route && !main.has(item.route[0])).forEach((item) => {
            card(item.label, item.description, item.route, more);
        });
        if (!more.children().length) moreSection.hide();
    }).catch(() => grid.text(__('Workbenches could not be loaded.')));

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
            link.find('span').text(row.date || __('No due date'));
            link.on('click', (e) => { e.preventDefault(); frappe.set_route('Form', 'ToDo', row.name); });
        });
    }).catch(() => tasks.text(__('Your tasks could not be loaded.')));
    }
    $(wrapper).on('sig-refresh-tasks', () => { loadTasks(); loadPersonal(); });
};

frappe.pages['sig-hub'].on_page_show = function (wrapper) {
    $(wrapper).trigger('sig-refresh-tasks');
};
