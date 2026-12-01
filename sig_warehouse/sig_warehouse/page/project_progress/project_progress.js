// Project Progress now lives in Site Cycles (Evidence view, follow-ups, updates). Old bookmarks and links land there.
frappe.pages['project-progress'].on_page_load = function () {
    frappe.set_route('site-cycles');
};
frappe.pages['project-progress'].on_page_show = function () {
    if ((frappe.get_route() || [])[0] === 'project-progress') frappe.set_route('site-cycles');
};
