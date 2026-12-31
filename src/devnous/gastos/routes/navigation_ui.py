"""Shared keyboard and mobile navigation for server-rendered pages."""

from html import escape

SKIP_LINK = """
<style>
    .skip-content:not(:focus) {
        position:absolute; width:1px; height:1px; overflow:hidden;
        clip-path:inset(50%);
    }
    .skip-content:focus {
        position:fixed; top:8px; left:8px; z-index:9999; padding:12px;
        background:#fff; color:#0f172a !important; border:2px solid #0f766e;
    }
</style>
<a class="skip-content" href="#contenido-principal">Saltar al contenido</a>
"""

CONTENT_TARGET = '<div id="contenido-principal" tabindex="-1"></div>'


def module_menu(label: str, links_html: str) -> str:
    """Keep links visible on desktop and make them collapsible on small screens."""
    return f"""
    <details class="module-menu" open>
        <summary style="cursor:pointer;padding:10px;font-weight:700;
                        color:#0f172a;background:#f1f5f9;border-radius:10px;">
            {escape(label)}
        </summary>
        {links_html}
    </details>
    <script>
        (() => {{
            const menu = document.currentScript.previousElementSibling;
            const mobile = window.matchMedia('(max-width: 760px)');
            function updateMenu() {{
                menu.open = !mobile.matches;
                menu.querySelector('summary').hidden = !mobile.matches;
            }}
            updateMenu();
            mobile.addEventListener('change', updateMenu);
        }})();
    </script>
    """
