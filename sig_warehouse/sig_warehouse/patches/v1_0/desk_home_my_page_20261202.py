"""Land an empty /desk route on My Page (sig-hub) instead of the first workspace."""


def execute():
    from sig_warehouse.after_migrate import set_desk_home_page

    set_desk_home_page()
