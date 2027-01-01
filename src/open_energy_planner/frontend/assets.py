"""Serve app pages and assets using the existing ingress policy and browser security headers."""

import asyncio
import re
from hashlib import sha256
from html import escape
from mimetypes import guess_type
from pathlib import Path

from aiohttp import web

from ..build_info import BUILD_INFO

WEB = Path(__file__).resolve().parents[1] / "web"
PAGES = WEB / "pages"
PUBLIC = WEB / "public"
PARTIALS = WEB / "partials"
PUBLIC_RESOURCES = web.AppKey("public-page-resources", set)
PAGE_ALIASES = {
    "/": "/workspace",
    "/setup/": "/setup",
    "/consumers": "/quality",
    "/access": "/ai-access",
}
TOKEN_FORM_IDS = ("connect", "overview-connect", "contract-connect")
TOKEN_FORM_BUTTON = re.compile(
    rf'(<form id="(?:{"|".join(TOKEN_FORM_IDS)})"[^>]*>.*?)(<button\b)',
    re.DOTALL,
)
STATIC_ASSET_MAX_AGE_SECONDS = 365 * 24 * 60 * 60
MODULE_PRELOADS = {
    "workspace.html": ("settings-actions.js", "save-bar.js", "confirmation.js"),
    "overview.html": (
        "chart_theme.js",
        "chart_days.js",
        "display.js",
        "balance.js",
        "settings-actions.js",
    ),
    "setup.html": ("display.js", "save-bar.js", "settings-actions.js", "confirmation.js"),
    "contract.html": ("display.js", "settings-actions.js", "save-bar.js", "confirmation.js"),
    "quality.html": ("display.js", "chart_theme.js", "chart_days.js", "settings-actions.js"),
    "activity.html": ("display.js", "settings-actions.js", "events.js", "price-sources.js"),
}
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def is_public(request):
    """Expose only GET/HEAD routes actually registered as public pages or static assets."""
    return request.method in {
        "GET",
        "HEAD",
    } and request.match_info.route.resource in request.app.get(PUBLIC_RESOURCES, set())


def _module_preloads(html, filename):
    """Insert the configured module preloads into the document head."""
    preloads = "".join(
        f'<link rel="modulepreload" href="/setup/{name}">'
        for name in MODULE_PRELOADS.get(filename, ())
    )
    return html.replace("</head>", preloads + "</head>")


def _workspace_start_attribute(page, default_page, routes, base):
    """Defer Overview only when the server does not know its initial fragment."""
    route, separator, fragment = page.partition("#")
    route = PAGE_ALIASES.get(route, route)
    if route not in routes:
        route, separator, fragment = default_page, "", ""
    attribute = "data-overview-start" if route == "/overview" and not fragment else "src"
    target = escape(base + route + "?embedded=1" + separator + fragment, quote=True)
    return f'{attribute}="{target}"'


def _hide_standalone_forms(html):
    """Trusted ingress establishes access before the session request returns."""
    for form_id in ("connect", "contract-connect", "overview-connect"):
        html = html.replace(f'<form id="{form_id}"', f'<form id="{form_id}" hidden')
    return html


def _navigation_partial(navigation, filename):
    """Render build details and mark the active page when the server owns navigation."""
    navigation = navigation.replace(
        "__OEP_VERSION__",
        escape(BUILD_INFO["version"] if BUILD_INFO["release_tag"] else "Development"),
    )
    navigation = navigation.replace("__OEP_BUILD__", escape(BUILD_INFO["build"] or "Development"))
    if filename in {"workspace.html", "overview.html"}:
        # The workspace and Overview mark the loaded content or hash in the browser.
        return navigation
    active_route = (
        "/appliance-settings"
        if filename.startswith("appliance-settings/")
        else "/" + filename.removesuffix(".html")
    )
    return navigation.replace(
        f'href="{active_route}"', f'href="{active_route}" aria-current="page"'
    )


def _render_navigation(html, filename, route, partials):
    """Insert shared menus and token-form content while keeping Workspace inert until startup."""
    navigation, settings, trust_browser = partials
    html = html.replace("<!-- OEP_NAVIGATION -->", _navigation_partial(navigation, filename))
    if filename == "workspace.html":
        html = html.replace('class="sidebar"', 'class="sidebar" inert aria-busy="true"', 1)
    settings = settings.replace(f'href="{route}"', f'href="{route}" aria-current="page"')
    html = html.replace("<!-- OEP_APPLIANCE_SETTINGS -->", settings)
    return TOKEN_FORM_BUTTON.sub(
        lambda match: match.group(1) + trust_browser.strip() + match.group(2),
        html,
    )


def _prefix_document_urls(html, base, asset_prefix):
    """Bind app links to this ingress and module/style references to one frozen bundle."""
    html = (
        html.replace('href="/setup/', 'href="' + base + asset_prefix)
        .replace('src="/setup/', 'src="' + base + asset_prefix)
        .replace('action="/setup/sign-out"', 'action="' + base + '/setup/sign-out"')
        .replace("__OEP_BASE__", base + "/")
        .replace('href="/overview#', 'href="' + base + "/overview#")
        .replace('href="/appliance-settings/', 'href="' + base + "/appliance-settings/")
    )
    for route in (
        "/overview",
        "/setup",
        "/contract",
        "/ai-access",
        "/data-storage",
        "/consumers",
        "/appliance-cycles",
        "/appliances",
        "/appliance-settings",
        "/ev",
        "/thermal",
        "/quality",
        "/planning-performance",
        "/activity",
    ):
        html = html.replace(f'href="{route}"', f'href="{base}{route}"')
    return html


