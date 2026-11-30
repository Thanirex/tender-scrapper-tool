"""Sites that are switched off without being removed.

A site whose entry in a team's sites_config.json carries ``"enabled": false``
keeps everything it has (its agent, its dispatch branches, its stored tenders
and its display_name, which the dashboard still uses to label old rows), but
no run touches it: the scheduled run skips it and the manual scraper does not
offer it.

To bring a site back, delete its ``"enabled": false`` line (or set it to true)
and restart the app.

Switched off 2026-11-30: UNGM (every search answered HTTP 403; see
SCRAPING_CONSTRAINTS.md). Its code is kept for a future alternative route.
"""


def is_site_enabled(site_cfg) -> bool:
    """True unless the site's config entry explicitly says ``"enabled": false``."""
    return isinstance(site_cfg, dict) and site_cfg.get("enabled", True) is not False


def enabled_sites(sites_cfg: dict) -> dict:
    """The team's sites_config with switched-off sites left out (order kept)."""
    return {k: v for k, v in (sites_cfg or {}).items() if is_site_enabled(v)}