def _keep_embedded_links(html, base, routes):
    """Keep links to content pages embedded while preserving their fragments."""
    for route in routes:
        href = f'href="{base}{route}'
        html = html.replace(href + '"', href + '?embedded=1"')
        html = html.replace(href + "#", href + "?embedded=1#")
    return html


def _freeze_public_bundle():
    """Snapshot only owned public files and bind their bytes to the versioned URL."""
    # Freeze bytes with their address so an in-place development edit cannot poison a cached version.
    public_files = {
        path.relative_to(PUBLIC).as_posix(): path.read_bytes()
        for path in sorted(PUBLIC.rglob("*"))
        if path.is_file()
        and not path.is_symlink()
        and path.resolve().is_relative_to(PUBLIC.resolve())
    }
    asset_hash = sha256()
    for name, content in public_files.items():
        asset_hash.update(name.encode() + b"\0" + sha256(content).digest())
    asset_prefix = "/setup/static/" + asset_hash.hexdigest() + "/"
    return public_files, asset_prefix


def _register_static_bundle(app, public_files, asset_prefix):
    """Serve the versioned snapshot and apply the public response policy to every public route."""

    async def versioned_asset(request):
        """Serve only frozen public bytes under their exact content-addressed namespace."""
        content = public_files.get(request.match_info["filename"])
        if content is None:
            raise web.HTTPNotFound()
        return web.Response(
            body=content,
            content_type=guess_type(request.match_info["filename"])[0]
            or "application/octet-stream",
        )

    cached_resource = app.router.add_get(asset_prefix + "{filename:.*}", versioned_asset).resource
    app[PUBLIC_RESOURCES].add(cached_resource)
    resource = app.router.add_static("/setup/", PUBLIC, show_index=False, follow_symlinks=False)
    app[PUBLIC_RESOURCES].add(resource)

    async def prepare_public_response(request, response):
        """Apply the same browser policy to streamed static files, HEAD and page responses."""
        if is_public(request):
            response.headers.update(SECURITY_HEADERS)
            if request.match_info.route.resource is cached_resource and response.status == 200:
                response.headers["Cache-Control"] = (
                    f"public, max-age={STATIC_ASSET_MAX_AGE_SECONDS}, immutable"
                )

    app.on_response_prepare.append(prepare_public_response)


def register(app, installation, demand, solar):
    """Register page rendering without owning HA catalogue exchange or configuration writes."""

    public_files, asset_prefix = _freeze_public_bundle()
    pages = {
        "/" + path.relative_to(PAGES).with_suffix("").as_posix(): path
        for path in sorted(PAGES.rglob("*.html"))
        if not path.is_symlink() and path.resolve().is_relative_to(PAGES.resolve())
    }
    routes = {**pages, **{alias: pages[target] for alias, target in PAGE_ALIASES.items()}}
    app[PUBLIC_RESOURCES] = set()

    content_routes = {
        path for path, page_path in routes.items() if page_path.name != "workspace.html"
    }

    def default_workspace_page():
        """Initial setup remains the default until each forecasting input is configured."""
        if (
            installation.current is not None
            and demand.configuration is not None
            and solar.configuration is not None
        ):
            return "/overview"
        return "/setup"

    language_available = "app-language.js" in public_files
    templates = {}

    def read_templates():
        """Read each registered page and shared partial once for this app instance."""
        pages = {path: path.read_text(encoding="utf-8") for path in set(routes.values())}
        partials = tuple(
            (PARTIALS / name).read_text(encoding="utf-8")
            for name in (
                "navigation.html",
                "appliance-settings-navigation.html",
                "trust-browser.html",
            )
        )
        return pages, partials

    async def load_templates(_app):
        """Complete the immutable HTML bundle before serving registered pages."""
        pages, partials = await asyncio.to_thread(read_templates)
        templates.update(pages=pages, partials=partials)

    app.on_startup.append(load_templates)

    def render_html(request, page, filename):
        """Render the registered page with its ingress and embedding context."""
        from ..ingress import prefix

        base = prefix(request) or ""
        html = _module_preloads(templates["pages"][page], filename)
        html = html.replace("__OEP_LANGUAGE_MODULE__", "available" if language_available else "")
        embedded = filename != "workspace.html" and request.query.get("embedded") == "1"
        if filename == "workspace.html":
            default_page = default_workspace_page()
            start = _workspace_start_attribute(
                request.query.get("page", default_page), default_page, content_routes, base
            )
            html = html.replace("__OEP_START_PAGE_ATTRIBUTE__", start)
        elif embedded:
            html = html.replace('<body class="', '<body class="embedded-workspace ')
        if base:
            html = _hide_standalone_forms(html)
        html = _render_navigation(
            html, filename, escape(request.path, quote=True), templates["partials"]
        )
        escaped_base = escape(base, quote=True)
        html = _prefix_document_urls(html, escaped_base, asset_prefix)
        return _keep_embedded_links(html, escaped_base, content_routes) if embedded else html

    async def asset(request):
        """Serve the registered page with the same restrictive policy as public assets."""
        page = routes[request.path]
        filename = page.relative_to(PAGES).as_posix()
        response = web.Response(text=render_html(request, page, filename), content_type="text/html")
        response.headers.update(SECURITY_HEADERS)
        return response

    for path in routes:
        route = app.router.add_get(path, asset)
        app[PUBLIC_RESOURCES].add(route.resource)
    _register_static_bundle(app, public_files, asset_prefix)
